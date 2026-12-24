import os
import html
import json
import time
import queue
import sqlite3
import logging
import subprocess
import threading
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
HELIUS_MAX_PER_CYCLE = 1            # max 1 token ogni 20s (anti-429)
HELIUS_MAX_PAGES = 1                # max 1.000 holder per token (10 crediti/call)
HOLDER_CHECKPOINTS = [0, 180, 3600] # T0, +3m, +1h (filtrato su pool sane)

HELIUS_API_KEY = (os.environ.get("HELIUS_API_KEY_2") or os.environ.get("HELIUS_API_KEY") or "").strip()
HELIUS_RPC_URL = f"https://mainnet.helius-rpc.com/?api-key={HELIUS_API_KEY}" if HELIUS_API_KEY else ""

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


def _note_migration(mint: str) -> None:
    """A migration received from PumpPortal: queue it and close a stall episode."""
    migration_queue.put((mint, "pumpfun_grad"))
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


def _notify_tg(msg: str) -> None:
    try:
        env_map = _load_env_fallback()
        token = (os.environ.get("TG_BOT_TOKEN") or env_map.get("TG_BOT_TOKEN") or "").strip()
        chat_id = (os.environ.get("TG_CHAT_ID") or env_map.get("TG_CHAT_ID") or "").strip()
        if not token or not chat_id:
            logging.warning("Telegram alert saltato: TG_BOT_TOKEN o TG_CHAT_ID mancanti.")
            return
        for attempt in range(1, 4):
            try:
                resp = requests.post(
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
    ]:
        add_column_if_missing(conn, "snapshots", col_def)

    conn.execute("CREATE INDEX IF NOT EXISTS idx_snap_token_time ON snapshots(token_address, collected_at_utc);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_snap_collected_at ON snapshots(collected_at_utc);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tokens_first_seen ON tokens(first_seen_utc);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tokens_active_due ON tokens(status, next_snapshot_at);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tokens_last_seen ON tokens(last_seen_utc);")
    conn.commit()
    return conn


def start_pumpportal_listener():
    def _run():
        backoff_steps = [10, 30, 60, 120]
        retry_idx = [0]
        while True:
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
                    try:
                        data = json.loads(message)
                        if not isinstance(data, dict):
                            return
                        mint = data.get("mint") or data.get("tokenAddress")
                        if mint and isinstance(mint, str) and len(mint) >= 32:
                            _note_migration(mint)
                    except Exception:
                        pass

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
            wait_s = backoff_steps[min(retry_idx[0], len(backoff_steps) - 1)]
            retry_idx[0] += 1
            time.sleep(wait_s)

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
            mint, src = item[0], item[1]
        else:
            mint, src = item, "pumpfun_grad"
        if src == "pumpfun_grad":
            if mint in seen_ws:
                continue
            seen_ws.add(mint)
            conn.execute(
                """
                INSERT INTO tokens (token_address, first_seen_utc, last_seen_utc, source, status, next_snapshot_at, dex_paid)
                VALUES (?, ?, ?, 'pumpfun_grad', 'active', 0, 0)
                ON CONFLICT(token_address) DO UPDATE SET
                    last_seen_utc = excluded.last_seen_utc,
                    source = 'pumpfun_grad',
                    status = CASE WHEN tokens.status IN ('dead', 'stagnant') THEN 'active' ELSE tokens.status END,
                    next_snapshot_at = 0,
                    dex_miss_count = 0
                """,
                (mint, now_utc, now_utc),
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
    logging.warning("Helius holder_count errore: %s", reason)
    now_ts = time.time()
    if now_ts - _HELIUS_ALERT_LAST_TS >= _HELIUS_ALERT_COOLDOWN:
        _HELIUS_ALERT_LAST_TS = now_ts
        _notify_tg(f"⚠️ <b>COLLECTOR — ERRORE HELIUS</b>\n<code>{html.escape(reason[:250])}</code>\n(Prossimo alert tra max 6h)")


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


def fetch_helius_holder_count(mint_addr):
    if not HELIUS_RPC_URL:
        return None, None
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
        resp = session.post(HELIUS_RPC_URL, json=payload, timeout=15)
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


def run_rugcheck_t0(conn):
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
                # Rate limited: keep the remaining tokens (and their attempts) for the next cycle.
                logging.warning("RugCheck HTTP 429: stop per questo ciclo (%d token rinviati)", len(pending) - len(ok_updates) - len(fail_addrs))
                break
            if resp.status_code == 200:
                data = resp.json()
                if not isinstance(data, dict):
                    data = {}
                token_info = data.get("token") or {}
                if not isinstance(token_info, dict):
                    token_info = {}
                has_auth = all(k in token_info or k in data for k in ("mintAuthority", "freezeAuthority"))
                if not has_auth:
                    # Empty/partial report (token not indexed yet): retry instead of storing "revoked"
                    logging.warning("RugCheck %s: report senza mint/freeze authority, ritento", addr[:8])
                    fail_addrs.append((addr,))
                    time.sleep(0.4)
                    continue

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
                for m in (data.get("markets") or []):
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
                    if h.get("address") not in excluded_addrs
                    and h.get("owner") not in excluded_addrs
                    and (not h.get("owner") or _is_on_curve(h["owner"]))
                ]
                top10_clean_pct = (
                    round(sum((h.get("pct") or 0) for h in clean_holders[:10]), 2)
                    if top_holders else None
                )
                raw_ins = data.get("graphInsidersDetected")
                insiders_detected = int(raw_ins) if raw_ins is not None else None
                ins_pct_th = sum((h.get("pct") or 0) for h in clean_holders if h.get("insider")) if top_holders else 0.0
                ins_nets = data.get("insiderNetworks") or []
                supply_raw = float(token_info.get("supply") or 0)
                ins_pct_net = 0.0
                if ins_nets and supply_raw > 0:
                    net_amt = sum(float(n.get("tokenAmount") or 0) for n in ins_nets)
                    ins_pct_net = min(100.0, (net_amt / supply_raw) * 100.0)
                elif ins_nets and top_holders:
                    th0_amt = float(top_holders[0].get("amount") or 0)
                    th0_pct = float(top_holders[0].get("pct") or 0)
                    if th0_amt > 0 and th0_pct > 0:
                        est_supply = th0_amt / (th0_pct / 100.0)
                        net_amt = sum(float(n.get("tokenAmount") or 0) for n in ins_nets)
                        ins_pct_net = min(100.0, (net_amt / est_supply) * 100.0)
                insider_pct = round(max(ins_pct_th, ins_pct_net), 2) if (top_holders or ins_nets) else None

                lp_locked_vals = []
                for m in (data.get("markets") or []):
                    lp = m.get("lp") or {}
                    if lp.get("lpLockedPct") is not None:
                        lp_locked_vals.append(float(lp["lpLockedPct"]))
                lp_locked_pct = round(max(lp_locked_vals), 2) if lp_locked_vals else None

                risks = data.get("risks") or []
                risks_summary = "; ".join(r.get("name", "") for r in risks if r.get("name"))
                rc_now_dt = datetime.now(timezone.utc)
                rc_now_utc = rc_now_dt.isoformat()
                fs_ts = None
                try:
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
                ok_updates.append((
                    score, mint_revoked, freeze_revoked, top10_pct, top10_clean_pct,
                    insiders_detected, insider_pct, lp_locked_pct, risks_summary,
                    rc_now_utc, rc_delay,
                    score if is_t0 else None,
                    top10_clean_pct if is_t0 else None,
                    insider_pct if is_t0 else None,
                    risks_summary if is_t0 else None,
                    str(det_at) if det_at else None,
                    curve_dur,
                    addr,
                ))
            else:
                fail_addrs.append((addr,))
        except Exception as exc:
            logging.warning("RugCheck errore su %s: %s", addr[:8], exc)
            fail_addrs.append((addr,))
        time.sleep(0.4)

    if ok_updates:
        conn.executemany(
            """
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
                curve_duration_sec = COALESCE(curve_duration_sec, ?)
            WHERE token_address = ?
            """,
            ok_updates,
        )
    if fail_addrs:
        conn.executemany(
            "UPDATE tokens SET rugcheck_attempts = rugcheck_attempts + 1 WHERE token_address = ?",
            fail_addrs,
        )
    conn.commit()
    return len(ok_updates)


def collect_cycle(conn):
    now_dt = datetime.now(timezone.utc)
    now_utc = now_dt.isoformat()
    now_ts = int(now_dt.timestamp())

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

    # 4. Controllo sicurezza on-chain RugCheck a T0
    rc_count = run_rugcheck_t0(conn)

    # 5. Token attivi con snapshot in scadenza
    due_rows = conn.execute(
        """
        SELECT token_address, first_seen_utc, next_holder_cp_idx
        FROM tokens
        WHERE status = 'active' AND next_snapshot_at <= ?
        ORDER BY next_snapshot_at ASC
        """,
        (now_ts,),
    ).fetchall()

    if not due_rows:
        logging.info("Nessuno snapshot in scadenza | Graduated:%d | Boosts:%d | RugCheck:%d", grad_added, boost_hits, rc_count)
        return

    meta_map = {
        addr: {"first_seen_ts": parse_utc_ts(fs), "cp_idx": cp_idx}
        for addr, fs, cp_idx in due_rows
    }
    due_addrs = [addr for addr, _, _ in due_rows]

    inserted = 0
    helius_calls = 0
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

        # Raccolta dati (incluse chiamate Helius) in memoria senza aprire lock di scrittura DB
        missing_dead = []
        missing_resched = []
        snap_rows = []
        token_updates_holders = []
        token_updates_basic = []

        for addr in batch:
            age_sec = max(0, snap_ts - meta_map[addr]["first_seen_ts"])
            age_min = round(age_sec / 60.0, 2)
            cp_idx = meta_map[addr]["cp_idx"]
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
            liq = (p.get("liquidity") or {}).get("usd")
            vol_h1 = vol.get("h1") or 0
            buys_h1 = h1.get("buys") or 0
            liq_f = float(liq or 0.0)
            vol_m5_cur = float(vol.get("m5") or 0.0)
            buys_m5_i = int(m5.get("buys") or 0)
            sells_m5_i = int(m5.get("sells") or 0)
            txns_m5_cur = buys_m5_i + sells_m5_i
            avg_tx_cur = (vol_m5_cur / txns_m5_cur) if txns_m5_cur > 0 else 0.0
            br_cur = (100.0 * buys_m5_i / txns_m5_cur) if txns_m5_cur > 0 else 0.0

            # Controllo Helius holder_count mirato (T0, +3m, +1h) solo su pool sane
            holder_count = None
            real_holder_count = None
            new_cp_idx = cp_idx
            if new_cp_idx == 0 and age_sec > 300:
                new_cp_idx = 1
            if new_cp_idx == 1 and age_sec > 600:
                new_cp_idx = 2
            helius_sane = (liq_f >= 15000.0 and 35.0 <= avg_tx_cur <= 250.0 and 45.0 <= br_cur <= 80.0)
            helius_elig = (helius_sane if new_cp_idx < 2 else (liq_f >= 15000.0))
            if (
                HELIUS_RPC_URL
                and helius_calls < HELIUS_MAX_PER_CYCLE
                and new_cp_idx < len(HOLDER_CHECKPOINTS)
                and age_sec >= HOLDER_CHECKPOINTS[new_cp_idx]
                and helius_elig
            ):
                helius_calls += 1  # counts attempts: a timeout must not let the next token retry in this cycle
                try:
                    holder_count, real_holder_count = fetch_helius_holder_count(addr)
                    if holder_count is not None:
                        while new_cp_idx < len(HOLDER_CHECKPOINTS) and age_sec >= HOLDER_CHECKPOINTS[new_cp_idx]:
                            new_cp_idx += 1
                except Exception as exc:
                    logging.warning("Helius errore su %s: %s", addr[:8], exc)

            snap_rows.append((
                snap_utc,
                addr,
                p.get("pairAddress"),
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
                holder_count,
                real_holder_count,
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

            if holder_count is not None:
                token_updates_holders.append(
                    (base.get("symbol"), base.get("name"), new_status, next_ts, new_cp_idx, holder_count, addr)
                )
            else:
                token_updates_basic.append(
                    (base.get("symbol"), base.get("name"), new_status, next_ts, new_cp_idx, addr)
                )

        # Scrittura batch rapida su SQLite senza I/O di rete
        if missing_dead:
            for _, _, addr in missing_dead:
                closed_dead += 1 if conn.execute(
                    "SELECT dex_miss_count + 1 >= ? FROM tokens WHERE token_address = ?", (DEX_MISS_DEAD, addr)
                ).fetchone()[0] else 0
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
                    pair_created_at, age_minutes, holder_count, real_holder_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                snap_rows,
            )
            inserted += len(snap_rows)
        if token_updates_holders:
            conn.executemany(
                """
                UPDATE tokens
                SET symbol = ?, name = ?, status = ?, next_snapshot_at = ?,
                    next_holder_cp_idx = ?, latest_holder_count = ?, dex_miss_count = 0
                WHERE token_address = ?
                """,
                token_updates_holders,
            )
        if token_updates_basic:
            conn.executemany(
                """
                UPDATE tokens
                SET symbol = ?, name = ?, status = ?, next_snapshot_at = ?, next_holder_cp_idx = ?,
                    dex_miss_count = 0
                WHERE token_address = ?
                """,
                token_updates_basic,
            )
        conn.commit()
    logging.info(
        "Ciclo OK | snap:%d | grad_ws:%d | grad_fb:%d | boosts:%d | rc:%d | helius:%d | chiusi d:%d s:%d c:%d",
        inserted, grad_added, fb_queued, boost_hits, rc_count, helius_calls,
        closed_dead, closed_stagnant, closed_completed,
    )


def main():
    conn = init_db()
    if not HELIUS_API_KEY:
        logging.warning("HELIUS_API_KEY non configurata: holder_count disabilitato.")
    start_pumpportal_listener()
    logging.info("Data Collector v3.1 avviato (168h + PumpPortal WS + Boosts + dex_paid + price_native + Helius + RugCheck).")
    while True:
        start = time.time()
        try:
            collect_cycle(conn)
        except Exception as exc:
            logging.error("Errore durante il ciclo: %s", exc)
            import html
            from tg_alerts import send_alert
            send_alert("collector_loop_err", f"🚨 <b>ERRORE CICLO COLLECTOR</b>\n<code>{html.escape(str(exc)[:300])}</code>", cooldown_sec=900)
        elapsed = time.time() - start
        time.sleep(max(1, LOOP_INTERVAL - elapsed))


if __name__ == "__main__":
    main()
