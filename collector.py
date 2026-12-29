import os
import re
import html
import json
import signal
import time
import queue
import sqlite3
import logging
import subprocess
import threading
from collections import Counter
from datetime import datetime, timezone
import requests
import websocket

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "memecoins.db")

LOOP_INTERVAL = 20                  # ciclo principale ogni 20s
MAX_HORIZON_SEC = 168 * 3600        # 7 giorni (168h) di osservazione
RUGCHECK_MAX_PER_CYCLE = 10         # limite per ciclo su RugCheck
HELIUS_MAX_PER_CYCLE = 1            # legacy constant (worker gestisce rate limit 1.5-2 req/s)
HELIUS_MAX_PAGES = 1                # max 1.000 holder per token (10 crediti/call)
HOLDER_CHECKPOINTS = [0, 300, 900, 3600]  # Gate A: T0, +5m, +15m, +1h
HOLDER_CP_MAX_AGE = {0: 240, 300: 600, 900: 1500, 3600: 5400}

HELIUS_GATE_A_CREDITS = 10
HELIUS_GATE_B_CREDITS = 100
HELIUS_GATE_A_DAILY_CALL_CAP = 1000     # 10.000 cr/g
HELIUS_GATE_B_DAILY_CALL_CAP = 100      # 10.000 cr/g
HELIUS_DAILY_CREDIT_CAP = 20000         # <= 600k cr/mese (40% margine sotto 1M Free)
HELIUS_CIRCUIT_429_LIMIT = 3            # 3 HTTP 429 consecutivi -> pausa Helius fino a 00:00 UTC
HELIUS_MIN_INTERVAL_SEC = 0.6           # ~1.67 req/s max verso Helius
HELIUS_GATE_A_MAX_RETRIES = 3           # max retry per (mint, checkpoint) prima di saltarlo
GATE_B_DONE_TTL_SEC = 6 * 3600          # finestra deduplica RAM per Gate B (DB rimane garanzia permanente)
GATE_B_DONE_MAX_SIZE = 5000
ASYNC_TASK_QUEUE_MAX = 500
ASYNC_RESULT_QUEUE_MAX = 1000
GECKO_EXCLUDED_SOURCES = ("gecko_fallback_pumpswap", "gecko_fallback_polluted")

HELIUS_API_KEY = (os.environ.get("HELIUS_API_KEY_2") or os.environ.get("HELIUS_API_KEY") or "").strip()
HELIUS_RPC_URL = f"https://mainnet.helius-rpc.com/?api-key={HELIUS_API_KEY}" if HELIUS_API_KEY else ""
HELIUS_ENHANCED_TX_URL = (
    f"https://api.helius.xyz/v0/addresses/{{}}/transactions?api-key={HELIUS_API_KEY}&limit=50"
    if HELIUS_API_KEY else ""
)

PROFILES_URL = "https://api.dexscreener.com/token-profiles/latest/v1"
BOOSTS_LATEST_URL = "https://api.dexscreener.com/token-boosts/latest/v1"
BOOSTS_TOP_URL = "https://api.dexscreener.com/token-boosts/top/v1"
TOKENS_URL = "https://api.dexscreener.com/tokens/v1/solana/{}"
RUGCHECK_URL = "https://api.rugcheck.xyz/v1/tokens/{}/report"
PUMPPORTAL_WS_URL = "wss://pumpportal.fun/api/data"
GECKO_PUMPSWAP_URL = "https://api.geckoterminal.com/api/v2/networks/solana/new_pools?page=1"
GECKO_FALLBACK_SOURCE = "gecko_fallback_pumpswap"
GECKO_FB_MIN_INTERVAL_SEC = 40
GECKO_FB_ERR_BACKOFF_MAX_SEC = 120
WS_FALLBACK_AFTER_SEC = 60
WS_STALL_SEC = 900                  # soglia base silenzio WS: 15 minuti
WS_STALL_LOW_ACTIVITY_SEC = 1200    # soglia ore morte/festive (<20 pumpfun_grad/h): 20 minuti
WS_LOW_ACTIVITY_GRADS_1H = 20
WS_STALL_ALERT_COOLDOWN_SEC = 7200  # cooldown 2h per alert Telegram di solo silenzio WS
DEX_MISS_DEAD = 3                   # token >= 30m assente da DexScreener per 3 snapshot consecutivi -> dead
SKIP_MINTS = {
    "So11111111111111111111111111111111111111112",
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",
}

migration_queue = queue.Queue()
# connected_since / last_migration_ts drive the stall check; stalled keeps the GeckoTerminal
# fallback on after a forced reconnect until PumpPortal delivers a migration again.
_ws_state = {
    "connected": False, "down_since": time.time(), "fallback_active": False,
    "connected_since": 0.0, "last_migration_ts": 0.0, "stalled": False, "app": None,
    "stall_alert_sent": False, "last_stall_alert_ts": 0.0, "stall_threshold_sec": WS_STALL_SEC,
}
_gecko_fb_state = {"next_ts": 0.0, "fails": 0}


def _recent_grads_1h(conn, now_ts: float) -> int | None:
    if conn is None:
        return None
    try:
        lo_iso = datetime.fromtimestamp(now_ts - 3600.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        return int(conn.execute(
            "SELECT COUNT(*) FROM tokens WHERE source = 'pumpfun_grad' AND first_seen_utc >= ?",
            (lo_iso,),
        ).fetchone()[0])
    except Exception:
        return None


def _effective_ws_stall_sec(grads_1h: int | None) -> int:
    if grads_1h is not None and grads_1h < WS_LOW_ACTIVITY_GRADS_1H:
        return WS_STALL_LOW_ACTIVITY_SEC
    return WS_STALL_SEC


def _note_migration(mint: str, meta: dict | None = None) -> None:
    """A migration received from PumpPortal: queue it and close a stall episode."""
    migration_queue.put((mint, "pumpfun_grad", meta or {}))
    _ws_state["last_migration_ts"] = time.time()
    if _ws_state["stalled"]:
        was_alerted = bool(_ws_state.get("stall_alert_sent"))
        _ws_state["stalled"] = False
        _ws_state["fallback_active"] = False
        _ws_state["stall_alert_sent"] = False
        _gecko_fb_state.update(next_ts=0.0, fails=0)
        if was_alerted:
            _notify_tg("🟢 <b>PumpPortal WS ripristinato</b>: migrazioni di nuovo in arrivo.\nFallback GeckoTerminal disattivato.")


def _check_ws_stall(now: float, grads_1h: int | None = None) -> None:
    """Connected but silent for effective stall threshold (900s base, 1200s if <20 grads/h):
    force a reconnect and use the fallback meanwhile."""
    if not _ws_state["connected"]:
        return
    thresh = _effective_ws_stall_sec(grads_1h)
    quiet_sec = now - max(_ws_state["last_migration_ts"], _ws_state["connected_since"])
    if quiet_sec < thresh:
        return
    logging.warning(
        "PumpPortal WS connesso ma muto da %ds (soglia=%ds, grads_1h=%s): riconnessione forzata + fallback",
        int(quiet_sec), thresh, grads_1h,
    )
    _ws_state["stalled"] = True
    _ws_state["stall_threshold_sec"] = thresh
    _ws_state["connected"] = False
    _ws_state["down_since"] = now - WS_FALLBACK_AFTER_SEC
    app = _ws_state.get("app")
    if app is not None:
        try:
            app.close()
        except Exception as exc:
            logging.warning("PumpPortal WS close err: %s", exc)


def _load_env_fallback() -> dict[str, str]:
    env_map: dict[str, str] = {}
    for candidate in (
        os.path.join(BASE_DIR, "paper.env"),
        os.path.join(BASE_DIR, ".env"),
        os.path.join(BASE_DIR, "config.env"),
        os.path.join(BASE_DIR, "bot.env"),
    ):
        if os.path.exists(candidate):
            try:
                with open(candidate, "r", encoding="utf-8") as f:
                    for line in f:
                        s = line.strip()
                        if not s or s.startswith("#") or "=" not in s:
                            continue
                        k, v = s.split("=", 1)
                        env_map[k.strip()] = v.strip().strip('"').strip("'")
            except Exception:
                pass
    if "TG_BOT_TOKEN" not in env_map or "TG_CHAT_ID" not in env_map:
        try:
            out = subprocess.check_output(
                ["systemctl", "show", "wave2-trader.service", "-p", "Environment", "--value"],
                text=True,
                timeout=5,
            )
            for part in out.split():
                if "=" in part:
                    k, v = part.split("=", 1)
                    env_map.setdefault(k.strip(), v.strip())
        except Exception:
            pass
    return env_map


_tg_thread_local = threading.local()


def _get_tg_session() -> requests.Session:
    """Thread-safe pooled Session for Telegram alerts: main thread uses `session`, background threads use thread-local sessions."""
    if threading.current_thread() is threading.main_thread():
        return session
    sess = getattr(_tg_thread_local, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.headers.update({"User-Agent": "memecoin-collector/3.2-tg"})
        ad = HTTPAdapter(pool_connections=4, pool_maxsize=4, max_retries=_retry_cfg)
        sess.mount("https://", ad)
        sess.mount("http://", ad)
        _tg_thread_local.session = sess
    return sess


def _notify_tg(msg: str) -> None:
    try:
        env_map = _load_env_fallback()
        token = (os.environ.get("TG_BOT_TOKEN") or env_map.get("TG_BOT_TOKEN") or "").strip()
        chat_id = (os.environ.get("TG_CHAT_ID") or env_map.get("TG_CHAT_ID") or "").strip()
        if not token or not chat_id:
            logging.warning("Telegram alert saltato: TG_BOT_TOKEN o TG_CHAT_ID mancanti.")
            return
        tg_sess = _get_tg_session()
        for attempt in range(1, 4):
            try:
                resp = tg_sess.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML", "disable_web_page_preview": True},
                    timeout=10,
                )
                if resp.status_code == 200:
                    logging.info("Telegram alert inviato.")
                    return
                logging.warning("Telegram alert HTTP %s (tentativo %d/3): %s", resp.status_code, attempt, resp.text[:160])
            except Exception as exc:
                logging.warning("Telegram alert err (tentativo %d/3): %s", attempt, exc)
            if attempt < 3:
                time.sleep(1.5 * attempt)
    except Exception as exc:
        logging.warning("Telegram alert err: %s", exc)


def parse_geckoterminal_pumpswap_mints(payload: dict | None) -> list[str]:
    """Extract only true PumpSwap pool base mints (dex_id == 'pumpswap'), rejecting pump-fun bonding curves and other DEXs."""
    items = (payload or {}).get("data") or []
    mints: list[str] = []
    seen: set[str] = set()
    for pool in items:
        rel = pool.get("relationships") or {}
        dex_id = (((rel.get("dex") or {}).get("data") or {}).get("id") or "").strip().lower()
        if dex_id != "pumpswap":
            continue
        base_id = ((rel.get("base_token") or {}).get("data") or {}).get("id") or ""
        if base_id.startswith("solana_"):
            mint = base_id[len("solana_"):]
            if len(mint) >= 32 and mint not in SKIP_MINTS and not mint.lower().endswith("bonk") and mint not in seen:
                seen.add(mint)
                mints.append(mint)
    return mints


def fetch_geckoterminal_pumpswap_fallback(now_ts: float | None = None) -> int:
    now = now_ts if now_ts is not None else time.time()
    if now < _gecko_fb_state["next_ts"]:
        return 0
    added = 0
    try:
        resp = session.get(
            GECKO_PUMPSWAP_URL,
            headers={"Accept": "application/json;version=20230302"},
            timeout=(5, 20),
        )
        if resp.status_code != 200:
            _gecko_fb_state["fails"] += 1
            delay = min(GECKO_FB_ERR_BACKOFF_MAX_SEC, GECKO_FB_MIN_INTERVAL_SEC * (2 ** min(_gecko_fb_state["fails"] - 1, 2)))
            _gecko_fb_state["next_ts"] = now + delay
            logging.warning("GeckoTerminal fallback HTTP %s (prossimo tentativo tra %ds)", resp.status_code, int(delay))
            from tg_alerts import send_alert
            send_alert("gecko_fb_err", f"🚨 <b>FALLBACK GECKOTERMINAL KO</b>\nPumpPortal WS down e GeckoTerminal HTTP <b>{resp.status_code}</b>.", cooldown_sec=900)
            return 0
        _gecko_fb_state["fails"] = 0
        _gecko_fb_state["next_ts"] = now + GECKO_FB_MIN_INTERVAL_SEC
        from tg_alerts import clear_alert
        clear_alert("gecko_fb_err", "🟢 <b>GeckoTerminal fallback ripristinato</b> (HTTP 200).")
        for mint in parse_geckoterminal_pumpswap_mints(resp.json()):
            migration_queue.put((mint, GECKO_FALLBACK_SOURCE))
            added += 1
    except Exception as exc:
        _gecko_fb_state["fails"] += 1
        delay = min(GECKO_FB_ERR_BACKOFF_MAX_SEC, GECKO_FB_MIN_INTERVAL_SEC * (2 ** min(_gecko_fb_state["fails"] - 1, 2)))
        _gecko_fb_state["next_ts"] = now + delay
        logging.warning("GeckoTerminal fallback err: %s (prossimo tentativo tra %ds)", exc, int(delay))
        import html
        from tg_alerts import send_alert
        send_alert("gecko_fb_err", f"🚨 <b>FALLBACK GECKOTERMINAL KO</b>\n<code>{html.escape(str(exc)[:300])}</code>", cooldown_sec=900)
    return added

from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

session = requests.Session()
session.headers.update({"User-Agent": "memecoin-collector/3.1"})
_retry_cfg = Retry(
    total=3,
    connect=2,
    read=2,
    backoff_factor=0.3,
    allowed_methods=frozenset(["GET", "POST"]),
    raise_on_status=False,
)
_adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16, max_retries=_retry_cfg)
session.mount("https://", _adapter)
session.mount("http://", _adapter)

# Dedicated session for the async telemetry worker (avoids sharing requests.Session across threads)
_worker_session = requests.Session()
_worker_session.headers.update({"User-Agent": "memecoin-collector/3.2-worker"})
_worker_adapter = HTTPAdapter(pool_connections=8, pool_maxsize=8, max_retries=_retry_cfg)
_worker_session.mount("https://", _worker_adapter)
_worker_session.mount("http://", _worker_adapter)


def _mask_secrets(text: str) -> str:
    return re.sub(r"api-key=[^&\s\"']+", "api-key=***", str(text or ""))


def _to_float(val) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except Exception:
        return None


def _to_int(val) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except Exception:
        return None


def extract_dex_socials(pair_obj: dict | None) -> tuple[int, int, int, int]:
    """Extract (has_x, has_tg, has_web, socials_count) from a DexScreener pair payload."""
    info = (pair_obj or {}).get("info") or {}
    if not isinstance(info, dict):
        return 0, 0, 0, 0
    socials = info.get("socials") or []
    websites = info.get("websites") or []
    has_x = 0
    has_tg = 0
    s_cnt = 0
    if isinstance(socials, list):
        for s in socials:
            if not isinstance(s, dict):
                continue
            stype = str(s.get("type") or "").strip().lower()
            surl = str(s.get("url") or "").strip().lower()
            if stype or surl:
                s_cnt += 1
            if stype in ("twitter", "x") or "x.com" in surl or "twitter.com" in surl:
                has_x = 1
            if stype == "telegram" or "t.me" in surl or "telegram.me" in surl:
                has_tg = 1
    w_cnt = 0
    if isinstance(websites, list):
        for w in websites:
            if isinstance(w, dict) and str(w.get("url") or "").strip():
                w_cnt += 1
    has_web = 1 if w_cnt > 0 else 0
    return has_x, has_tg, has_web, s_cnt + w_cnt


class HeliusBudgetGuard:
    """Daily Helius credit/call hard cap + 3x429 circuit breaker with automatic 00:00 UTC reset."""

    def __init__(
        self,
        gate_a_cap: int = HELIUS_GATE_A_DAILY_CALL_CAP,
        gate_b_cap: int = HELIUS_GATE_B_DAILY_CALL_CAP,
        credit_cap: int = HELIUS_DAILY_CREDIT_CAP,
        circuit_429_limit: int = HELIUS_CIRCUIT_429_LIMIT,
    ):
        self._lock = threading.Lock()
        self.gate_a_cap = int(gate_a_cap)
        self.gate_b_cap = int(gate_b_cap)
        self.credit_cap = int(credit_cap)
        self.circuit_429_limit = int(circuit_429_limit)
        self.day_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.gate_a_calls = 0
        self.gate_b_calls = 0
        self.credits_used = 0
        self.consec_429 = 0
        self.circuit_open = False
        self._cap_logged: set[str] = set()
        self._last_persisted: tuple | None = None

    def restore_state(
        self,
        day_utc: str,
        gate_a_calls: int,
        gate_b_calls: int,
        credits_used: int,
        circuit_open: bool,
    ) -> None:
        with self._lock:
            self.day_utc = str(day_utc)
            self.gate_a_calls = max(0, int(gate_a_calls))
            self.gate_b_calls = max(0, int(gate_b_calls))
            self.credits_used = max(0, int(credits_used))
            self.consec_429 = 0
            self.circuit_open = bool(circuit_open)
            self._cap_logged.clear()
            self._last_persisted = None

    def _state_key_locked(self) -> tuple:
        return (
            self.day_utc,
            self.gate_a_calls,
            self.gate_b_calls,
            self.credits_used,
            1 if self.circuit_open else 0,
        )

    def _maybe_reset_locked(self, now_dt: datetime | None = None) -> None:
        dt = now_dt if now_dt is not None else datetime.now(timezone.utc)
        today = dt.strftime("%Y-%m-%d")
        if today != self.day_utc:
            logging.info(
                "[HELIUS DAILY SUMMARY] day=%s gate_a=%d/%d gate_b=%d/%d credits=%d/%d circuit_open=%s",
                self.day_utc, self.gate_a_calls, self.gate_a_cap,
                self.gate_b_calls, self.gate_b_cap, self.credits_used, self.credit_cap,
                self.circuit_open,
            )
            self.day_utc = today
            self.gate_a_calls = 0
            self.gate_b_calls = 0
            self.credits_used = 0
            self.consec_429 = 0
            self.circuit_open = False
            self._cap_logged.clear()
            self._last_persisted = None

    def can_spend(self, gate: str, now_dt: datetime | None = None) -> bool:
        with self._lock:
            self._maybe_reset_locked(now_dt)
            if self.circuit_open:
                return False
            cost = HELIUS_GATE_A_CREDITS if gate == "A" else HELIUS_GATE_B_CREDITS
            if gate == "A" and self.gate_a_calls >= self.gate_a_cap:
                if "A" not in self._cap_logged:
                    self._cap_logged.add("A")
                    logging.warning("[HELIUS CAP] Gate A cap raggiunto (%d/%d call, %d cr) — stop fino a 00:00 UTC", self.gate_a_calls, self.gate_a_cap, self.credits_used)
                return False
            if gate == "B" and self.gate_b_calls >= self.gate_b_cap:
                if "B" not in self._cap_logged:
                    self._cap_logged.add("B")
                    logging.warning("[HELIUS CAP] Gate B cap raggiunto (%d/%d call, %d cr) — stop fino a 00:00 UTC", self.gate_b_calls, self.gate_b_cap, self.credits_used)
                return False
            if self.credits_used + cost > self.credit_cap:
                if "TOTAL" not in self._cap_logged:
                    self._cap_logged.add("TOTAL")
                    logging.warning("[HELIUS CAP] Hard cap totale raggiunto (%d/%d cr) — stop fino a 00:00 UTC", self.credits_used, self.credit_cap)
                return False
            return True

    def record_call(self, gate: str, status_code: int | None, now_dt: datetime | None = None) -> None:
        alert_open = False
        with self._lock:
            self._maybe_reset_locked(now_dt)
            cost = HELIUS_GATE_A_CREDITS if gate == "A" else HELIUS_GATE_B_CREDITS
            if gate == "A":
                self.gate_a_calls += 1
            else:
                self.gate_b_calls += 1
            self.credits_used += cost
            if status_code == 429:
                self.consec_429 += 1
                if self.consec_429 >= self.circuit_429_limit and not self.circuit_open:
                    self.circuit_open = True
                    alert_open = True
                    logging.warning(
                        "[HELIUS CIRCUIT OPEN] %d HTTP 429 consecutivi (day=%s, cr=%d): Helius in pausa fino a 00:00 UTC",
                        self.consec_429, self.day_utc, self.credits_used,
                    )
            elif status_code == 200:
                self.consec_429 = 0
        if alert_open:
            _alert_helius_error("HELIUS CIRCUIT OPEN: 3 HTTP 429 consecutivi (in pausa fino a 00:00 UTC)")

    def snapshot(self, now_dt: datetime | None = None) -> dict:
        with self._lock:
            self._maybe_reset_locked(now_dt)
            return {
                "day_utc": self.day_utc,
                "gate_a_calls": self.gate_a_calls,
                "gate_b_calls": self.gate_b_calls,
                "credits_used": self.credits_used,
                "consec_429": self.consec_429,
                "circuit_open": self.circuit_open,
            }


_helius_budget = HeliusBudgetGuard()
_async_task_queue: queue.Queue = queue.Queue(maxsize=ASYNC_TASK_QUEUE_MAX)
_async_result_queue: queue.Queue = queue.Queue(maxsize=ASYNC_RESULT_QUEUE_MAX)
_inflight_lock = threading.Lock()
_inflight_rc: set[str] = set()
_inflight_gate_a: set[tuple[str, int]] = set()
_inflight_gate_b: set[str] = set()
_gate_b_done: dict[str, float] = {}
_gate_a_retries: dict[tuple[str, int], int] = {}
_stop_event = threading.Event()
_worker_started = False
_worker_thread: threading.Thread | None = None
_last_helius_req_ts = 0.0
_result_full_last_log_ts = 0.0
_ws_msg_err_last_log_ts = 0.0


def _drop_gate_a_retries(addr: str) -> int:
    """Drop all Gate A retry entries for a token leaving active tracking."""
    removed = 0
    with _inflight_lock:
        for k in [k for k in _gate_a_retries if k[0] == addr]:
            _gate_a_retries.pop(k, None)
            removed += 1
    return removed


def prune_gate_b_done(now_ts: float | None = None) -> int:
    """Drop stale entries (> GATE_B_DONE_TTL_SEC) and cap _gate_b_done to GATE_B_DONE_MAX_SIZE."""
    now = now_ts if now_ts is not None else time.time()
    removed = 0
    with _inflight_lock:
        expired = [m for m, ts in _gate_b_done.items() if (now - float(ts)) > GATE_B_DONE_TTL_SEC]
        for m in expired:
            _gate_b_done.pop(m, None)
            removed += 1
        overflow = len(_gate_b_done) - GATE_B_DONE_MAX_SIZE
        if overflow > 0:
            oldest = sorted(_gate_b_done.items(), key=lambda kv: kv[1])[:overflow]
            for m, _ in oldest:
                _gate_b_done.pop(m, None)
                removed += 1
    return removed


def save_helius_budget_state(
    conn: sqlite3.Connection,
    budget: HeliusBudgetGuard | None = None,
    now_dt: datetime | None = None,
    force: bool = False,
) -> bool:
    """Single-writer persistence of HeliusBudgetGuard state into memecoins.db (main thread only)."""
    guard = budget if budget is not None else _helius_budget
    dt = now_dt if now_dt is not None else datetime.now(timezone.utc)
    with guard._lock:
        guard._maybe_reset_locked(dt)
        state_key = guard._state_key_locked()
        if not force and state_key == guard._last_persisted:
            return False
    day_utc, ga, gb, cr, c_open = state_key
    conn.execute(
        """
        INSERT INTO helius_budget_state (
            date_utc, gate_a_calls, gate_b_calls, credits_used, circuit_open, updated_at_utc
        ) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(date_utc) DO UPDATE SET
            gate_a_calls = excluded.gate_a_calls,
            gate_b_calls = excluded.gate_b_calls,
            credits_used = excluded.credits_used,
            circuit_open = excluded.circuit_open,
            updated_at_utc = excluded.updated_at_utc
        """,
        (day_utc, ga, gb, cr, c_open, dt.isoformat()),
    )
    conn.commit()
    with guard._lock:
        if guard._state_key_locked() == state_key:
            guard._last_persisted = state_key
    return True


def load_helius_budget_state(
    conn: sqlite3.Connection,
    budget: HeliusBudgetGuard | None = None,
    now_dt: datetime | None = None,
) -> dict:
    """Seed HeliusBudgetGuard on startup from helius_budget_state floored by today's actual DB rows."""
    guard = budget if budget is not None else _helius_budget
    dt = now_dt if now_dt is not None else datetime.now(timezone.utc)
    today = dt.strftime("%Y-%m-%d")
    day_prefix = f"{today}T"
    saved = conn.execute(
        "SELECT gate_a_calls, gate_b_calls, credits_used, circuit_open "
        "FROM helius_budget_state WHERE date_utc = ?",
        (today,),
    ).fetchone()
    saved_a = int(saved[0] or 0) if saved else 0
    saved_b = int(saved[1] or 0) if saved else 0
    saved_cr = int(saved[2] or 0) if saved else 0
    saved_open = bool(saved[3]) if saved else False

    db_a = int(conn.execute(
        "SELECT COUNT(*) FROM holder_checkpoints WHERE sampled_at_utc >= ?",
        (day_prefix,),
    ).fetchone()[0] or 0)
    db_b = int(conn.execute(
        "SELECT COUNT(*) FROM token_microstructure WHERE sampled_at_utc >= ?",
        (day_prefix,),
    ).fetchone()[0] or 0)
    db_cr = db_a * HELIUS_GATE_A_CREDITS + db_b * HELIUS_GATE_B_CREDITS

    ga = max(saved_a, db_a)
    gb = max(saved_b, db_b)
    cr = max(saved_cr, db_cr, ga * HELIUS_GATE_A_CREDITS + gb * HELIUS_GATE_B_CREDITS)
    guard.restore_state(today, ga, gb, cr, saved_open)
    save_helius_budget_state(conn, budget=guard, now_dt=dt, force=True)
    return guard.snapshot(dt)


def add_column_if_missing(conn, table, column_def):
    col_name = column_def.split()[0]
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if col_name not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column_def}")


def init_db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS tokens (
            token_address TEXT PRIMARY KEY,
            symbol TEXT,
            name TEXT,
            first_seen_utc TEXT NOT NULL,
            last_seen_utc TEXT NOT NULL
        )
    """)

    for col_def in [
        "source TEXT NOT NULL DEFAULT 'dexscreener_profile'",
        "status TEXT NOT NULL DEFAULT 'active'",
        "next_snapshot_at INTEGER NOT NULL DEFAULT 0",
        "rugcheck_checked INTEGER NOT NULL DEFAULT 0",
        "rugcheck_attempts INTEGER NOT NULL DEFAULT 0",
        "rugcheck_score REAL",
        "mint_revoked INTEGER",
        "freeze_revoked INTEGER",
        "top10_holders_pct REAL",
        "top10_clean_pct REAL",
        "insiders_detected INTEGER",
        "insider_pct REAL",
        "lp_locked_pct REAL",
        "risks_summary TEXT",
        "dex_paid INTEGER NOT NULL DEFAULT 0",
        "first_dex_paid_utc TEXT",
        "has_boost INTEGER NOT NULL DEFAULT 0",
        "boost_total_amount REAL DEFAULT 0",
        "first_boost_amount REAL",
        "first_boost_utc TEXT",
        "next_holder_cp_idx INTEGER NOT NULL DEFAULT 0",
        "latest_holder_count INTEGER",
        "rc_checked_at_utc TEXT",
        "rc_delay_sec REAL",
        "rc_score_t0 REAL",
        "top10_clean_t0 REAL",
        "insider_pct_t0 REAL",
        "risks_t0 TEXT",
        "token_detected_at_utc TEXT",
        "curve_duration_sec REAL",
        "dex_miss_count INTEGER NOT NULL DEFAULT 0",
        "deployer_wallet TEXT",
        "dev_hold_pct_t0 REAL",
        "rc_total_holders_t0 INTEGER",
        "top1_clean_t0 REAL",
        "top5_clean_t0 REAL",
        "rc_rugged_t0 INTEGER",
        "rc_mutable_meta INTEGER",
        "rc_markets_count_t0 INTEGER",
        "has_x INTEGER",
        "has_tg INTEGER",
        "has_web INTEGER",
        "socials_count INTEGER",
        "pp_pool TEXT",
        "pp_mc_sol REAL",
    ]:
        add_column_if_missing(conn, "tokens", col_def)

    # Allinea i token già entrati in precedenza da DexScreener profiles
    conn.execute("""
        UPDATE tokens
        SET dex_paid = 1,
            first_dex_paid_utc = COALESCE(first_dex_paid_utc, first_seen_utc)
        WHERE source = 'dexscreener_profile' AND dex_paid = 0
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            collected_at_utc TEXT NOT NULL,
            token_address TEXT NOT NULL,
            pair_address TEXT,
            dex_id TEXT,
            price_usd REAL,
            liquidity_usd REAL,
            fdv REAL,
            market_cap REAL,
            volume_m5 REAL,
            volume_h1 REAL,
            volume_h24 REAL,
            buys_m5 INTEGER,
            sells_m5 INTEGER,
            buys_h1 INTEGER,
            sells_h1 INTEGER,
            pair_created_at INTEGER
        )
    """)
    for col_def in [
        "price_native REAL",
        "age_minutes REAL",
        "holder_count INTEGER",
        "real_holder_count INTEGER",
        "price_chg_m5 REAL",
        "price_chg_h1 REAL",
        "boosts_active INTEGER",
    ]:
        add_column_if_missing(conn, "snapshots", col_def)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS holder_checkpoints (
            mint TEXT NOT NULL,
            checkpoint_sec INTEGER NOT NULL,
            sampled_at_utc TEXT NOT NULL,
            holder_count INTEGER,
            real_holder_count INTEGER,
            liq_usd REAL,
            PRIMARY KEY (mint, checkpoint_sec)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS token_microstructure (
            mint TEXT PRIMARY KEY,
            pair_address TEXT,
            sampled_at_utc TEXT NOT NULL,
            age_sec INTEGER,
            liq_usd REAL,
            tx_m5 INTEGER,
            tx_sample_n INTEGER,
            unique_signers INTEGER,
            tx_per_signer REAL,
            repeat_signer_pct REAL,
            top1_signer_share_pct REAL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS helius_budget_state (
            date_utc TEXT PRIMARY KEY,
            gate_a_calls INTEGER NOT NULL DEFAULT 0,
            gate_b_calls INTEGER NOT NULL DEFAULT 0,
            credits_used INTEGER NOT NULL DEFAULT 0,
            circuit_open INTEGER NOT NULL DEFAULT 0,
            updated_at_utc TEXT NOT NULL
        )
    """)

    conn.execute("CREATE INDEX IF NOT EXISTS idx_snap_token_time ON snapshots(token_address, collected_at_utc);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_snap_collected_at ON snapshots(collected_at_utc);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tokens_first_seen ON tokens(first_seen_utc);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tokens_active_due ON tokens(status, next_snapshot_at);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tokens_last_seen ON tokens(last_seen_utc);")
    conn.commit()
    try:
        now_ts = time.time()
        lo_iso = datetime.fromtimestamp(now_ts - GATE_B_DONE_TTL_SEC, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        rows = conn.execute(
            "SELECT mint, sampled_at_utc FROM token_microstructure "
            "WHERE sampled_at_utc >= ? ORDER BY sampled_at_utc DESC LIMIT ?",
            (lo_iso, GATE_B_DONE_MAX_SIZE),
        ).fetchall()
        with _inflight_lock:
            for m, s_utc in rows:
                if not m:
                    continue
                try:
                    ts_val = float(parse_utc_ts(s_utc)) if s_utc else now_ts
                except Exception:
                    ts_val = now_ts
                _gate_b_done[str(m)] = ts_val
    except Exception as exc:
        logging.warning("Init _gate_b_done fallito: %s", exc)
    try:
        load_helius_budget_state(conn)
    except Exception as exc:
        logging.warning("Init helius_budget_state fallito: %s", exc)
    return conn


def start_pumpportal_listener():
    def _run():
        backoff_steps = [10, 30, 60, 120]
        retry_idx = [0]
        while not _stop_event.is_set():
            try:
                def on_open(ws):
                    was_fb = _ws_state["fallback_active"]
                    down_min = int((time.time() - _ws_state["down_since"]) / 60)
                    _ws_state["connected"] = True
                    _ws_state["connected_since"] = time.time()
                    retry_idx[0] = 0
                    logging.info("PumpPortal WS connesso: iscrizione a subscribeMigration.")
                    ws.send(json.dumps({"method": "subscribeMigration"}))
                    if _ws_state["stalled"]:
                        return  # fallback stays on until the first migration (_note_migration)
                    _ws_state["fallback_active"] = False
                    if was_fb:
                        _notify_tg(f"🟢 <b>PumpPortal WS ripristinato</b> dopo {down_min}m.\nRitorno su PumpPortal (fallback GeckoTerminal disattivato).")

                def on_message(ws, message):
                    global _ws_msg_err_last_log_ts
                    try:
                        data = json.loads(message)
                        if not isinstance(data, dict):
                            return
                        mint = data.get("mint") or data.get("tokenAddress")
                        if mint and isinstance(mint, str) and len(mint) >= 32:
                            pp_meta = {
                                "pp_pool": str(data.get("pool") or "").strip() or None,
                                "pp_mc_sol": _to_float(data.get("marketCapSol")),
                            }
                            _note_migration(mint, meta=pp_meta)
                    except Exception as exc:
                        now_m = time.monotonic()
                        if now_m - _ws_msg_err_last_log_ts >= 60.0:
                            _ws_msg_err_last_log_ts = now_m
                            logging.warning("PumpPortal WS on_message parse err: %s", exc)

                def on_error(ws, error):
                    logging.warning("PumpPortal WS errore: %s", error)

                def on_close(ws, close_status_code, close_msg):
                    if _ws_state["connected"]:
                        _ws_state["connected"] = False
                        _ws_state["down_since"] = time.time()
                    wait_s = backoff_steps[min(retry_idx[0], len(backoff_steps) - 1)]
                    logging.warning("PumpPortal WS chiuso (%s). Riconnessione tra %ds...", close_status_code, wait_s)

                ws_app = websocket.WebSocketApp(
                    PUMPPORTAL_WS_URL,
                    on_open=on_open,
                    on_message=on_message,
                    on_error=on_error,
                    on_close=on_close,
                )
                _ws_state["app"] = ws_app
                ws_app.run_forever(ping_interval=30, ping_timeout=10)
            except Exception as exc:
                logging.warning("PumpPortal WS eccezione: %s", exc)
            if _stop_event.is_set():
                break
            wait_s = backoff_steps[min(retry_idx[0], len(backoff_steps) - 1)]
            retry_idx[0] += 1
            _stop_event.wait(wait_s)

    t = threading.Thread(target=_run, daemon=True, name="pumpportal-ws")
    t.start()


def drain_migration_queue(conn, now_utc):
    ws_added = 0
    fb_added = 0
    seen_ws = set()
    seen_fb = set()
    while True:
        try:
            item = migration_queue.get_nowait()
        except queue.Empty:
            break
        if isinstance(item, tuple):
            mint = item[0]
            src = item[1]
            meta = item[2] if len(item) >= 3 and isinstance(item[2], dict) else {}
        else:
            mint, src, meta = item, "pumpfun_grad", {}
        pp_pool = meta.get("pp_pool")
        pp_mc_sol = meta.get("pp_mc_sol")
        if src == "pumpfun_grad":
            if mint in seen_ws:
                continue
            seen_ws.add(mint)
            conn.execute(
                """
                INSERT INTO tokens (
                    token_address, first_seen_utc, last_seen_utc,
                    source, status, next_snapshot_at, dex_paid, pp_pool, pp_mc_sol
                )
                VALUES (?, ?, ?, 'pumpfun_grad', 'active', 0, 0, ?, ?)
                ON CONFLICT(token_address) DO UPDATE SET
                    last_seen_utc = excluded.last_seen_utc,
                    source = 'pumpfun_grad',
                    status = CASE WHEN tokens.status IN ('dead', 'stagnant') THEN 'active' ELSE tokens.status END,
                    next_snapshot_at = 0,
                    dex_miss_count = 0,
                    pp_pool = COALESCE(tokens.pp_pool, excluded.pp_pool),
                    pp_mc_sol = COALESCE(tokens.pp_mc_sol, excluded.pp_mc_sol)
                """,
                (mint, now_utc, now_utc, pp_pool, pp_mc_sol),
            )
            ws_added += 1
        else:
            if mint in seen_fb or mint in seen_ws:
                continue
            seen_fb.add(mint)
            cur = conn.execute(
                """
                INSERT INTO tokens (token_address, first_seen_utc, last_seen_utc, source, status, next_snapshot_at, dex_paid)
                VALUES (?, ?, ?, ?, 'active', 0, 0)
                ON CONFLICT(token_address) DO NOTHING
                """,
                (mint, now_utc, now_utc, src),
            )
            if cur.rowcount > 0:
                fb_added += 1
    if ws_added or fb_added:
        conn.commit()
    return ws_added, fb_added


def get_next_interval_sec(age_sec, liq=None, txns_m5=0):
    if age_sec < 15 * 60:
        return 60
    if age_sec < 40 * 60:
        if liq is not None and liq >= 15000 and txns_m5 >= 20:
            return 60
        if liq is not None and liq < 2000 and txns_m5 == 0:
            return 600
        return 300
    if age_sec < 2 * 3600:
        return 300
    if age_sec < 12 * 3600:
        return 600
    if age_sec < 48 * 3600:
        return 1800
    return 3600


def parse_utc_ts(iso_str):
    return int(datetime.fromisoformat(str(iso_str).replace("Z", "+00:00")).timestamp())


def fetch_latest_solana_tokens():
    resp = session.get(PROFILES_URL, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, list):
        return []
    addresses = [
        item["tokenAddress"]
        for item in data
        if item.get("chainId") == "solana" and item.get("tokenAddress")
    ]
    return list(dict.fromkeys(addresses))


def update_boost_flags(conn, now_utc):
    boosted = {}
    for url in (BOOSTS_LATEST_URL, BOOSTS_TOP_URL):
        try:
            resp = session.get(url, timeout=15)
            if resp.status_code != 200:
                continue
            items = resp.json()
            if not isinstance(items, list):
                continue
            for item in items:
                if item.get("chainId") == "solana" and item.get("tokenAddress"):
                    addr = item["tokenAddress"]
                    amt = float(item.get("totalAmount") or item.get("amount") or 0)
                    boosted[addr] = max(boosted.get(addr, 0.0), amt)
        except Exception as exc:
            logging.warning("Errore lettura boosts (%s): %s", url, exc)

    updated = 0
    for addr, amt in boosted.items():
        cur = conn.execute(
            """
            UPDATE tokens
            SET has_boost = 1,
                boost_total_amount = MAX(COALESCE(boost_total_amount, 0), ?),
                first_boost_amount = COALESCE(first_boost_amount, ?),
                next_snapshot_at = CASE WHEN first_boost_utc IS NULL THEN 0 ELSE next_snapshot_at END,
                first_boost_utc = COALESCE(first_boost_utc, ?),
                last_seen_utc = ?
            WHERE token_address = ?
            """,
            (amt, amt, now_utc, now_utc, addr),
        )
        updated += cur.rowcount
    # Commit even when nothing matched: the UPDATEs opened a write transaction either way,
    # and leaving it open would hold the DB write lock through the RugCheck HTTP calls.
    conn.commit()
    return updated


_HELIUS_ALERT_LAST_TS = 0.0
_HELIUS_ALERT_COOLDOWN = 6 * 3600


def _alert_helius_error(reason: str) -> None:
    global _HELIUS_ALERT_LAST_TS
    safe_reason = _mask_secrets(reason)
    logging.warning("Helius errore: %s", safe_reason)
    now_ts = time.time()
    if now_ts - _HELIUS_ALERT_LAST_TS >= _HELIUS_ALERT_COOLDOWN:
        _HELIUS_ALERT_LAST_TS = now_ts
        _notify_tg(f"⚠️ <b>COLLECTOR — ERRORE HELIUS</b>\n<code>{html.escape(safe_reason[:250])}</code>\n(Prossimo alert tra max 6h)")


_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_ED25519_P = 2**255 - 19
_ED25519_D = (-121665 * pow(121666, _ED25519_P - 2, _ED25519_P)) % _ED25519_P


def _is_on_curve(pubkey: str) -> bool:
    try:
        n = 0
        for ch in pubkey:
            n = n * 58 + _B58_ALPHABET.index(ch)
        raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
        b = b"\x00" * (len(pubkey) - len(pubkey.lstrip("1"))) + raw
        if len(b) != 32:
            return False
        y = int.from_bytes(b, "little") & ((1 << 255) - 1)
        if y >= _ED25519_P:
            return False
        y2 = (y * y) % _ED25519_P
        u = (y2 - 1) % _ED25519_P
        v = (_ED25519_D * y2 + 1) % _ED25519_P
        x2 = (u * pow(v, _ED25519_P - 2, _ED25519_P)) % _ED25519_P
        if x2 == 0:
            return True
        x = pow(x2, (_ED25519_P + 3) // 8, _ED25519_P)
        if (x * x - x2) % _ED25519_P != 0:
            x = (x * pow(2, (_ED25519_P - 1) // 4, _ED25519_P)) % _ED25519_P
        return (x * x - x2) % _ED25519_P == 0
    except Exception:
        return True


def _helius_rate_limit_wait() -> None:
    global _last_helius_req_ts
    now = time.time()
    wait = HELIUS_MIN_INTERVAL_SEC - (now - _last_helius_req_ts)
    if wait > 0:
        time.sleep(wait)
    _last_helius_req_ts = time.time()


def fetch_helius_holder_count(mint_addr, http_sess=None, budget: HeliusBudgetGuard | None = None):
    if not HELIUS_RPC_URL:
        return None, None
    guard = budget if budget is not None else _helius_budget
    if not guard.can_spend("A"):
        return None, None
    sess = http_sess if http_sess is not None else _worker_session
    owner_amounts = {}
    cursor = None
    for _ in range(HELIUS_MAX_PAGES):
        params = {
            "mint": mint_addr,
            "limit": 1000,
            "options": {"showZeroBalance": False},
        }
        if cursor:
            params["cursor"] = cursor
        payload = {
            "jsonrpc": "2.0",
            "id": "holder-count",
            "method": "getTokenAccounts",
            "params": params,
        }
        _helius_rate_limit_wait()
        try:
            resp = sess.post(HELIUS_RPC_URL, json=payload, timeout=15)
        except Exception as exc:
            guard.record_call("A", None)
            _alert_helius_error(f"getTokenAccounts exc: {exc}")
            return None, None
        guard.record_call("A", resp.status_code)
        if resp.status_code != 200:
            _alert_helius_error(f"HTTP {resp.status_code}: {resp.text[:160]}")
            return None, None
        body = resp.json()
        if body.get("error"):
            _alert_helius_error(f"RPC error: {body.get('error')}")
            return None, None
        result = body.get("result")
        if not result:
            return None, None
        accounts = result.get("token_accounts") or []
        for acc in accounts:
            amt = acc.get("amount") or 0
            owner = acc.get("owner")
            if amt > 0 and owner:
                owner_amounts[owner] = owner_amounts.get(owner, 0) + amt
        cursor = result.get("cursor")
        if not cursor or len(accounts) < 1000:
            break
    total_amt = sum(owner_amounts.values())
    min_real = total_amt * 0.0001  # >= 0.01% della supply (filtra dust wallet)
    real_cnt = sum(1 for v in owner_amounts.values() if v >= min_real) if total_amt > 0 else 0
    return len(owner_amounts), real_cnt


def parse_helius_microstructure(txs) -> dict:
    """Compute wash-trading / unique-signer microstructure metrics from Helius Enhanced Tx payload."""
    if not isinstance(txs, list):
        return {
            "tx_sample_n": 0, "unique_signers": 0,
            "tx_per_signer": None, "repeat_signer_pct": None, "top1_signer_share_pct": None,
        }
    signers = []
    for tx in txs:
        if not isinstance(tx, dict):
            continue
        fp = str(tx.get("feePayer") or "").strip()
        if fp:
            signers.append(fp)
    n = len(signers)
    if n == 0:
        return {
            "tx_sample_n": 0, "unique_signers": 0,
            "tx_per_signer": None, "repeat_signer_pct": None, "top1_signer_share_pct": None,
        }
    counts = Counter(signers)
    uniq = len(counts)
    tx_per_signer = round(n / uniq, 3)
    repeat_signers = sum(1 for c in counts.values() if c >= 2)
    repeat_signer_pct = round(100.0 * repeat_signers / uniq, 2)
    top1_share_pct = round(100.0 * max(counts.values()) / n, 2)
    return {
        "tx_sample_n": n,
        "unique_signers": uniq,
        "tx_per_signer": tx_per_signer,
        "repeat_signer_pct": repeat_signer_pct,
        "top1_signer_share_pct": top1_share_pct,
    }


def fetch_helius_microstructure(pair_addr: str, http_sess=None, budget: HeliusBudgetGuard | None = None) -> dict | None:
    if not HELIUS_ENHANCED_TX_URL or not pair_addr:
        return None
    guard = budget if budget is not None else _helius_budget
    if not guard.can_spend("B"):
        return None
    sess = http_sess if http_sess is not None else _worker_session
    _helius_rate_limit_wait()
    try:
        resp = sess.get(HELIUS_ENHANCED_TX_URL.format(pair_addr), timeout=15)
    except Exception as exc:
        guard.record_call("B", None)
        _alert_helius_error(f"enhanced_tx exc: {exc}")
        return None
    guard.record_call("B", resp.status_code)
    if resp.status_code != 200:
        _alert_helius_error(f"Enhanced Tx HTTP {resp.status_code}: {resp.text[:160]}")
        return None
    try:
        data = resp.json()
    except Exception:
        return None
    return parse_helius_microstructure(data)


def parse_rugcheck_report(data: dict | None, fs_utc: str | None, now_dt: datetime | None = None) -> dict | None:
    """Parse a RugCheck /report payload including 0-credit T0 fields. Returns None if report is incomplete."""
    if not isinstance(data, dict):
        return None
    token_info = data.get("token") or {}
    if not isinstance(token_info, dict):
        token_info = {}
    has_auth = all(k in token_info or k in data for k in ("mintAuthority", "freezeAuthority"))
    if not has_auth:
        return None

    score = data.get("score_normalised")
    if score is None:
        score = data.get("score")

    mint_auth = token_info.get("mintAuthority", data.get("mintAuthority"))
    freeze_auth = token_info.get("freezeAuthority", data.get("freezeAuthority"))
    mint_revoked = 1 if not mint_auth else 0
    freeze_revoked = 1 if not freeze_auth else 0

    top_holders = data.get("topHolders") or []
    top10_pct = round(sum((h.get("pct") or 0) for h in top_holders[:10]), 2) if top_holders else None

    excluded_addrs = {
        "11111111111111111111111111111111",
        "1nc1nerator11111111111111111111111111111111",
    }
    markets = data.get("markets") or []
    for m in markets:
        if not isinstance(m, dict):
            continue
        for k in ("pubkey", "liquidityA", "liquidityB"):
            if m.get(k):
                excluded_addrs.add(m[k])
    for acc, info in (data.get("knownAccounts") or {}).items():
        t = str((info or {}).get("type") or "").upper()
        n = str((info or {}).get("name") or "").lower()
        if t in ("AMM", "LOCKER", "BURN") or any(
            w in n for w in ("raydium", "pumpswap", "pump.fun", "meteora", "orca", "burn", "lock")
        ):
            excluded_addrs.add(acc)
    clean_holders = [
        h for h in top_holders
        if isinstance(h, dict)
        and h.get("address") not in excluded_addrs
        and h.get("owner") not in excluded_addrs
        and (not h.get("owner") or _is_on_curve(h["owner"]))
    ]
    top1_clean_pct = (
        round(float(clean_holders[0].get("pct") or 0.0), 2)
        if clean_holders else (0.0 if top_holders else None)
    )
    top5_clean_pct = (
        round(sum((h.get("pct") or 0) for h in clean_holders[:5]), 2)
        if top_holders else None
    )
    top10_clean_pct = (
        round(sum((h.get("pct") or 0) for h in clean_holders[:10]), 2)
        if top_holders else None
    )

    raw_ins = data.get("graphInsidersDetected")
    insiders_detected = int(raw_ins) if raw_ins is not None else None
    ins_pct_th = sum((h.get("pct") or 0) for h in clean_holders if h.get("insider")) if top_holders else 0.0
    ins_nets = data.get("insiderNetworks") or []
    supply_raw = _to_float(token_info.get("supply")) or 0.0
    ins_pct_net = 0.0
    if ins_nets and supply_raw > 0:
        net_amt = sum(float(n.get("tokenAmount") or 0) for n in ins_nets if isinstance(n, dict))
        ins_pct_net = min(100.0, (net_amt / supply_raw) * 100.0)
    elif ins_nets and top_holders:
        th0_amt = float(top_holders[0].get("amount") or 0)
        th0_pct = float(top_holders[0].get("pct") or 0)
        if th0_amt > 0 and th0_pct > 0:
            est_supply = th0_amt / (th0_pct / 100.0)
            net_amt = sum(float(n.get("tokenAmount") or 0) for n in ins_nets if isinstance(n, dict))
            ins_pct_net = min(100.0, (net_amt / est_supply) * 100.0)
    insider_pct = round(max(ins_pct_th, ins_pct_net), 2) if (top_holders or ins_nets) else None

    lp_locked_vals = []
    for m in markets:
        if not isinstance(m, dict):
            continue
        lp = m.get("lp") or {}
        if lp.get("lpLockedPct") is not None:
            lp_locked_vals.append(float(lp["lpLockedPct"]))
    lp_locked_pct = round(max(lp_locked_vals), 2) if lp_locked_vals else None

    risks = data.get("risks") or []
    risks_summary = "; ".join(r.get("name", "") for r in risks if isinstance(r, dict) and r.get("name"))

    rc_now_dt = now_dt if now_dt is not None else datetime.now(timezone.utc)
    rc_now_utc = rc_now_dt.isoformat()
    fs_ts = None
    try:
        if fs_utc:
            fs_ts = parse_utc_ts(fs_utc)
    except Exception:
        fs_ts = None
    rc_delay = round(max(0.0, rc_now_dt.timestamp() - fs_ts), 1) if fs_ts is not None else None
    is_t0 = (rc_delay is not None and rc_delay <= 180.0)

    det_at = data.get("detectedAt")
    curve_dur = None
    if det_at and fs_ts is not None:
        try:
            det_ts = parse_utc_ts(det_at)
            d_sec = float(fs_ts - det_ts)
            if 0.0 <= d_sec <= 30 * 86400:
                curve_dur = round(d_sec, 1)
        except Exception:
            curve_dur = None

    # 0-credit T0 fields (strictly guarded by rc_delay_sec <= 180)
    deployer_wallet = str(data.get("creator") or "").strip() or None
    creator_bal = _to_float(data.get("creatorBalance"))
    dev_hold_pct = None
    if deployer_wallet and creator_bal is not None:
        if creator_bal <= 0:
            dev_hold_pct = 0.0
        elif supply_raw > 0:
            raw_pct = (creator_bal / supply_raw) * 100.0
            if raw_pct <= 100.0:
                dev_hold_pct = round(raw_pct, 4)
            else:
                # Fallback if creatorBalance is raw-scaled while supply is human-scaled
                decs = _to_int(token_info.get("decimals"))
                if decs is not None and decs > 0:
                    adj_pct = (creator_bal / (10 ** decs) / supply_raw) * 100.0
                    if 0.0 <= adj_pct <= 100.0:
                        dev_hold_pct = round(adj_pct, 4)
    rc_total_holders = _to_int(data.get("totalHolders"))
    rc_rugged = (1 if data.get("rugged") else 0) if "rugged" in data else None
    tmeta = data.get("tokenMeta") or {}
    rc_mutable = (1 if tmeta.get("mutable") else 0) if (isinstance(tmeta, dict) and "mutable" in tmeta) else None
    rc_markets_cnt = len(markets) if "markets" in data else None

    return {
        "score": score,
        "mint_revoked": mint_revoked,
        "freeze_revoked": freeze_revoked,
        "top10_pct": top10_pct,
        "top10_clean_pct": top10_clean_pct,
        "insiders_detected": insiders_detected,
        "insider_pct": insider_pct,
        "lp_locked_pct": lp_locked_pct,
        "risks_summary": risks_summary,
        "rc_now_utc": rc_now_utc,
        "rc_delay": rc_delay,
        "rc_score_t0": score if is_t0 else None,
        "top10_clean_t0": top10_clean_pct if is_t0 else None,
        "insider_pct_t0": insider_pct if is_t0 else None,
        "risks_t0": risks_summary if is_t0 else None,
        "det_at": str(det_at) if det_at else None,
        "curve_dur": curve_dur,
        "deployer_wallet": deployer_wallet if is_t0 else None,
        "dev_hold_pct_t0": dev_hold_pct if is_t0 else None,
        "rc_total_holders_t0": rc_total_holders if is_t0 else None,
        "top1_clean_t0": top1_clean_pct if is_t0 else None,
        "top5_clean_t0": top5_clean_pct if is_t0 else None,
        "rc_rugged_t0": rc_rugged if is_t0 else None,
        "rc_mutable_meta": rc_mutable if is_t0 else None,
        "rc_markets_count_t0": rc_markets_cnt if is_t0 else None,
    }


def _rc_row_tuple(addr: str, parsed: dict) -> tuple:
    return (
        parsed["score"], parsed["mint_revoked"], parsed["freeze_revoked"],
        parsed["top10_pct"], parsed["top10_clean_pct"],
        parsed["insiders_detected"], parsed["insider_pct"],
        parsed["lp_locked_pct"], parsed["risks_summary"],
        parsed["rc_now_utc"], parsed["rc_delay"],
        parsed["rc_score_t0"], parsed["top10_clean_t0"], parsed["insider_pct_t0"], parsed["risks_t0"],
        parsed["det_at"], parsed["curve_dur"],
        parsed["deployer_wallet"], parsed["dev_hold_pct_t0"], parsed["rc_total_holders_t0"],
        parsed["top1_clean_t0"], parsed["top5_clean_t0"],
        parsed["rc_rugged_t0"], parsed["rc_mutable_meta"], parsed["rc_markets_count_t0"],
        addr,
    )


_RC_UPDATE_SQL = """
    UPDATE tokens
    SET rugcheck_checked = 1,
        rugcheck_attempts = rugcheck_attempts + 1,
        rugcheck_score = ?,
        mint_revoked = ?,
        freeze_revoked = ?,
        top10_holders_pct = ?,
        top10_clean_pct = ?,
        insiders_detected = ?,
        insider_pct = ?,
        lp_locked_pct = ?,
        risks_summary = ?,
        rc_checked_at_utc = COALESCE(rc_checked_at_utc, ?),
        rc_delay_sec = COALESCE(rc_delay_sec, ?),
        rc_score_t0 = COALESCE(rc_score_t0, ?),
        top10_clean_t0 = COALESCE(top10_clean_t0, ?),
        insider_pct_t0 = COALESCE(insider_pct_t0, ?),
        risks_t0 = COALESCE(risks_t0, ?),
        token_detected_at_utc = COALESCE(token_detected_at_utc, ?),
        curve_duration_sec = COALESCE(curve_duration_sec, ?),
        deployer_wallet = COALESCE(deployer_wallet, ?),
        dev_hold_pct_t0 = COALESCE(dev_hold_pct_t0, ?),
        rc_total_holders_t0 = COALESCE(rc_total_holders_t0, ?),
        top1_clean_t0 = COALESCE(top1_clean_t0, ?),
        top5_clean_t0 = COALESCE(top5_clean_t0, ?),
        rc_rugged_t0 = COALESCE(rc_rugged_t0, ?),
        rc_mutable_meta = COALESCE(rc_mutable_meta, ?),
        rc_markets_count_t0 = COALESCE(rc_markets_count_t0, ?)
    WHERE token_address = ?
"""


def run_rugcheck_t0(conn):
    """Synchronous RugCheck helper preserved for direct callers / backward compatibility."""
    pending = conn.execute(
        """
        SELECT token_address, first_seen_utc FROM tokens
        WHERE status = 'active' AND rugcheck_checked = 0 AND rugcheck_attempts < 3
        ORDER BY first_seen_utc DESC
        LIMIT ?
        """,
        (RUGCHECK_MAX_PER_CYCLE,),
    ).fetchall()

    if not pending:
        return 0

    ok_updates = []
    fail_addrs = []
    for addr, fs_utc in pending:
        try:
            resp = session.get(RUGCHECK_URL.format(addr), timeout=15)
            if resp.status_code == 429:
                logging.warning("RugCheck HTTP 429: stop per questo ciclo (%d token rinviati)", len(pending) - len(ok_updates) - len(fail_addrs))
                break
            if resp.status_code == 200:
                parsed = parse_rugcheck_report(resp.json(), fs_utc)
                if parsed is None:
                    logging.warning("RugCheck %s: report senza mint/freeze authority, ritento", addr[:8])
                    fail_addrs.append((addr,))
                    time.sleep(0.4)
                    continue
                ok_updates.append(_rc_row_tuple(addr, parsed))
            else:
                fail_addrs.append((addr,))
        except Exception as exc:
            logging.warning("RugCheck errore su %s: %s", addr[:8], exc)
            fail_addrs.append((addr,))
        time.sleep(0.4)

    if ok_updates:
        conn.executemany(_RC_UPDATE_SQL, ok_updates)
    if fail_addrs:
        conn.executemany(
            "UPDATE tokens SET rugcheck_attempts = rugcheck_attempts + 1 WHERE token_address = ?",
            fail_addrs,
        )
    conn.commit()
    return len(ok_updates)


def _enqueue_async_task(task: tuple) -> bool:
    try:
        _async_task_queue.put_nowait(task)
        return True
    except queue.Full:
        return False


def _release_inflight_for_result(res: tuple) -> None:
    """Thread-safe cleanup of inflight dedup keys matching a result tuple."""
    if not res:
        return
    kind = res[0]
    with _inflight_lock:
        if kind in ("rc_ok", "rc_fail", "rc_429"):
            _inflight_rc.discard(res[1])
        elif kind in ("gate_a_ok", "gate_a_miss"):
            _inflight_gate_a.discard((res[1], int(res[2])))
        elif kind in ("gate_b_ok", "gate_b_miss"):
            _inflight_gate_b.discard(res[1])


def _put_async_result(res: tuple) -> bool:
    global _result_full_last_log_ts
    try:
        _async_result_queue.put_nowait(res)
        return True
    except queue.Full:
        _release_inflight_for_result(res)
        now_m = time.monotonic()
        if now_m - _result_full_last_log_ts >= 60.0:
            _result_full_last_log_ts = now_m
            logging.warning("Async result_queue piena: scarto risultato %s e rilascio inflight", res[0])
        return False


def enqueue_rugcheck_t0(conn) -> int:
    """Non-blocking dispatch of pending RugCheck T0 checks to the async worker thread."""
    pending = conn.execute(
        """
        SELECT token_address, first_seen_utc FROM tokens
        WHERE status = 'active' AND rugcheck_checked = 0 AND rugcheck_attempts < 3
        ORDER BY first_seen_utc DESC
        LIMIT ?
        """,
        (RUGCHECK_MAX_PER_CYCLE,),
    ).fetchall()
    queued = 0
    for addr, fs_utc in pending:
        with _inflight_lock:
            if addr in _inflight_rc:
                continue
            _inflight_rc.add(addr)
        if _enqueue_async_task(("rc", addr, fs_utc)):
            queued += 1
        else:
            with _inflight_lock:
                _inflight_rc.discard(addr)
            break
    return queued


def process_one_async_task(task: tuple, http_sess=None, budget: HeliusBudgetGuard | None = None) -> tuple | None:
    """Execute one background HTTP task (no SQLite access!) and return a result tuple."""
    sess = http_sess if http_sess is not None else _worker_session
    kind = task[0]
    if kind == "rc":
        _, addr, fs_utc = task
        try:
            resp = sess.get(RUGCHECK_URL.format(addr), timeout=15)
            if resp.status_code == 429:
                logging.warning("RugCheck async HTTP 429 su %s: ritento al prossimo ciclo", addr[:8])
                return ("rc_429", addr)
            if resp.status_code == 200:
                parsed = parse_rugcheck_report(resp.json(), fs_utc)
                if parsed is None:
                    logging.warning("RugCheck %s: report senza mint/freeze authority, ritento", addr[:8])
                    return ("rc_fail", addr)
                return ("rc_ok", addr, parsed)
            return ("rc_fail", addr)
        except Exception as exc:
            logging.warning("RugCheck async errore su %s: %s", addr[:8], exc)
            return ("rc_fail", addr)
        finally:
            time.sleep(0.35)

    if kind == "gate_a":
        _, addr, cp_sec, snap_utc, liq_f = task
        hc, rhc = fetch_helius_holder_count(addr, http_sess=sess, budget=budget)
        if hc is None:
            return ("gate_a_miss", addr, cp_sec)
        return ("gate_a_ok", addr, cp_sec, snap_utc, hc, rhc, liq_f)

    if kind == "gate_b":
        _, addr, pair_addr, snap_utc, age_sec, liq_f, tx_m5 = task
        micro = fetch_helius_microstructure(pair_addr, http_sess=sess, budget=budget)
        if micro is None:
            return ("gate_b_miss", addr)
        return ("gate_b_ok", addr, pair_addr, snap_utc, int(age_sec), float(liq_f), int(tx_m5), micro)

    return None


def _cp_next_idx(cp_sec: int) -> int:
    try:
        return HOLDER_CHECKPOINTS.index(int(cp_sec)) + 1
    except ValueError:
        return len(HOLDER_CHECKPOINTS)


def flush_async_results(conn) -> dict[str, int]:
    """Single-writer DB flush of completed RugCheck + Helius Gate A/B results in one fast transaction."""
    stats = {"rc_ok": 0, "rc_fail": 0, "ha_ok": 0, "hb_ok": 0}
    rc_ok_rows = []
    rc_fail_rows = []
    ga_cp_rows = []
    ga_snap_rows = []
    ga_tok_rows = []
    ga_giveup_rows = []
    gb_rows = []

    while True:
        try:
            res = _async_result_queue.get_nowait()
        except queue.Empty:
            break
        kind = res[0]
        if kind == "rc_ok":
            _, addr, parsed = res
            rc_ok_rows.append(_rc_row_tuple(addr, parsed))
            with _inflight_lock:
                _inflight_rc.discard(addr)
        elif kind == "rc_fail":
            _, addr = res
            rc_fail_rows.append((addr,))
            with _inflight_lock:
                _inflight_rc.discard(addr)
        elif kind == "rc_429":
            _, addr = res
            with _inflight_lock:
                _inflight_rc.discard(addr)
        elif kind == "gate_a_ok":
            _, addr, cp_sec, snap_utc, hc, rhc, liq_f = res
            cp_i = int(cp_sec)
            ga_cp_rows.append((addr, cp_i, snap_utc, hc, rhc, liq_f))
            ga_snap_rows.append((hc, rhc, addr, snap_utc))
            ga_tok_rows.append((hc, _cp_next_idx(cp_i), addr))
            with _inflight_lock:
                _inflight_gate_a.discard((addr, cp_i))
                _gate_a_retries.pop((addr, cp_i), None)
        elif kind == "gate_a_miss":
            _, addr, cp_sec = res
            cp_i = int(cp_sec)
            give_up = False
            with _inflight_lock:
                _inflight_gate_a.discard((addr, cp_i))
                retries = _gate_a_retries.get((addr, cp_i), 0) + 1
                if retries >= HELIUS_GATE_A_MAX_RETRIES:
                    _gate_a_retries.pop((addr, cp_i), None)
                    give_up = True
                else:
                    _gate_a_retries[(addr, cp_i)] = retries
            if give_up:
                ga_giveup_rows.append((_cp_next_idx(cp_i), addr))
                logging.warning(
                    "Helius Gate A skip %s cp=%ds dopo %d retry falliti",
                    str(addr)[:8], cp_i, HELIUS_GATE_A_MAX_RETRIES,
                )
        elif kind == "gate_b_ok":
            _, addr, pair_addr, snap_utc, age_sec, liq_f, tx_m5, micro = res
            gb_rows.append((
                addr, pair_addr, snap_utc, age_sec, liq_f, tx_m5,
                micro["tx_sample_n"], micro["unique_signers"],
                micro["tx_per_signer"], micro["repeat_signer_pct"], micro["top1_signer_share_pct"],
            ))
            with _inflight_lock:
                _inflight_gate_b.discard(addr)
                _gate_b_done[addr] = time.time()
        elif kind == "gate_b_miss":
            _, addr = res
            with _inflight_lock:
                _inflight_gate_b.discard(addr)

    if rc_ok_rows or rc_fail_rows or ga_cp_rows or ga_giveup_rows or gb_rows:
        if rc_ok_rows:
            conn.executemany(_RC_UPDATE_SQL, rc_ok_rows)
            stats["rc_ok"] = len(rc_ok_rows)
        if rc_fail_rows:
            conn.executemany(
                "UPDATE tokens SET rugcheck_attempts = rugcheck_attempts + 1 WHERE token_address = ?",
                rc_fail_rows,
            )
            stats["rc_fail"] = len(rc_fail_rows)
        if ga_cp_rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO holder_checkpoints (
                    mint, checkpoint_sec, sampled_at_utc, holder_count, real_holder_count, liq_usd
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                ga_cp_rows,
            )
            conn.executemany(
                """
                UPDATE snapshots
                SET holder_count = ?, real_holder_count = ?
                WHERE token_address = ? AND collected_at_utc = ?
                """,
                ga_snap_rows,
            )
            conn.executemany(
                "UPDATE tokens SET latest_holder_count = ?, "
                "next_holder_cp_idx = MAX(COALESCE(next_holder_cp_idx, 0), ?) "
                "WHERE token_address = ?",
                ga_tok_rows,
            )
            stats["ha_ok"] = len(ga_cp_rows)
        if ga_giveup_rows:
            conn.executemany(
                "UPDATE tokens SET next_holder_cp_idx = MAX(COALESCE(next_holder_cp_idx, 0), ?) "
                "WHERE token_address = ?",
                ga_giveup_rows,
            )
        if gb_rows:
            conn.executemany(
                """
                INSERT OR IGNORE INTO token_microstructure (
                    mint, pair_address, sampled_at_utc, age_sec, liq_usd, tx_m5,
                    tx_sample_n, unique_signers, tx_per_signer, repeat_signer_pct, top1_signer_share_pct
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                gb_rows,
            )
            stats["hb_ok"] = len(gb_rows)
        conn.commit()
    save_helius_budget_state(conn)
    return stats


def start_async_worker() -> None:
    global _worker_started, _worker_thread
    if _worker_started and _worker_thread is not None and _worker_thread.is_alive():
        return
    _worker_started = True

    def _run():
        while not _stop_event.is_set():
            try:
                task = _async_task_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            except Exception:
                continue
            try:
                res = process_one_async_task(task)
                if res is not None:
                    _put_async_result(res)
            except Exception as exc:
                logging.warning("Async telemetry worker err: %s", _mask_secrets(str(exc)))
                # Ensure inflight dedup never leaks on unexpected exception
                try:
                    kind = task[0]
                    with _inflight_lock:
                        if kind == "rc":
                            _inflight_rc.discard(task[1])
                        elif kind == "gate_a":
                            _inflight_gate_a.discard((task[1], int(task[2])))
                        elif kind == "gate_b":
                            _inflight_gate_b.discard(task[1])
                except Exception:
                    pass

    t = threading.Thread(target=_run, daemon=True, name="telemetry-worker")
    _worker_thread = t
    t.start()


def collect_cycle(conn):
    t_cycle_start = time.monotonic()
    now_dt = datetime.now(timezone.utc)
    now_utc = now_dt.isoformat()
    now_ts = int(now_dt.timestamp())

    # 0. Single-writer flush dei risultati pronti dal worker asincrono (RugCheck + Helius Gate A/B)
    flushed = flush_async_results(conn)
    prune_gate_b_done(now_ts)

    # 1. Controllo stato PumpPortal WS + fallback GeckoTerminal + alert immediato
    now_wall = time.time()
    _check_ws_stall(now_wall, grads_1h=_recent_grads_1h(conn, now_wall))
    if not _ws_state["connected"] or _ws_state["stalled"]:
        down_sec = now_wall - _ws_state["down_since"]
        if down_sec >= WS_FALLBACK_AFTER_SEC:
            if not _ws_state["fallback_active"]:
                _ws_state["fallback_active"] = True
                if _ws_state["stalled"]:
                    if (now_wall - float(_ws_state.get("last_stall_alert_ts") or 0.0)) >= WS_STALL_ALERT_COOLDOWN_SEC:
                        _ws_state["last_stall_alert_ts"] = now_wall
                        _ws_state["stall_alert_sent"] = True
                        thresh = int(_ws_state.get("stall_threshold_sec") or WS_STALL_SEC)
                        _notify_tg(
                            f"⚠️ <b>PumpPortal WS silenzioso (&gt;{thresh}s)</b>: connesso ma 0 migrazioni.\n"
                            "Riconnessione forzata + fallback automatico <b>GeckoTerminal (PumpSwap)</b>."
                        )
                    else:
                        _ws_state["stall_alert_sent"] = False
                else:
                    _notify_tg(
                        "⚠️ <b>PumpPortal WS down</b> (502/disconnesso).\n"
                        "Attivato fallback automatico <b>GeckoTerminal (PumpSwap)</b>."
                    )
            fetch_geckoterminal_pumpswap_fallback()

    # Nuovi token graduated da PumpPortal WS vs fallback GeckoTerminal (contatori separati)
    grad_added, fb_queued = drain_migration_queue(conn, now_utc)

    # 2. Nuovi profili da DexScreener (aggiorna anche dex_paid se il token era già entrato da Pump.fun)
    try:
        new_addrs = fetch_latest_solana_tokens()
    except Exception as exc:
        logging.warning("DexScreener token-profiles KO: %s (ciclo prosegue)", exc)
        new_addrs = []
    for addr in new_addrs:
        conn.execute(
            """
            INSERT INTO tokens (
                token_address, first_seen_utc, last_seen_utc,
                source, status, next_snapshot_at, dex_paid, first_dex_paid_utc
            )
            VALUES (?, ?, ?, 'dexscreener_profile', 'active', 0, 1, ?)
            ON CONFLICT(token_address) DO UPDATE SET
                last_seen_utc = excluded.last_seen_utc,
                dex_paid = 1,
                first_dex_paid_utc = COALESCE(tokens.first_dex_paid_utc, excluded.first_dex_paid_utc)
            """,
            (addr, now_utc, now_utc, now_utc),
        )
    conn.commit()

    # 3. Aggiorna flag Boosts sui token tracciati
    boost_hits = update_boost_flags(conn, now_utc)

    # 4. Accoda controlli sicurezza on-chain RugCheck a T0 nel worker asincrono (0 ms blocking su K1/K2)
    rc_queued = enqueue_rugcheck_t0(conn)

    # 5. Token attivi con snapshot in scadenza
    due_rows = conn.execute(
        """
        SELECT token_address, first_seen_utc, next_holder_cp_idx, source
        FROM tokens
        WHERE status = 'active' AND next_snapshot_at <= ?
        ORDER BY next_snapshot_at ASC
        """,
        (now_ts,),
    ).fetchall()

    if not due_rows:
        dur = time.monotonic() - t_cycle_start
        logging.info(
            "Nessuno snapshot in scadenza | dur:%.2fs | Graduated:%d | Boosts:%d | rc_q:%d rc_ok:%d | ha_ok:%d hb_ok:%d",
            dur, grad_added, boost_hits, rc_queued, flushed["rc_ok"], flushed["ha_ok"], flushed["hb_ok"],
        )
        return

    meta_map = {
        addr: {"first_seen_ts": parse_utc_ts(fs), "cp_idx": cp_idx, "source": src}
        for addr, fs, cp_idx, src in due_rows
    }
    due_addrs = [addr for addr, _, _, _ in due_rows]

    inserted = 0
    helius_a_queued = 0
    helius_b_queued = 0
    closed_dead = 0
    closed_stagnant = 0
    closed_completed = 0

    for i in range(0, len(due_addrs), 30):
        batch = due_addrs[i:i + 30]
        try:
            resp = session.get(TOKENS_URL.format(",".join(batch)), timeout=15)
            resp.raise_for_status()
            pairs = resp.json()
        except Exception as exc:
            logging.warning("DexScreener tokens batch %d KO: %s (ritento al prossimo ciclo)", i // 30 + 1, exc)
            continue
        if not isinstance(pairs, list):
            logging.warning("DexScreener tokens batch %d: risposta non valida (%s), ritento", i // 30 + 1, type(pairs).__name__)
            continue

        snap_dt = datetime.now(timezone.utc)
        snap_utc = snap_dt.isoformat()
        snap_ts = int(snap_dt.timestamp())

        best_pair_by_token = {}
        for p in pairs:
            base = p.get("baseToken") or {}
            addr = base.get("address")
            if not addr:
                continue
            liq = (p.get("liquidity") or {}).get("usd") or 0
            prev = best_pair_by_token.get(addr)
            if prev is None or liq > ((prev.get("liquidity") or {}).get("usd") or 0):
                best_pair_by_token[addr] = p

        # Raccolta dati in memoria senza aprire lock di scrittura DB (zero chiamate Helius sincrone)
        missing_dead = []
        missing_resched = []
        snap_rows = []
        token_updates_basic = []

        for addr in batch:
            age_sec = max(0, snap_ts - meta_map[addr]["first_seen_ts"])
            age_min = round(age_sec / 60.0, 2)
            cp_idx = meta_map[addr]["cp_idx"]
            tok_src = meta_map[addr]["source"]
            p = best_pair_by_token.get(addr)

            if p is None:
                next_ts = snap_ts + get_next_interval_sec(age_sec)
                if age_sec >= 30 * 60:
                    missing_dead.append((DEX_MISS_DEAD, next_ts, addr))
                else:
                    missing_resched.append((next_ts, addr))
                continue

            base = p.get("baseToken") or {}
            vol = p.get("volume") or {}
            txns = p.get("txns") or {}
            m5 = txns.get("m5") or {}
            h1 = txns.get("h1") or {}
            pc = p.get("priceChange") or {}
            boosts_obj = p.get("boosts") or {}
            liq = (p.get("liquidity") or {}).get("usd")
            vol_h1 = vol.get("h1") or 0
            buys_h1 = h1.get("buys") or 0
            liq_f = float(liq or 0.0)
            vol_m5_cur = float(vol.get("m5") or 0.0)
            buys_m5_i = int(m5.get("buys") or 0)
            sells_m5_i = int(m5.get("sells") or 0)
            txns_m5_cur = buys_m5_i + sells_m5_i
            price_chg_m5 = _to_float(pc.get("m5"))
            price_chg_h1 = _to_float(pc.get("h1"))
            boosts_active = _to_int(boosts_obj.get("active")) if isinstance(boosts_obj, dict) else None
            has_x, has_tg, has_web, socials_cnt = extract_dex_socials(p)
            pair_addr = str(p.get("pairAddress") or "").strip()

            # Helius Gate A (Holder 4-checkpoint: T0/+5m/+15m/+1h, solo pumpfun_grad, Liq>=10k, tx_m5>=5)
            # Note: next_holder_cp_idx advances ONLY when the checkpoint expires or completes/exhausts retries in flush_async_results.
            new_cp_idx = int(cp_idx or 0)
            while new_cp_idx < len(HOLDER_CHECKPOINTS):
                cp_sec = HOLDER_CHECKPOINTS[new_cp_idx]
                max_age = HOLDER_CP_MAX_AGE.get(cp_sec, cp_sec + 300)
                if age_sec > max_age:
                    with _inflight_lock:
                        _gate_a_retries.pop((addr, cp_sec), None)
                    new_cp_idx += 1
                else:
                    break
            if (
                HELIUS_RPC_URL
                and tok_src == "pumpfun_grad"
                and new_cp_idx < len(HOLDER_CHECKPOINTS)
                and age_sec >= HOLDER_CHECKPOINTS[new_cp_idx]
                and liq_f >= 10000.0
                and txns_m5_cur >= 5
                and _helius_budget.can_spend("A")
            ):
                cp_sec = HOLDER_CHECKPOINTS[new_cp_idx]
                should_q = False
                with _inflight_lock:
                    if (addr, cp_sec) not in _inflight_gate_a:
                        _inflight_gate_a.add((addr, cp_sec))
                        should_q = True
                if should_q:
                    if _enqueue_async_task(("gate_a", addr, cp_sec, snap_utc, liq_f)):
                        helius_a_queued += 1
                    else:
                        with _inflight_lock:
                            _inflight_gate_a.discard((addr, cp_sec))

            # Helius Gate B (Wash-Trading / Unique Signers 1x/mint: age 5-10m, Liq>=15k, tx_m5>=25)
            if (
                HELIUS_ENHANCED_TX_URL
                and tok_src not in GECKO_EXCLUDED_SOURCES
                and pair_addr
                and 300 <= age_sec <= 600
                and liq_f >= 15000.0
                and txns_m5_cur >= 25
                and _helius_budget.can_spend("B")
            ):
                should_qb = False
                with _inflight_lock:
                    if addr not in _gate_b_done and addr not in _inflight_gate_b:
                        _inflight_gate_b.add(addr)
                        should_qb = True
                if should_qb:
                    if _enqueue_async_task(("gate_b", addr, pair_addr, snap_utc, age_sec, liq_f, txns_m5_cur)):
                        helius_b_queued += 1
                    else:
                        with _inflight_lock:
                            _inflight_gate_b.discard(addr)

            snap_rows.append((
                snap_utc,
                addr,
                pair_addr or None,
                p.get("dexId"),
                float(p["priceUsd"]) if p.get("priceUsd") else None,
                float(p["priceNative"]) if p.get("priceNative") else None,
                liq,
                p.get("fdv"),
                p.get("marketCap"),
                vol.get("m5"),
                vol.get("h1"),
                vol.get("h24"),
                m5.get("buys"),
                m5.get("sells"),
                h1.get("buys"),
                h1.get("sells"),
                p.get("pairCreatedAt"),
                age_min,
                None,
                None,
                price_chg_m5,
                price_chg_h1,
                boosts_active,
            ))

            new_status = "active"
            next_ts = snap_ts + get_next_interval_sec(age_sec, liq=liq, txns_m5=txns_m5_cur)

            if age_sec >= MAX_HORIZON_SEC:
                new_status = "completed"
                closed_completed += 1
            elif age_sec >= 2 * 60 and (liq is None or liq < 500):
                new_status = "dead"
                closed_dead += 1
            elif age_sec >= 5 * 60 and (liq is None or liq < 2000) and vol_m5_cur < 20 and txns_m5_cur == 0:
                new_status = "dead"
                closed_dead += 1
            elif age_sec >= 10 * 60 and (liq is None or liq < 1000):
                new_status = "dead"
                closed_dead += 1
            elif age_sec >= 30 * 60 and (liq is None or liq < 5000) and vol_m5_cur < 50 and txns_m5_cur == 0:
                new_status = "dead"
                closed_dead += 1
            elif age_sec >= 2 * 3600 and (vol_h1 < 500 or buys_h1 == 0) and (liq is None or liq < 5000):
                new_status = "stagnant"
                closed_stagnant += 1

            if new_status != "active":
                _drop_gate_a_retries(addr)

            token_updates_basic.append((
                base.get("symbol"), base.get("name"), new_status, next_ts, new_cp_idx,
                has_x, has_tg, has_web, socials_cnt, addr,
            ))

        # Scrittura batch rapida su SQLite senza I/O di rete
        if missing_dead:
            for _, _, addr in missing_dead:
                if conn.execute(
                    "SELECT dex_miss_count + 1 >= ? FROM tokens WHERE token_address = ?", (DEX_MISS_DEAD, addr)
                ).fetchone()[0]:
                    closed_dead += 1
                    _drop_gate_a_retries(addr)
            conn.executemany(
                "UPDATE tokens SET dex_miss_count = dex_miss_count + 1, "
                "status = CASE WHEN dex_miss_count + 1 >= ? THEN 'dead' ELSE status END, "
                "next_snapshot_at = ? WHERE token_address = ?",
                missing_dead,
            )
        if missing_resched:
            conn.executemany("UPDATE tokens SET next_snapshot_at = ? WHERE token_address = ?", missing_resched)
        if snap_rows:
            conn.executemany(
                """
                INSERT INTO snapshots (
                    collected_at_utc, token_address, pair_address, dex_id,
                    price_usd, price_native, liquidity_usd, fdv, market_cap,
                    volume_m5, volume_h1, volume_h24,
                    buys_m5, sells_m5, buys_h1, sells_h1,
                    pair_created_at, age_minutes, holder_count, real_holder_count,
                    price_chg_m5, price_chg_h1, boosts_active
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                snap_rows,
            )
            inserted += len(snap_rows)
        if token_updates_basic:
            conn.executemany(
                """
                UPDATE tokens
                SET symbol = ?, name = ?, status = ?, next_snapshot_at = ?,
                    next_holder_cp_idx = MAX(COALESCE(next_holder_cp_idx, 0), ?),
                    has_x = MAX(COALESCE(has_x, 0), ?),
                    has_tg = MAX(COALESCE(has_tg, 0), ?),
                    has_web = MAX(COALESCE(has_web, 0), ?),
                    socials_count = MAX(COALESCE(socials_count, 0), ?),
                    dex_miss_count = 0
                WHERE token_address = ?
                """,
                token_updates_basic,
            )
        conn.commit()

    # Flush finale se il worker ha completato risultati durante il batch DexScreener
    flushed2 = flush_async_results(conn)
    rc_ok_tot = flushed["rc_ok"] + flushed2["rc_ok"]
    ha_ok_tot = flushed["ha_ok"] + flushed2["ha_ok"]
    hb_ok_tot = flushed["hb_ok"] + flushed2["hb_ok"]
    hb_snap = _helius_budget.snapshot()
    dur = time.monotonic() - t_cycle_start
    logging.info(
        "Ciclo OK | dur:%.2fs | snap:%d | grad_ws:%d | grad_fb:%d | boosts:%d | rc_q:%d rc_ok:%d | ha_q:%d ha_ok:%d | hb_q:%d hb_ok:%d | helius_cr:%d | chiusi d:%d s:%d c:%d",
        dur, inserted, grad_added, fb_queued, boost_hits,
        rc_queued, rc_ok_tot, helius_a_queued, ha_ok_tot, helius_b_queued, hb_ok_tot,
        hb_snap["credits_used"], closed_dead, closed_stagnant, closed_completed,
    )


def _handle_stop_signal(signum, _frame):
    logging.info("Segnale %s ricevuto: avvio arresto pulito collector...", signum)
    _stop_event.set()


def main():
    _stop_event.clear()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _handle_stop_signal)
        except Exception:
            pass
    conn = init_db()
    if not HELIUS_API_KEY:
        logging.warning("HELIUS_API_KEY non configurata: Gate A/B Helius disabilitati.")
    start_async_worker()
    start_pumpportal_listener()
    logging.info("Data Collector v3.2 avviato (168h + PumpPortal WS + Boosts + dex_paid + Async RugCheck/Helius Gate A/B).")
    try:
        while not _stop_event.is_set():
            start = time.time()
            try:
                collect_cycle(conn)
            except Exception as exc:
                logging.error("Errore durante il ciclo: %s", exc)
                import html
                from tg_alerts import send_alert
                send_alert("collector_loop_err", f"🚨 <b>ERRORE CICLO COLLECTOR</b>\n<code>{html.escape(str(exc)[:300])}</code>", cooldown_sec=900)
            elapsed = time.time() - start
            _stop_event.wait(max(1.0, LOOP_INTERVAL - elapsed))
    finally:
        _stop_event.set()
        app = _ws_state.get("app")
        if app is not None:
            try:
                app.close()
            except Exception:
                pass
        if _worker_thread is not None and _worker_thread.is_alive():
            _worker_thread.join(timeout=5.0)
        try:
            flushed_end = flush_async_results(conn)
            save_helius_budget_state(conn, force=True)
            logging.info(
                "Arresto pulito collector completato | drain rc_ok:%d ha_ok:%d hb_ok:%d",
                flushed_end["rc_ok"], flushed_end["ha_ok"], flushed_end["hb_ok"],
            )
        except Exception as exc:
            logging.warning("Errore drain finale shutdown collector: %s", exc)
        try:
            conn.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
