from __future__ import annotations
import html
import json
import os
import re
import sqlite3
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from read_smart_dev_info import format_smart_dev_line
from wallets_config import WALLETS
from read_smart_dev_info import build_smart_status_message
import http_client

LOCAL_TZ = ZoneInfo('Europe/Rome')

# === CONFIGURAZIONE STRATEGIA N1T ===
SOURCE_DB = os.environ.get("SOURCE_DB", "/home/azureuser/memecoin_bot/memecoins.db")
PAPER_DB = os.environ.get("PAPER_DB", "/home/azureuser/memecoin_bot/paper_trades.db")

INITIAL_BUDGET_EUR = float(os.environ.get("INITIAL_BUDGET_EUR", "150.0"))
TRADE_SIZE_EUR = float(os.environ.get("TRADE_SIZE_EUR", "20.0"))
FIXED_FEE_EUR = float(os.environ.get("FIXED_FEE_EUR", "0.30"))
FALLBACK_FRICTION = float(os.environ.get("FALLBACK_FRICTION", "0.06"))
HOLD_SECONDS = int(os.environ.get("HOLD_SECONDS", "1800"))  # 30 minuti
EUR_USD = float(os.environ.get("EUR_USD", "1.08"))
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "15"))
COLLECTOR_STALE_SECONDS = int(os.environ.get("COLLECTOR_STALE_SECONDS", "600"))

TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "").strip()

USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
def _load_jup_api_key() -> str:
    k = os.environ.get("JUP_API_KEY", "").strip()
    if k:
        return k
    p = "/home/azureuser/memecoin_bot/jup.env"
    if os.path.exists(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("JUP_API_KEY="):
                        return line.split("=", 1)[1].strip()
        except Exception:
            pass
    return ""

JUP_API_KEY = _load_jup_api_key()
JUP_ENDPOINTS = (
    ["https://api.jup.ag/swap/v1/quote", "https://lite-api.jup.ag/swap/v1/quote"]
    if JUP_API_KEY
    else ["https://lite-api.jup.ag/swap/v1/quote", "https://quote-api.jup.ag/v6/quote"]
)


def log(msg: str) -> None:
    now = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S IT")
    print(f"[{now}] {msg}", flush=True)


OPEN_REFRESH_MARKUP = {
    "inline_keyboard": [[{"text": "🔄 Aggiorna", "callback_data": "refresh_open"}]]
}
OPEN_ALL_REFRESH_MARKUP = {
    "inline_keyboard": [[{"text": "🔄 Aggiorna", "callback_data": "refresh_open_all"}]]
}
RESTART_CONFIRM_MARKUP = {
    "inline_keyboard": [
        [
            {"text": "✅ Conferma riavvio", "callback_data": "restart:confirm"},
            {"text": "❌ Annulla", "callback_data": "restart:cancel"},
        ]
    ]
}


TG_MAX_LEN = 4000


def _split_tg_chunks(text: str, max_len: int = TG_MAX_LEN) -> list[str]:
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for line in text.splitlines(keepends=True):
        if len(line) > max_len:
            if cur:
                chunks.append("".join(cur).rstrip())
                cur, cur_len = [], 0
            for i in range(0, len(line), max_len):
                chunks.append(line[i : i + max_len])
            continue
        if cur_len + len(line) > max_len and cur:
            chunks.append("".join(cur).rstrip())
            cur, cur_len = [line], len(line)
        else:
            cur.append(line)
            cur_len += len(line)
    if cur:
        chunks.append("".join(cur).rstrip())
    return [c for c in chunks if c]


def _truncate_tg_text(text: str, max_len: int = 3950) -> str:
    if len(text) <= max_len:
        return text
    cut = text.rfind("\n", 0, max_len)
    if cut <= 0:
        cut = max_len
    return text[:cut].rstrip() + "\n… <i>(messaggio troncato)</i>"


_TG_TAG_RE = re.compile(r"<[^>]+>")


def _tg_plain_text(text: str) -> str:
    """Message without HTML markup, for resending when Telegram rejects the entities."""
    return html.unescape(_TG_TAG_RE.sub("", text))


def _tg_error_body(exc: Exception) -> str:
    try:
        return exc.read().decode("utf-8", errors="ignore")[:300]
    except Exception:
        return ""


def _tg_post_with_html_fallback(url: str, data: dict, tag: str) -> None:
    """POST to the Bot API; if Telegram cannot parse the HTML, resend once as plain text."""
    for attempt in range(3):
        req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode("utf-8"), method="POST")
        try:
            with http_client.open_url(req, timeout=8) as resp:
                resp.read()
            return
        except Exception as exc:
            if isinstance(exc, urllib.error.HTTPError) and exc.code == 400:
                body = _tg_error_body(exc)
                low = body.lower()
                if "message is not modified" in low:
                    return
                if "can't parse entities" in low and "parse_mode" in data:
                    log(f"[{tag} WARN] HTML rifiutato, reinvio come testo: {body[:160]}")
                    data = {k: v for k, v in data.items() if k != "parse_mode"}
                    data["text"] = _tg_plain_text(data["text"])
                    continue
                log(f"[{tag} ERROR] {exc} {body[:200]}")
                return
            if attempt == 2:
                log(f"[{tag} ERROR] {exc}")
            else:
                time.sleep(0.6 * (attempt + 1))


def send_telegram(text: str, reply_markup: dict | None = None) -> None:
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    chunks = _split_tg_chunks(text)
    for idx, chunk in enumerate(chunks):
        data = {
            "chat_id": TG_CHAT_ID,
            "text": chunk,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        }
        if reply_markup and idx == len(chunks) - 1:
            data["reply_markup"] = json.dumps(reply_markup)
        _tg_post_with_html_fallback(url, data, "TG")


def edit_telegram_message(
    chat_id: str, message_id: int, text: str, reply_markup: dict | None = None
) -> None:
    if not TG_BOT_TOKEN:
        return
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/editMessageText"
    data = {
        "chat_id": chat_id,
        "message_id": str(message_id),
        "text": _truncate_tg_text(text),
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }
    if reply_markup:
        data["reply_markup"] = json.dumps(reply_markup)
    _tg_post_with_html_fallback(url, data, "TG EDIT")


def answer_callback_query(callback_id: str, text: str = "") -> None:
    if not TG_BOT_TOKEN or not callback_id:
        return
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/answerCallbackQuery"
    data = {"callback_query_id": callback_id}
    if text:
        data["text"] = text
    payload = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST")
    try:
        with http_client.open_url(req, timeout=5) as resp:
            resp.read()
    except Exception as exc:
        log(f"[TG CB ERROR] {exc}")


def send_chat_action(action: str = "typing", chat_id: str | None = None) -> None:
    """Best-effort Telegram sendChatAction with short timeout (never raises or blocks)."""
    cid = str(chat_id or TG_CHAT_ID or "").strip()
    if not TG_BOT_TOKEN or not cid:
        return
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendChatAction"
    payload = urllib.parse.urlencode({"chat_id": cid, "action": action}).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST")
    req_timeout = 1.5 if (http_client._urlopen_is_patched() or http_client.requests is None) else (1.0, 1.5)
    try:
        with http_client.open_url(req, timeout=req_timeout) as resp:
            resp.read()
    except Exception:
        pass

JUP_CACHE_DB = "/dev/shm/jup_cache.db"
JUP_CACHE_TTL_DEFAULT = 6.0
JUP_METRICS_FLUSH_SEC = 15.0
JUP_METRICS_FLUSH_BATCH = 20
JUP_CLEANUP_INTERVAL_SEC = 60.0
_JUP_LOCK = threading.RLock()
_JUP_CONN: sqlite3.Connection | None = None
_JUP_PATH: str | None = None
_JUP_INODE: int | None = None
_JUP_METRICS_BUF: list[tuple[float, str]] = []
_JUP_LAST_FLUSH_TS: float = 0.0
_JUP_LAST_CLEANUP_TS: float = 0.0


def _chmod_jup_cache_files(db_path: str) -> None:
    for p in (db_path, db_path + "-wal", db_path + "-shm"):
        try:
            os.chmod(p, 0o600)
        except (FileNotFoundError, OSError):
            pass


def _close_jup_cache_conn() -> None:
    global _JUP_CONN, _JUP_PATH, _JUP_INODE, _JUP_LAST_FLUSH_TS, _JUP_LAST_CLEANUP_TS
    with _JUP_LOCK:
        conn = _JUP_CONN
        if conn is not None:
            try:
                _flush_jup_metrics(conn)
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass
        _JUP_CONN = None
        _JUP_PATH = None
        _JUP_INODE = None
        _JUP_METRICS_BUF.clear()
        _JUP_LAST_FLUSH_TS = 0.0
        _JUP_LAST_CLEANUP_TS = 0.0


def _is_persistent_jup_conn(conn: sqlite3.Connection | None) -> bool:
    with _JUP_LOCK:
        return conn is not None and conn is _JUP_CONN


def _jup_cache_conn() -> sqlite3.Connection | None:
    global _JUP_CONN, _JUP_PATH, _JUP_INODE, _JUP_LAST_FLUSH_TS, _JUP_LAST_CLEANUP_TS
    with _JUP_LOCK:
        try:
            existing = _JUP_CONN
            if existing is not None and _JUP_PATH == JUP_CACHE_DB:
                cur_inode = os.stat(JUP_CACHE_DB).st_ino if os.path.exists(JUP_CACHE_DB) else None
                if cur_inode is not None and cur_inode == _JUP_INODE:
                    try:
                        existing.execute("SELECT 1")
                        return existing
                    except sqlite3.Error:
                        _close_jup_cache_conn()
                else:
                    _close_jup_cache_conn()
            elif existing is not None:
                _close_jup_cache_conn()

            conn = sqlite3.connect(JUP_CACHE_DB, timeout=2.0, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=OFF;")
            conn.execute("PRAGMA busy_timeout=2000;")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS quote_cache ("
                "k TEXT PRIMARY KEY, input_mint TEXT, output_mint TEXT, "
                "amount_raw INTEGER, payload TEXT, ts REAL)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_qc_pair_ts ON quote_cache(input_mint, output_mint, ts)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS quote_metrics (ts REAL, event TEXT)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_qm_ts ON quote_metrics(ts)"
            )
            conn.commit()
            _chmod_jup_cache_files(JUP_CACHE_DB)
            _JUP_CONN = conn
            _JUP_PATH = JUP_CACHE_DB
            _JUP_INODE = os.stat(JUP_CACHE_DB).st_ino if os.path.exists(JUP_CACHE_DB) else None
            if _JUP_LAST_FLUSH_TS <= 0.0:
                _JUP_LAST_FLUSH_TS = time.time()
            return conn
        except Exception:
            return None


def _flush_jup_metrics(conn: sqlite3.Connection | None = None, now_ts: float | None = None) -> None:
    global _JUP_CONN, _JUP_PATH, _JUP_INODE, _JUP_LAST_FLUSH_TS, _JUP_LAST_CLEANUP_TS
    with _JUP_LOCK:
        target = conn if conn is not None else _JUP_CONN
        if target is None:
            return
        ts_v = now_ts if now_ts is not None else time.time()
        wrote = False
        try:
            if _JUP_METRICS_BUF:
                target.executemany("INSERT INTO quote_metrics(ts, event) VALUES(?, ?)", _JUP_METRICS_BUF)
                _JUP_METRICS_BUF.clear()
                wrote = True
            if (ts_v - _JUP_LAST_CLEANUP_TS) >= JUP_CLEANUP_INTERVAL_SEC:
                target.execute("DELETE FROM quote_cache WHERE ts < ?", (ts_v - 60.0,))
                target.execute("DELETE FROM quote_metrics WHERE ts < ?", (ts_v - 86400.0,))
                _JUP_LAST_CLEANUP_TS = ts_v
                wrote = True
            if wrote:
                target.commit()
                _JUP_LAST_FLUSH_TS = ts_v
        except Exception:
            if target is _JUP_CONN:
                _JUP_CONN = None
                _JUP_PATH = None
                _JUP_INODE = None


JUP_429_LOG_INTERVAL_SEC = 60.0
_JUP_429_LAST_LOG_TS = 0.0
_JUP_429_SUPPRESSED = 0


def _log_jup_429(endpoint: str, detail: str, now_ts: float | None = None) -> None:
    """Emit at most one [JUP 429] log line every JUP_429_LOG_INTERVAL_SEC seconds."""
    global _JUP_429_LAST_LOG_TS, _JUP_429_SUPPRESSED
    ts_v = now_ts if now_ts is not None else time.time()
    with _JUP_LOCK:
        if _JUP_429_LAST_LOG_TS > 0.0 and (ts_v - _JUP_429_LAST_LOG_TS) < JUP_429_LOG_INTERVAL_SEC:
            _JUP_429_SUPPRESSED += 1
            return
        sup = _JUP_429_SUPPRESSED
        _JUP_429_SUPPRESSED = 0
        _JUP_429_LAST_LOG_TS = ts_v
    ep_host = urllib.parse.urlparse(endpoint).netloc or endpoint
    extra = f" (+{sup} nella finestra)" if sup > 0 else ""
    log(f"[JUP 429] endpoint={ep_host} detail={detail[:120]}{extra}")


def _jup_log_metric(conn: sqlite3.Connection | None, event: str, now_ts: float) -> None:
    if conn is None:
        return
    with _JUP_LOCK:
        if not _is_persistent_jup_conn(conn):
            try:
                conn.execute("INSERT INTO quote_metrics(ts, event) VALUES(?, ?)", (now_ts, event))
                conn.commit()
            except Exception:
                pass
            return
        _JUP_METRICS_BUF.append((now_ts, event))
        if len(_JUP_METRICS_BUF) >= JUP_METRICS_FLUSH_BATCH or (now_ts - _JUP_LAST_FLUSH_TS) >= JUP_METRICS_FLUSH_SEC:
            _flush_jup_metrics(conn, now_ts)


def jupiter_quote_ex(
    input_mint: str,
    output_mint: str,
    amount_raw: int,
    use_cache: bool = True,
    ttl: float = JUP_CACHE_TTL_DEFAULT,
    timeout: float = 5.0,
    attempts: int = 2,
) -> tuple[dict | None, str, str]:
    """Jupiter quote with error kind: ("", "transient", "no_route"). timeout/attempts are per endpoint."""
    import random
    import urllib.error

    if amount_raw <= 0:
        return None, "no_route", "amount_raw<=0"

    now_ts = time.time()
    cache_key = f"{input_mint}:{output_mint}:{amount_raw}"
    cconn = _jup_cache_conn()
    last_kind = "transient"
    last_detail = "unknown"
    saw_no_route = False
    no_route_detail = ""

    try:
        if use_cache and cconn is not None:
            with _JUP_LOCK:
                try:
                    row = cconn.execute(
                        "SELECT payload, ts FROM quote_cache WHERE k = ?", (cache_key,)
                    ).fetchone()
                    if row and (now_ts - float(row[1])) <= ttl:
                        _jup_log_metric(cconn, "hit", now_ts)
                        return json.loads(row[0]), "", ""

                    if output_mint == USDC_MINT:
                        srow = cconn.execute(
                            "SELECT amount_raw, payload, ts FROM quote_cache "
                            "WHERE input_mint = ? AND output_mint = ? AND ts >= ? "
                            "ORDER BY ts DESC LIMIT 1",
                            (input_mint, output_mint, now_ts - ttl),
                        ).fetchone()
                        if srow and srow[0] and srow[0] > 0:
                            ratio = amount_raw / float(srow[0])
                            if 0.5 <= ratio <= 2.0:
                                data = json.loads(srow[1])
                                orig_out = int(data.get("outAmount", 0))
                                if orig_out > 0:
                                    data["outAmount"] = str(max(1, int(round(orig_out * ratio))))
                                    data["_cached_scaled"] = True
                                    _jup_log_metric(cconn, "hit_scaled", now_ts)
                                    return data, "", ""
                except Exception:
                    if _is_persistent_jup_conn(cconn):
                        _close_jup_cache_conn()
                        cconn = _jup_cache_conn()

        _jup_log_metric(cconn, "miss" if use_cache else "bypass", now_ts)

        params = urllib.parse.urlencode({
            "inputMint": input_mint,
            "outputMint": output_mint,
            "amount": str(amount_raw),
            "slippageBps": "300",
        })
        ep_kinds: list[str] = []
        for ep_idx, base in enumerate(JUP_ENDPOINTS):
            ep_kind = "transient"
            max_429_retries = 1 if ep_idx == 0 else 0
            url = f"{base}?{params}"
            hdrs = {"User-Agent": "n1t-paper-trader/1.0"}
            if JUP_API_KEY and "api.jup.ag" in base and "lite-api" not in base:
                hdrs["x-api-key"] = JUP_API_KEY
            req = urllib.request.Request(url, headers=hdrs)
            for attempt in range(attempts):
                try:
                    with http_client.open_url(req, timeout=timeout) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                        if data.get("outAmount") and int(data["outAmount"]) > 0:
                            if cconn is not None:
                                with _JUP_LOCK:
                                    try:
                                        cconn.execute(
                                            "INSERT OR REPLACE INTO quote_cache(k, input_mint, output_mint, amount_raw, payload, ts) "
                                            "VALUES(?, ?, ?, ?, ?, ?)",
                                            (cache_key, input_mint, output_mint, int(amount_raw), json.dumps(data), time.time()),
                                        )
                                        cconn.commit()
                                    except Exception:
                                        if _is_persistent_jup_conn(cconn):
                                            _close_jup_cache_conn()
                            return data, "", ""
                        if "outAmount" in data:
                            saw_no_route = True
                            ep_kind = "no_route"
                            no_route_detail = "outAmount=0"
                            last_kind = "no_route"
                            last_detail = "outAmount=0"
                        else:
                            last_kind = "transient"
                            last_detail = f"HTTP 200 senza outAmount {json.dumps(data)[:160]}"
                    break
                except urllib.error.HTTPError as e:
                    body = ""
                    try:
                        body = e.read().decode("utf-8", errors="ignore")[:200]
                    except Exception:
                        pass
                    if e.code == 429:
                        now_429 = time.time()
                        _jup_log_metric(cconn, "err_429", now_429)
                        _log_jup_429(base, body or "HTTP 429", now_ts=now_429)
                        last_kind = "transient"
                        last_detail = f"HTTP 429 {body}"
                        if attempt < max_429_retries and (attempt + 1) < attempts:
                            time.sleep(random.uniform(1.5, 2.5))
                            continue
                        break
                    elif e.code == 400:
                        _jup_log_metric(cconn, "err_other", time.time())
                        low = body.lower()
                        if any(k in low for k in ("route", "liquidity", "tradable", "could not find", "no_routes")):
                            saw_no_route = True
                            ep_kind = "no_route"
                            no_route_detail = f"HTTP 400 {body}"
                            last_kind = "no_route"
                        else:
                            last_kind = "transient"
                        last_detail = f"HTTP 400 {body}"
                        break
                    elif e.code in (408, 425, 500, 502, 503, 504):
                        _jup_log_metric(cconn, "err_other", time.time())
                        last_kind = "transient"
                        last_detail = f"HTTP {e.code} {body}"
                        if attempt + 1 < attempts:
                            time.sleep(0.5 + random.uniform(0.05, 0.35))
                            continue
                        break
                    else:
                        _jup_log_metric(cconn, "err_other", time.time())
                        last_kind = "transient"
                        last_detail = f"HTTP {e.code} {body}"
                        break
                except Exception as exc:
                    _jup_log_metric(cconn, "err_other", time.time())
                    last_kind = "transient"
                    last_detail = str(exc)[:200]
                    if attempt + 1 < attempts:
                        time.sleep(0.5 + random.uniform(0.05, 0.35))
                        continue
                    break

            ep_kinds.append(ep_kind)

        # "no_route" (which can end in a *_RUG close at 0) only when every endpoint agrees:
        # a 429/5xx on one endpoint and a 400 on the other is a transient failure.
        if saw_no_route and ep_kinds and all(k == "no_route" for k in ep_kinds):
            return None, "no_route", no_route_detail
        if last_kind == "no_route":
            last_kind = "transient"
        return None, last_kind, last_detail
    finally:
        if cconn is not None and not _is_persistent_jup_conn(cconn):
            try:
                cconn.close()
            except Exception:
                pass


def jupiter_quote(
    input_mint: str,
    output_mint: str,
    amount_raw: int,
    use_cache: bool = True,
    ttl: float = JUP_CACHE_TTL_DEFAULT,
) -> dict | None:
    data, _, _ = jupiter_quote_ex(
        input_mint, output_mint, amount_raw, use_cache=use_cache, ttl=ttl
    )
    return data



def parse_ts(val) -> float:
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def init_paper_db(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS state (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            token TEXT NOT NULL,
            status TEXT NOT NULL,
            exec_mode TEXT NOT NULL,
            entry_ts REAL NOT NULL,
            exit_due_ts REAL NOT NULL,
            exit_ts REAL,
            size_eur REAL NOT NULL,
            entry_px REAL NOT NULL,
            exit_px REAL,
            token_amount_raw INTEGER DEFAULT 0,
            out_eur REAL,
            pnl_eur REAL,
            pnl_pct REAL,
            liq_usd REAL,
            avg_trade REAL,
            buy_ratio REAL
        )
    """)
    cur = conn.execute("SELECT value FROM state WHERE key = 'cash_eur'").fetchone()
    if cur is None:
        conn.execute("INSERT INTO state(key, value) VALUES ('cash_eur', ?)", (str(INITIAL_BUDGET_EUR),))
    conn.commit()
    return conn


def get_cash(pconn: sqlite3.Connection) -> float:
    row = pconn.execute("SELECT value FROM state WHERE key = 'cash_eur'").fetchone()
    return float(row[0]) if row else INITIAL_BUDGET_EUR


def get_total_refills(conn) -> float:
    try:
        row = conn.execute("SELECT COALESCE(SUM(amount_eur), 0.0) FROM refills").fetchone()
        return float(row[0]) if row else 0.0
    except Exception:
        return 0.0


def set_cash(pconn: sqlite3.Connection, value: float) -> None:
    pconn.execute(
        "INSERT INTO state(key, value) VALUES ('cash_eur', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (f"{value:.6f}",),
    )
    pconn.commit()


def format_stats_footer(pconn: sqlite3.Connection) -> str:
    day_start = datetime.now(LOCAL_TZ).replace(
        hour=0, minute=0, second=0, microsecond=0
    ).timestamp()

    today_opened = pconn.execute(
        "SELECT COUNT(*) FROM positions WHERE status IN ('OPEN', 'CLOSED') AND entry_ts >= ?",
        (day_start,),
    ).fetchone()[0]

    closed_rows = pconn.execute(
        "SELECT pnl_eur FROM positions WHERE status = 'CLOSED' AND exit_ts >= ?",
        (day_start,),
    ).fetchall()
    today_closed = len(closed_rows)
    today_pnl = sum(float(r[0]) for r in closed_rows) if today_closed else 0.0
    today_wr = (
        sum(1 for r in closed_rows if float(r[0]) > 0) / today_closed * 100.0
        if today_closed else 0.0
    )

    open_count, locked = pconn.execute(
        "SELECT COUNT(*), COALESCE(SUM(size_eur), 0) FROM positions WHERE status = 'OPEN'"
    ).fetchone()
    cash = get_cash(pconn)
    eq = cash + float(locked)
    tot_pnl = eq - (INITIAL_BUDGET_EUR + get_total_refills(pconn))

    return (
        f"\n──────────\n"
        f"📈 <b>Oggi:</b> {today_opened} aperti | {today_closed} chiusi ({today_wr:.0f}% WR) | PnL: <b>{today_pnl:+.2f}€</b>\n"
        f"💰 <b>Liquidità:</b> {cash:.2f}€ liberi | {open_count} open ({float(locked):.0f}€)\n"
        f"🏦 <b>Equity:</b> <b>{eq:.2f}€</b> ({tot_pnl:+.2f}€ tot)"
    )


def detect_schema(src_path: str) -> dict:
    conn = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
    snap_cols = [r[1] for r in conn.execute("PRAGMA table_info(snapshots)").fetchall()]
    tok_cols = [r[1] for r in conn.execute("PRAGMA table_info(tokens)").fetchall()]
    conn.close()

    def pick(cols, candidates, required=True):
        for c in candidates:
            if c in cols:
                return c
        if required:
            raise RuntimeError(f"Colonna non trovata tra {candidates}. Disponibili: {cols}")
        return None

    snap_tok_col = pick(snap_cols, ["token_address", "address", "mint", "token", "token_id"])
    join_tokens = (snap_tok_col == "token_id") and ("id" in tok_cols)
    tok_addr_col = pick(tok_cols, ["token_address", "address", "mint", "token"], required=join_tokens)

    schema = {
        "join_tokens": join_tokens,
        "snap_tok_col": snap_tok_col,
        "tok_addr_col": tok_addr_col,
        "ts_col": pick(snap_cols, ["collected_at_utc", "timestamp", "ts", "created_at"]),
        "px_col": pick(snap_cols, ["price_usd", "price"]),
        "liq_col": pick(snap_cols, ["liq_usd", "liquidity_usd", "liquidity"]),
        "vol5_col": pick(snap_cols, ["volume_m5", "vol5", "vol_m5", "volume_5m", "vol_5m"]),
        "buys5_col": pick(snap_cols, ["buys_m5", "buys5", "txns_m5_buys", "buys_5m"]),
        "sells5_col": pick(snap_cols, ["sells_m5", "sells5", "txns_m5_sells", "sells_5m"], required=False),
        "txns5_col": pick(snap_cols, ["txns_m5", "txns5", "txns_5m"], required=False),
    }
    return schema


def fetch_recent_snapshots(src_path: str, schema: dict) -> dict[str, list[dict]]:
    conn = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True, timeout=5)
    addr_expr = f"t.{schema['tok_addr_col']}" if schema["join_tokens"] else f"s.{schema['snap_tok_col']}"
    tx_expr = f"s.{schema['txns5_col']}" if schema["txns5_col"] else "NULL"
    sells_expr = f"s.{schema['sells5_col']}" if schema["sells5_col"] else "0"
    join_sql = "JOIN tokens t ON s.token_id = t.id" if schema["join_tokens"] else ""

    # Prende gli snapshot delle ultime 4 ore (sufficienti per calcolare prev_max sui token attivi)
    cutoff_iso = datetime.fromtimestamp(time.time() - 4 * 3600, tz=timezone.utc).isoformat()
    sql = f"""
        SELECT {addr_expr}, s.{schema['ts_col']}, s.{schema['px_col']},
               s.{schema['liq_col']}, s.{schema['vol5_col']},
               s.{schema['buys5_col']}, {sells_expr}, {tx_expr}
        FROM snapshots s
        {join_sql}
        WHERE s.{schema['ts_col']} >= ?
        ORDER BY s.{schema['ts_col']} ASC
    """
    rows = conn.execute(sql, (cutoff_iso,)).fetchall()
    conn.close()

    by_token: dict[str, list[dict]] = {}
    for addr, ts_raw, px, liq, vol5, buys5, sells5, txns5 in rows:
        if not addr or px is None or px <= 0:
            continue
        b5 = float(buys5 or 0.0)
        s5 = float(sells5 or 0.0)
        t5 = float(txns5) if txns5 is not None else (b5 + s5)
        by_token.setdefault(str(addr), []).append({
            "ts": parse_ts(ts_raw),
            "px": float(px),
            "liq": float(liq or 0.0),
            "vol5": float(vol5 or 0.0),
            "buys5": b5,
            "txns5": t5,
        })
    return by_token


def check_n1_signal(series: list[dict], start_ts: float, now_ts: float) -> tuple[bool, dict]:
    if len(series) < 4:
        return False, {}
    last = series[-1]
    if last["ts"] < start_ts or (now_ts - last["ts"]) > 180:
        return False, {}
    if last["liq"] < 3000.0 or last["vol5"] < 500.0 or last["txns5"] < 5:
        return False, {}

    avg_trade = last["vol5"] / last["txns5"]
    buy_ratio = last["buys5"] / last["txns5"]
    prev_max = max(x["px"] for x in series[:-1])
    ok = (avg_trade >= 40.0) and (buy_ratio >= 0.65) and (last["px"] > prev_max * 1.01)
    return ok, {"avg_trade": avg_trade, "buy_ratio": buy_ratio, "liq": last["liq"], "px": last["px"]}


def close_due_positions(pconn: sqlite3.Connection, by_token: dict[str, list[dict]], now_ts: float) -> None:
    open_rows = pconn.execute(
        "SELECT id, token, exec_mode, size_eur, entry_px, token_amount_raw, exit_due_ts "
        "FROM positions WHERE status = 'OPEN' AND exit_due_ts <= ?",
        (now_ts,),
    ).fetchall()

    for pos_id, token, exec_mode, size_eur, entry_px, tok_raw, _ in open_rows:
        series = by_token.get(token, [])
        last_snap = series[-1] if series else None
        exit_px = last_snap["px"] if last_snap else 0.0
        exit_mode = exec_mode

        out_eur = None
        if exec_mode == "JUPITER" and tok_raw > 0:
            q = jupiter_quote(token, USDC_MINT, int(tok_raw))
            if q:
                usdc_out = int(q["outAmount"]) / 1_000_000.0
                out_eur = max(0.0, usdc_out / EUR_USD - FIXED_FEE_EUR)
            else:
                # Nessuna rotta su Jupiter: verifica se è rug
                if not last_snap or last_snap["liq"] < 500.0 or exit_px <= entry_px * 0.05:
                    out_eur = 0.0
                    exit_mode = "JUPITER_RUG"
                else:
                    exit_mode = "SIM_FALLBACK"

        if out_eur is None:
            mult = (exit_px / entry_px) if (entry_px > 0 and exit_px > 0) else 0.0
            out_eur = max(0.0, size_eur * mult * (1.0 - FALLBACK_FRICTION) - FIXED_FEE_EUR)

        pnl_eur = out_eur - size_eur
        pnl_pct = (pnl_eur / size_eur) * 100.0 if size_eur > 0 else 0.0

        cur_upd = pconn.execute(
            "UPDATE positions SET status='CLOSED', exec_mode=?, exit_ts=?, exit_px=?, "
            "out_eur=?, pnl_eur=?, pnl_pct=? WHERE id=? AND status='OPEN'",
            (exit_mode, now_ts, exit_px, out_eur, pnl_eur, pnl_pct, pos_id),
        )
        if cur_upd.rowcount != 1:
            pconn.rollback()
            continue
        cash = get_cash(pconn) + out_eur
        set_cash(pconn, cash)  # commits the position update and the cash together

        locked = pconn.execute("SELECT COALESCE(SUM(size_eur), 0) FROM positions WHERE status='OPEN'").fetchone()[0]
        eq = cash + float(locked)
        icon = "🟢" if pnl_eur > 0 else "🔴"
        log(f"CLOSE {token[:8]} | {pnl_eur:+.2f}€ ({pnl_pct:+.1f}%) | mode={exit_mode} | eq={eq:.2f}€")
        send_telegram(
            f"{icon} <b>USCITA 30m [N1T] #{pos_id}</b>\n"
            f"Token: <code>{token[:8]}...</code> ({exit_mode})\n"
            f"PnL: <b>{pnl_eur:+.2f}€ ({pnl_pct:+.1f}%)</b> | Incasso: {out_eur:.2f}€"
            + format_stats_footer(pconn)
        )



def _vm_resources_info() -> str:
    import os, shutil
    lines = []
    try:
        mem = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as mf:
            for line in mf:
                parts = line.split()
                if len(parts) >= 2:
                    mem[parts[0].rstrip(":")] = int(parts[1])
        mt = mem.get("MemTotal", 0)
        ma = mem.get("MemAvailable", 0)
        mu = max(0, mt - ma)
        mp = (mu / mt * 100.0) if mt else 0.0
        me = "🔴" if mp >= 85 else ("🟡" if mp >= 75 else "🟢")
        st = mem.get("SwapTotal", 0)
        sf = mem.get("SwapFree", 0)
        su = max(0, st - sf)
        lines.append(
            f"• RAM: {me} {mu/1024:.0f}/{mt/1024:.0f} MiB ({mp:.0f}%) | Disp: {ma/1024:.0f} MiB"
            + (f" | Swap: {su/1024:.0f}/{st/1024:.0f} MiB" if st else "")
        )
    except Exception:
        lines.append("• RAM: N/D")
    try:
        du = shutil.disk_usage("/")
        dp = (du.used / du.total * 100.0) if du.total else 0.0
        de = "🔴" if dp >= 85 else ("🟡" if dp >= 75 else "🟢")
        lines.append(
            f"• Disco (/): {de} {du.used/1e9:.1f}/{du.total/1e9:.1f} GB ({dp:.0f}%) | Liberi: {du.free/1e9:.1f} GB"
        )
    except Exception:
        lines.append("• Disco (/): N/D")
    try:
        l1, l5, l15 = os.getloadavg()
        le = "🔴" if l1 >= 2.0 else ("🟡" if l1 >= 1.0 else "🟢")
        lines.append(f"• CPU Load: {le} {l1:.2f}, {l5:.2f}, {l15:.2f}")
    except Exception:
        lines.append("• CPU Load: N/D")
    return chr(10).join(lines)

def _proc_status(pattern: str) -> str:
    res = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True)
    pids = [p for p in res.stdout.strip().splitlines() if p]
    return f"🟢 ATTIVO (PID {pids[0]})" if pids else "🔴 FERMO"


def _last_snap_info(src_path: str, schema: dict) -> str:
    try:
        conn = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True, timeout=3)
        row = conn.execute(
            f"SELECT MIN({schema['ts_col']}), MAX({schema['ts_col']}) FROM snapshots"
        ).fetchone()
        conn.close()
        size_mb = os.path.getsize(src_path) / (1024 * 1024)
        if not row or not row[1]:
            return f"nessun dato ({size_mb:.1f} MB)"
        first_ts = parse_ts(row[0])
        last_ts = parse_ts(row[1])
        age_s = int(max(0, time.time() - last_ts))
        span_h = max(0.0, (last_ts - first_ts) / 3600.0)
        days, rem_h = divmod(int(span_h), 24)
        return (
            f"{age_s}s fa ({size_mb:.1f} MB)\n"
            f"• Età dati memecoins.db: <b>{span_h:.1f}h</b> ({days}g {rem_h}h)"
        )
    except Exception as exc:
        return f"errore lettura ({exc})"


def _diagnose_wave2_skip(tok_addr: str, db_path: str) -> str:
    try:
        c = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
        trow = c.execute(
            "SELECT source, mint_revoked, freeze_revoked, risks_summary, dex_paid "
            "FROM tokens WHERE token_address=?",
            (tok_addr,),
        ).fetchone()
        snaps = c.execute(
            "SELECT dex_id, liquidity_usd, market_cap, volume_m5, buys_m5, sells_m5, age_minutes "
            "FROM snapshots WHERE token_address=? ORDER BY collected_at_utc ASC",
            (tok_addr,),
        ).fetchall()
        c.close()
    except Exception:
        return ""
    if not trow:
        return ""

    t_src = str(trow[0] or "N/D")
    mint_rev, freeze_rev = trow[1], trow[2]
    rlow = str(trow[3] or "").lower()
    dex_paid = bool(trow[4])
    toxic = any(k in rlow for k in ("low liquidity", "copycat token", "creator history of rugged"))
    mf_bad = (mint_rev == 0 or freeze_rev == 0)

    w14_reasons = []
    if t_src != "pumpfun_grad":
        w14_reasons.append(f"Src={t_src} (≠pumpfun_grad)")
    if mf_bad:
        w14_reasons.append("M/F non revocati")
    if toxic:
        w14_reasons.append("RugCheck toxic")

    if not w14_reasons and snaps:
        dexes = {str(s[0] or "").lower() for s in snaps}
        if "pumpswap" not in dexes:
            w14_reasons.append(f"DEX={next(iter(dexes), 'N/D')} (≠pumpswap)")
        else:
            valid_age = [
                s for s in snaps
                if str(s[0] or "").lower() == "pumpswap"
                and s[6] is not None and float(s[6]) <= 30.0
            ]
            if not valid_age:
                w14_reasons.append("Age > 30m su pumpswap")
            else:
                max_liq = max(float(s[1] or 0.0) for s in valid_age)
                if max_liq < 35000.0:
                    w14_reasons.append(f"Liq max ${max_liq/1000:.1f}k (&lt;$35k)")
                else:
                    ok_liq = [s for s in valid_age if float(s[1] or 0.0) >= 35000.0]
                    best_avg = 0.0
                    for s in ok_liq:
                        tx = int(s[4] or 0) + int(s[5] or 0)
                        if tx > 0:
                            best_avg = max(best_avg, float(s[3] or 0.0) / tx)
                    if best_avg < 80.0:
                        w14_reasons.append(f"AvgTx max ${best_avg:.0f} (&lt;$80)")
                    else:
                        if max_liq < 38000.0:
                            w14_reasons.append(f"W4 Liq max ${max_liq/1000:.1f}k (&lt;$38k)")
                        elif best_avg < 200.0:
                            w14_reasons.append(f"W4 AvgTx max ${best_avg:.0f} (&lt;$200)")
                        w14_reasons.append("No trigger N1/Wave2 / BuyR&gt;95% (W4 &gt;85%) / check apertura")

    def _eval_retail_wallet(min_liq, min_vol, min_tx, avg_lo, avg_hi, buyr_lo, buyr_hi, require_dexpaid=False, max_mc=100000.0, dp_max_m=5):
        reasons = []
        if t_src not in ("pumpfun_grad", "pumpswap"):
            reasons.append(f"Src={t_src}")
        if require_dexpaid and not dex_paid:
            reasons.append("No DexPaid")
        if mf_bad:
            reasons.append("M/F")
        if toxic:
            reasons.append("RC toxic")
        if reasons or not snaps:
            return reasons

        valid_s = [s for s in snaps if s[6] is not None and float(s[6]) <= 30.0]
        if not valid_s:
            reasons.append("Age &gt; 30m")
            return reasons

        max_liq_v = max(float(s[1] or 0.0) for s in valid_s)
        max_vol_v = max(float(s[3] or 0.0) for s in valid_s)
        if max_liq_v < min_liq:
            reasons.append(f"Liq &lt;${min_liq/1000:.0f}k")
            return reasons
        if max_vol_v < min_vol:
            reasons.append(f"Vol5 &lt;${min_vol/1000:.0f}k")
            return reasons

        last_s = valid_s[-1]
        mc = float(last_s[2] or 0.0)
        vol5 = float(last_s[3] or 0.0)
        buys5 = int(last_s[4] or 0)
        sells5 = int(last_s[5] or 0)
        tx5 = buys5 + sells5

        if max_mc and mc > max_mc:
            reasons.append(f"MC ${mc/1000:.0f}k (>${max_mc/1000:.0f}k)")
        if tx5 < min_tx:
            reasons.append(f"TX5 &lt;{min_tx} ({tx5})")
        if tx5 > 0:
            avg_tx = vol5 / tx5
            buy_r = (buys5 / tx5) * 100.0
            if avg_tx < avg_lo or avg_tx > avg_hi:
                reasons.append(f"AvgTx ${avg_tx:.0f} (fuori ${avg_lo:.0f}-${avg_hi:.0f})")
            if buy_r < buyr_lo or buy_r > buyr_hi:
                reasons.append(f"BuyR {buy_r:.0f}% (fuori {buyr_lo:.0f}-{buyr_hi:.0f}%)")

        if not reasons:
            reasons.append(f"DP >{dp_max_m}m / Px non ↑ / RC >15 / check apertura")
        return reasons

    w5_reasons = _eval_retail_wallet(
        min_liq=12000.0, min_vol=10000.0, min_tx=10,
        avg_lo=35.0, avg_hi=80.0, buyr_lo=52.0, buyr_hi=65.0,
        require_dexpaid=True, max_mc=100000.0, dp_max_m=5,
    )
    w6_reasons = _eval_retail_wallet(
        min_liq=10000.0, min_vol=15000.0, min_tx=150,
        avg_lo=20.0, avg_hi=120.0, buyr_lo=55.0, buyr_hi=75.0,
        require_dexpaid=True, max_mc=100000.0, dp_max_m=3,
    )

    out = []
    if w14_reasons:
        out.append("🚫 <b>Skip W1-W4:</b> " + ", ".join(w14_reasons))
    if w5_reasons:
        out.append("🚫 <b>Skip W5:</b> " + ", ".join(w5_reasons))
    if w6_reasons:
        out.append("🚫 <b>Skip W6:</b> " + ", ".join(w6_reasons))
    return chr(10).join(out)


def _wave2_dbs_info() -> str:
    base = "/home/azureuser/memecoin_bot"
    parts = []
    tot_bytes = 0
    arch_cnt = 0
    for w in WALLETS:
        ico, wk, fpath = w["icon"], w["key"], w["db"]
        is_act = bool(w.get("active", True))
        if not is_act:
            if os.path.exists(fpath):
                tot_bytes += os.path.getsize(fpath)
            arch_cnt += 1
            continue
        if not os.path.exists(fpath):
            parts.append(f"{wk} n/d")
            continue
        tot_bytes += os.path.getsize(fpath)
        try:
            c = sqlite3.connect(f"file:{fpath}?mode=ro", uri=True, timeout=2)
            c.execute("PRAGMA query_only = ON;")
            op = c.execute("SELECT COUNT(*) FROM positions WHERE status='OPEN'").fetchone()[0]
            cl = c.execute("SELECT COUNT(*) FROM positions WHERE status='CLOSED'").fetchone()[0]
            c.close()
            parts.append(f"  • {ico} <b>{wk}</b>: <b>{cl + op}</b> trade ({cl}c/{op}o)")
        except Exception:
            parts.append(f"{wk}:err")
    if arch_cnt > 0:
        parts.append(f"  • 📦 <i>Archiviati: {arch_cnt} DB</i>")

    lat_path = os.path.join(base, "wave2_latency.db")
    lat_str = "Lat:n/d"
    if os.path.exists(lat_path):
        tot_bytes += os.path.getsize(lat_path)
        try:
            c = sqlite3.connect(f"file:{lat_path}?mode=ro", uri=True, timeout=2)
            tbls = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()]
            n_lat = c.execute(f"SELECT COUNT(*) FROM {tbls[0]}").fetchone()[0] if tbls else 0
            c.close()
            lat_str = f"Lat:{n_lat}"
        except Exception:
            lat_str = "Lat:err"

    sz_str = f"{tot_bytes / (1024 * 1024):.2f} MB" if tot_bytes >= 1024 * 1024 else f"{tot_bytes / 1024:.1f} KB"
    return f"{sz_str} ({lat_str})" + chr(10) + chr(10).join(parts)


def _ticks_db_info(ticks_path: str = "/home/azureuser/memecoin_bot/wave2_ticks.db") -> str:
    if not os.path.exists(ticks_path):
        return "non ancora creato"
    try:
        size_bytes = os.path.getsize(ticks_path)
        wal_path = f"{ticks_path}-wal"
        if os.path.exists(wal_path):
            size_bytes += os.path.getsize(wal_path)
        size_txt = f"{size_bytes / (1024 * 1024):.2f} MB" if size_bytes >= 1024 * 1024 else f"{size_bytes / 1024:.1f} KB"
        conn = sqlite3.connect(f"file:{ticks_path}?mode=ro", uri=True, timeout=3)
        row = conn.execute("SELECT COUNT(*), COUNT(DISTINCT pos_id) FROM ticks").fetchone()
        conn.close()
        n_ticks = int(row[0] or 0) if row else 0
        n_pos = int(row[1] or 0) if row else 0
        return f"{size_txt} ({n_ticks} tick, {n_pos} trade)"
    except Exception as exc:
        return f"errore lettura ({exc})"


def _wallet_meta_lines(conn: sqlite3.Connection) -> str:
    try:
        row_min = conn.execute(
            "SELECT MIN(entry_ts) FROM positions WHERE status IN ('OPEN', 'CLOSED')"
        ).fetchone()
        if row_min and row_min[0]:
            first_ts = float(row_min[0])
            elapsed_m = int(max(0, time.time() - first_ts) // 60)
            days, rem_m = divmod(elapsed_m, 1440)
            hrs, mins = divmod(rem_m, 60)
            dur = f"{days}g {hrs}h" if days > 0 else f"{hrs}h {mins}m"
            since_str = datetime.fromtimestamp(first_ts, tz=LOCAL_TZ).strftime("%d/%m %H:%M")
            age_line = f"⏱️ Attivo da: <b>{dur}</b> (dal {since_str})"
        else:
            age_line = "⏱️ Attivo da: <b>in attesa del 1° trade</b>"

        closed = [
            float(r[0] or 0.0)
            for r in conn.execute("SELECT pnl_eur FROM positions WHERE status='CLOSED'").fetchall()
        ]
        n_cl = len(closed)
        if n_cl > 0:
            wr = sum(1 for x in closed if x > 0) / n_cl * 100.0
            wins = sum(x for x in closed if x > 0)
            losses = abs(sum(x for x in closed if x <= 0))
            pf_s = f"{wins / losses:.2f}" if losses > 0 else ("∞" if wins > 0 else "0.00")
            tot_line = f"📊 Totale: <b>{n_cl}</b> chiusi | WR <b>{wr:.0f}%</b> | PF <b>{pf_s}</b>"
        else:
            tot_line = "📊 Totale: <b>0</b> chiusi"
        return f"{age_line}\n{tot_line}\n"
    except Exception:
        return ""


def _labeled_footer(conn: sqlite3.Connection, label: str) -> str:
    ft = format_stats_footer(conn)
    meta = _wallet_meta_lines(conn)
    if "──────────\n" in ft:
        return ft.replace("──────────\n", f"──────────\n{label}\n{meta}", 1)
    return f"\n──────────\n{label}\n{meta}{ft}"


def _v2_stats_footer(v2_path: str = "/home/azureuser/memecoin_bot/paper_trades_v2.db") -> str:
    if not os.path.exists(v2_path):
        return "\n──────────\n🧪 <b>V2 [BE50+VD]</b>\nNon ancora inizializzato"
    try:
        conn = sqlite3.connect(f"file:{v2_path}?mode=ro", uri=True, timeout=3)
        out = _labeled_footer(conn, "🧪 <b>V2 [BE50+VD]</b>")
        conn.close()
        return out
    except Exception as exc:
        return f"\n──────────\n🧪 <b>V2 [BE50+VD]</b>\nErrore lettura ({html.escape(str(exc))})"


def _pf_str(pnls: list[float]) -> str:
    wins = sum(x for x in pnls if x > 0)
    losses = abs(sum(x for x in pnls if x <= 0))
    if losses > 0:
        return f"{wins / losses:.2f}"
    return "∞" if wins > 0 else "0.00"


def _proc_uptime(pattern: str) -> str:
    try:
        out = subprocess.check_output(["pgrep", "-f", pattern], text=True, stderr=subprocess.DEVNULL).strip()
        pids = [p for p in out.splitlines() if p.isdigit()]
        if not pids:
            return ""
        et = subprocess.check_output(["ps", "-o", "etimes=", "-p", pids[0]], text=True, stderr=subprocess.DEVNULL).strip()
        secs = int(et)
        up_min = secs // 60
        days, rem_m = divmod(up_min, 1440)
        hrs, mins = divmod(rem_m, 60)
        return f" (up {days}g {hrs}h)" if days > 0 else f" (up {hrs}h {mins}m)"
    except Exception:
        return ""


def _db_entries_approx(src_path: str, schema: dict) -> str:
    try:
        conn = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True, timeout=3)
        table = schema.get("table", "snapshots")
        cnt = int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        conn.close()
        if cnt >= 1_000_000:
            return f"~{cnt / 1_000_000:.2f}M"
        if cnt >= 1_000:
            return f"~{cnt / 1_000:.1f}k"
        return str(cnt)
    except Exception:
        return "n/d"


_TG_POLL_ERR_STREAK = 0
_TG_POLL_BACKOFF_STEPS = (2, 5, 15, 30)


def _tg_get_updates(offset: int, poll_timeout: int = 0) -> list[dict]:
    global _TG_POLL_ERR_STREAK
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        return []
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/getUpdates?timeout={poll_timeout}&offset={offset}"
    try:
        with http_client.open_url(url, timeout=max(5, poll_timeout + 10)) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            _TG_POLL_ERR_STREAK = 0
            return data.get("result", []) if data.get("ok") else []
    except Exception as exc:
        delay = _TG_POLL_BACKOFF_STEPS[min(_TG_POLL_ERR_STREAK, len(_TG_POLL_BACKOFF_STEPS) - 1)]
        _TG_POLL_ERR_STREAK += 1
        log(f"[TG POLL ERROR] {exc} (backoff {delay}s)")
        time.sleep(delay)  # exponential backoff on consecutive poll failures
        return []


def init_tg_offset() -> int:
    updates = _tg_get_updates(0)
    return (updates[-1]["update_id"] + 1) if updates else 0


def _short_mode(mode: str) -> str:
    return {
        "JUPITER": "JUP",
        "JUPITER_RUG": "RUG",
        "SIM_6%": "SIM6",
        "SIM_FALLBACK": "SIM",
    }.get(mode, mode)


def build_history_page(
    pconn: sqlite3.Connection,
    port_id: int = 1,
    mode: str = "day",
    day_key: str = "",
    page: int = -1,
    limit: int | None = None,
) -> tuple[str, dict]:
    label = "[V1 N1T base]" if port_id == 1 else "[V2 BE50+VD]"
    cols = {r[1] for r in pconn.execute("PRAGMA table_info(positions)").fetchall()}
    has_reason = "exit_reason" in cols

    if has_reason:
        closed = pconn.execute(
            "SELECT id, token, exec_mode, entry_ts, exit_ts, size_eur, out_eur, pnl_eur, pnl_pct, COALESCE(exit_reason, '') "
            "FROM positions WHERE status = 'CLOSED' ORDER BY id ASC"
        ).fetchall()
    else:
        closed = [
            (*r, "")
            for r in pconn.execute(
                "SELECT id, token, exec_mode, entry_ts, exit_ts, size_eur, out_eur, pnl_eur, pnl_pct "
                "FROM positions WHERE status = 'CLOSED' ORDER BY id ASC"
            ).fetchall()
        ]

    opened = pconn.execute(
        "SELECT id, token, exec_mode, entry_ts, exit_due_ts, size_eur "
        "FROM positions WHERE status = 'OPEN' ORDER BY id ASC"
    ).fetchall()
    skipped_n = pconn.execute(
        "SELECT COUNT(*) FROM positions WHERE status = 'SKIPPED'"
    ).fetchone()[0]

    n_closed = len(closed)
    pnls = [float(r[7] or 0.0) for r in closed]
    tot_pnl = sum(pnls)
    wins = sum(p for p in pnls if p > 0)
    losses = abs(sum(p for p in pnls if p <= 0))
    pf = (wins / losses) if losses > 0 else (99.9 if wins > 0 else 0.0)
    wr = (sum(1 for p in pnls if p > 0) / n_closed * 100.0) if n_closed else 0.0
    best = max(closed, key=lambda r: float(r[7] or 0.0)) if closed else None
    worst = min(closed, key=lambda r: float(r[7] or 0.0)) if closed else None

    def _row_day(row: tuple) -> str:
        return datetime.fromtimestamp(float(row[3]), tz=LOCAL_TZ).strftime("%Y-%m-%d")

    days = sorted({_row_day(r) for r in closed})
    if mode not in ("day", "all"):
        mode = "day"

    if mode == "day" and days:
        if day_key not in days:
            day_key = days[-1]
        selected = [r for r in closed if _row_day(r) == day_key]
    else:
        day_key = ""
        selected = closed[-limit:] if (limit and limit > 0) else closed

    header_lines = [
        f"📜 <b>STORICO TRADE {label}</b>",
        f"• Chiusi: <b>{n_closed}</b> | Aperti: <b>{len(opened)}</b>"
        + (f" | Saltati: {skipped_n}" if skipped_n else ""),
        f"• WR: <b>{wr:.1f}%</b> | PF: <b>{pf:.2f}</b> | PnL chiusi: <b>{tot_pnl:+.2f}€</b>",
    ]
    if best and worst:
        header_lines.append(
            f"• Top: <code>{best[1][:6]}</code> <b>{float(best[7] or 0.0):+.2f}€</b> ({float(best[8] or 0.0):+.0f}%) | "
            f"Peggio: <code>{worst[1][:6]}</code> <b>{float(worst[7] or 0.0):+.2f}€</b> ({float(worst[8] or 0.0):+.0f}%)"
        )

    if mode == "day" and day_key:
        d_pnls = [float(r[7] or 0.0) for r in selected]
        d_tot = sum(d_pnls)
        d_wr = (sum(1 for p in d_pnls if p > 0) / len(d_pnls) * 100.0) if d_pnls else 0.0
        d_lbl = f"{day_key[8:10]}/{day_key[5:7]}"
        header_lines.append(
            f"📅 <b>Giorno {d_lbl}:</b> {len(selected)} chiusi | WR <b>{d_wr:.0f}%</b> | PnL <b>{d_tot:+.2f}€</b>"
        )

    open_lines: list[str] = []
    if opened:
        now_ts = time.time()
        open_lines.append("\n⏳ <b>POSIZIONI APERTE:</b>")
        for pid, tok, emode, _, due_ts, sz in opened:
            rem_m = max(0, int((float(due_ts) - now_ts) // 60))
            open_lines.append(
                f"• #{pid} <code>{tok[:8]}</code> ({_short_mode(emode)}) | {float(sz):.0f}€ | chiude tra {rem_m}m"
            )

    trade_lines: list[str] = []
    for pid, tok, emode, entry_ts, _, _, _, pnl_eur, pnl_pct, reason in selected:
        dt_str = datetime.fromtimestamp(float(entry_ts), tz=LOCAL_TZ).strftime(
            "%H:%M" if (mode == "day" and day_key) else "%d/%m %H:%M"
        )
        p_eur = float(pnl_eur or 0.0)
        p_pct = float(pnl_pct or 0.0)
        icon = "🟢" if p_eur > 0 else "🔴"
        r_tag = ""
        if port_id == 2 and reason:
            if reason.startswith("BE50"):
                r_tag = " [BE50]"
            elif reason.startswith("VOL_DEATH"):
                r_tag = " [VD]"
            elif reason.startswith("TIME"):
                r_tag = " [30m]"
        trade_lines.append(
            f"{icon} #{pid} {dt_str} | <code>{tok[:8]}</code> ({_short_mode(emode)}){r_tag} | "
            f"<b>{p_eur:+.2f}€</b> ({p_pct:+.1f}%)"
        )

    footer = format_stats_footer(pconn)
    base_len = len("\n".join(header_lines)) + len("\n".join(open_lines)) + len(footer) + 120
    budget = max(800, 3700 - base_len)
    max_per_page = 20

    pages: list[list[str]] = []
    cur: list[str] = []
    cur_len = 0
    for ln in trade_lines:
        if cur and (cur_len + len(ln) + 1 > budget or len(cur) >= max_per_page):
            pages.append(cur)
            cur, cur_len = [ln], len(ln) + 1
        else:
            cur.append(ln)
            cur_len += len(ln) + 1
    if cur or not pages:
        pages.append(cur)

    total_pages = len(pages)
    if page < 0 or page >= total_pages:
        page = total_pages - 1
    page_rows = pages[page]

    lines = list(header_lines) + open_lines
    if not trade_lines:
        lines.append("\nNessun trade chiuso finora.")
    else:
        if mode == "day" and day_key:
            sec_title = f"TRADE DEL {day_key[8:10]}/{day_key[5:7]} ({len(selected)})"
        else:
            sec_title = f"TRADE CHIUSI ({len(selected)})"
        if total_pages > 1:
            sec_title += f" — Pag. {page + 1}/{total_pages}"
        lines.append(f"\n📋 <b>{sec_title}:</b>")
        lines.extend(page_rows)

    text_out = "\n".join(lines) + footer

    dk = day_key if mode == "day" else "_"
    kb: list[list[dict]] = []

    # 1. Bottoni pagina (se supera limite caratteri o max_per_page)
    if total_pages > 1:
        row_p: list[dict] = []
        if page > 0:
            row_p.append({"text": "◀️ Prec", "callback_data": f"hist:{port_id}:{mode}:{dk}:{page - 1}"})
        row_p.append({"text": f"📄 {page + 1}/{total_pages}", "callback_data": "hist:noop"})
        if page < total_pages - 1:
            row_p.append({"text": "Succ ▶️", "callback_data": f"hist:{port_id}:{mode}:{dk}:{page + 1}"})
        kb.append(row_p)

    # 2. Bottoni giorno (in vista per giorno)
    if mode == "day" and days:
        idx = days.index(day_key)
        row_d: list[dict] = []
        if idx > 0:
            pd = days[idx - 1]
            row_d.append({"text": f"◀️ {pd[8:10]}/{pd[5:7]}", "callback_data": f"hist:{port_id}:day:{pd}:-1"})
        row_d.append({"text": f"📅 {day_key[8:10]}/{day_key[5:7]}", "callback_data": "hist:noop"})
        if idx < len(days) - 1:
            nd = days[idx + 1]
            row_d.append({"text": f"{nd[8:10]}/{nd[5:7]} ▶️", "callback_data": f"hist:{port_id}:day:{nd}:-1"})
        kb.append(row_d)

    # 3. Cambio modalità + Aggiorna
    row_ctrl: list[dict] = []
    if mode == "day":
        row_ctrl.append({"text": "📋 Tutti i trade", "callback_data": f"hist:{port_id}:all:_:-1"})
    else:
        row_ctrl.append({"text": "📅 Per giorno", "callback_data": f"hist:{port_id}:day::-1"})
    row_ctrl.append({"text": "🔄 Aggiorna", "callback_data": f"hist:{port_id}:{mode}:{dk}:{page}"})
    kb.append(row_ctrl)

    return text_out, {"inline_keyboard": kb}


_BACKUP_LOCK = threading.Lock()
BACKUP_STATE_FILE = "/home/azureuser/memecoin_bot/.last_backup_day"
BACKUP_RETRY_SEC = 1800.0
_LAST_AUTO_BACKUP_TRY = 0.0


def _get_backup_lock():
    return _BACKUP_LOCK


def _stats_block(
    db_path: str,
    title: str,
    is_v2: bool = False,
    start_cap: float = 150.0,
    since_ts: float | None = None,
) -> str:
    if not os.path.exists(db_path):
        return f"<b>{title}</b>\n<i>Database non inizializzato.</i>"
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(positions)").fetchall()}
        has_reason = "exit_reason" in cols
        where_extra = " AND exit_ts >= ?" if since_ts is not None else ""
        params = (since_ts,) if since_ts is not None else ()
        if has_reason:
            closed = conn.execute(
                "SELECT id, token, COALESCE(pnl_eur, 0.0), COALESCE(pnl_pct, 0.0), COALESCE(exit_reason, '') "
                f"FROM positions WHERE status = 'CLOSED'{where_extra} ORDER BY id ASC",
                params,
            ).fetchall()
        else:
            closed = [
                (*r, "")
                for r in conn.execute(
                    "SELECT id, token, COALESCE(pnl_eur, 0.0), COALESCE(pnl_pct, 0.0) "
                    f"FROM positions WHERE status = 'CLOSED'{where_extra} ORDER BY id ASC",
                    params,
                ).fetchall()
            ]
        open_n = conn.execute("SELECT COUNT(*) FROM positions WHERE status = 'OPEN'").fetchone()[0]
    finally:
        conn.close()

    n = len(closed)
    if n == 0:
        return f"<b>{title}</b>\n• Trade: <b>0</b> chiusi | Aperti: <b>{open_n}</b>"

    pnls = [float(r[2]) for r in closed]
    tot_pnl = sum(pnls)
    equity = start_cap + tot_pnl
    roi_pct = (tot_pnl / start_cap * 100.0) if start_cap > 0 else 0.0

    win_pnls = [p for p in pnls if p > 0]
    loss_pnls = [p for p in pnls if p <= 0]
    n_win, n_loss = len(win_pnls), len(loss_pnls)
    wr = n_win / n * 100.0
    sum_w = sum(win_pnls)
    sum_l = abs(sum(loss_pnls))
    pf = (sum_w / sum_l) if sum_l > 0 else (99.9 if sum_w > 0 else 0.0)
    avg_w = (sum_w / n_win) if n_win else 0.0
    avg_l = (sum(loss_pnls) / n_loss) if n_loss else 0.0
    exp_t = tot_pnl / n

    rugs = [r for r in closed if float(r[3]) <= -95.0]
    runners = [r for r in closed if float(r[3]) >= 50.0]
    rug_pnl = sum(float(r[2]) for r in rugs)
    run_pnl = sum(float(r[2]) for r in runners)
    no_rug_pnl = tot_pnl - rug_pnl

    best = max(closed, key=lambda r: float(r[2]))
    worst = min(closed, key=lambda r: float(r[2]))

    pnl_line = (
        f"• PnL oggi: <b>{tot_pnl:+.2f}€</b>"
        if since_ts is not None
        else f"• PnL totale: <b>{tot_pnl:+.2f}€</b> ({roi_pct:+.1f}%) | Equity: <b>{equity:.2f}€</b>"
    )

    lines = [
        f"<b>{title}</b>",
        f"• Trade: <b>{n}</b> chiusi ({n_win}🟢 / {n_loss}🔴) | Aperti: <b>{open_n}</b>",
        pnl_line,
        f"• WR: <b>{wr:.1f}%</b> | PF: <b>{pf:.2f}</b> | Media/trade: <b>{exp_t:+.2f}€</b>",
        f"• Media win: <b>{avg_w:+.2f}€</b> | Media loss: <b>{avg_l:+.2f}€</b>",
        f"• Runner (≥+50%): <b>{len(runners)}</b> ({run_pnl:+.2f}€) | Rug (≤-95%): <b>{len(rugs)}</b> ({rug_pnl:+.2f}€)",
        f"• PnL senza rug: <b>{no_rug_pnl:+.2f}€</b>",
        f"• Top: <code>{best[1][:6]}</code> <b>{float(best[2]):+.2f}€</b> ({float(best[3]):+.0f}%) | "
        f"Peggio: <code>{worst[1][:6]}</code> <b>{float(worst[2]):+.2f}€</b> ({float(worst[3]):+.0f}%)",
    ]

    if is_v2 and has_reason:
        c_be = sum(1 for r in closed if str(r[4]).startswith("BE50"))
        c_vd = sum(1 for r in closed if str(r[4]).startswith("VOL_DEATH"))
        c_t30 = sum(1 for r in closed if str(r[4]).startswith("TIME"))
        lines.append(f"• Uscite V2: BE50 <b>{c_be}</b> | VolDeath <b>{c_vd}</b> | Time30m <b>{c_t30}</b>")

    return "\n".join(lines)


def send_telegram_document(file_path: str, caption: str = "") -> tuple[bool, str]:
    token = globals().get("TG_BOT_TOKEN") or globals().get("BOT_TOKEN")
    chat_id = globals().get("TG_CHAT_ID") or globals().get("CHAT_ID")
    fields: dict[str, str] = {"chat_id": str(chat_id)}
    if caption:
        fields["caption"] = caption[:1024]
        fields["parse_mode"] = "HTML"
    url = f"https://api.telegram.org/bot{token}/sendDocument"
    try:
        http_client.post_multipart_file(
            url=url,
            fields=fields,
            file_field="document",
            file_path=file_path,
            content_type="application/zip",
            timeout=90,
        )
        return True, "OK"
    except Exception as exc:
        return False, str(exc)


def _sqlite_safe_copy(src_db: str, dst_db: str) -> None:
    s_conn = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=10)
    d_conn = sqlite3.connect(dst_db)
    try:
        s_conn.backup(d_conn)
    finally:
        d_conn.close()
        s_conn.close()


def run_backup_task(is_auto: bool = False) -> None:
    import glob
    import html
    import shutil
    import tempfile
    import zipfile

    lock = _get_backup_lock()
    if not lock.acquire(blocking=False):
        if not is_auto:
            send_telegram("⏳ Un backup è già in corso, attendi qualche secondo.")
        return

    base_dir = "/home/azureuser/memecoin_bot"
    backup_dir = os.path.join(base_dir, "backups")
    ts_str = datetime.now(LOCAL_TZ).strftime("%Y%m%d_%H%M")
    tag = "AUTOMATICO" if is_auto else "MANUALE"
    tmp_dir = None

    try:
        os.makedirs(backup_dir, exist_ok=True)
        # Keep temp backup files on SSD, never on /tmp (tmpfs in RAM on Azure VM)
        tmp_parent = os.path.join(backup_dir, ".tmp")
        os.makedirs(tmp_parent, exist_ok=True)
        tmp_dir = tempfile.mkdtemp(prefix="mc_bkp_", dir=tmp_parent)
        core_zip = os.path.join(backup_dir, f"backup_core_{ts_str}.zip")
        from wallets_config import WALLET_DB_NAMES
        core_dbs = WALLET_DB_NAMES + ["wave2_latency.db", "wave2_ticks.db", "alpha_calls.db", "alpha_paper.db"]
        included_code = 0
        included_dbs = []

        with zipfile.ZipFile(core_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for pattern in ("*.py", "*.sh"):
                for fpath in sorted(glob.glob(os.path.join(base_dir, pattern))):
                    zf.write(fpath, arcname=f"code/{os.path.basename(fpath)}")
                    included_code += 1
            for db_name in core_dbs:
                db_src = os.path.join(base_dir, db_name)
                if os.path.exists(db_src):
                    db_tmp = os.path.join(tmp_dir, db_name)
                    _sqlite_safe_copy(db_src, db_tmp)
                    zf.write(db_tmp, arcname=f"db/{db_name}")
                    included_dbs.append(db_name)

        core_mb = os.path.getsize(core_zip) / (1024 * 1024)
        cap = (
            f"💾 <b>BACKUP {tag} ({ts_str})</b>\n"
            f"• Script: <b>{included_code}</b> (.py/.sh)\n"
            f"• DB: {', '.join(included_dbs) or 'nessuno'}\n"
            f"• Dimensione: <b>{core_mb:.2f} MB</b>"
        )

        if core_mb <= 45.0:
            ok, err = send_telegram_document(core_zip, caption=cap)
            if not ok:
                time.sleep(2)
                ok, err = send_telegram_document(core_zip, caption=cap)
            if not ok:
                send_telegram(f"❌ Errore invio backup core su Telegram: <code>{html.escape(str(err)[:250])}</code>")
        else:
            send_telegram(
                f"⚠️ Backup core salvato in locale (<b>{core_mb:.1f} MB</b>, oltre limite Telegram 50 MB):\n"
                f"<code>{core_zip}</code>"
            )

        # Backup separato per memecoins.db (può crescere molto)
        mc_src = os.path.join(base_dir, "memecoins.db")
        if os.path.exists(mc_src):
            mc_tmp = os.path.join(tmp_dir, "memecoins.db")
            _sqlite_safe_copy(mc_src, mc_tmp)
            mc_zip = os.path.join(backup_dir, f"backup_memecoins_{ts_str}.zip")
            with zipfile.ZipFile(mc_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                zf.write(mc_tmp, arcname="db/memecoins.db")
            mc_mb = os.path.getsize(mc_zip) / (1024 * 1024)
            send_mc_tg = (not is_auto) or (os.environ.get("BACKUP_SEND_MEMECOINS_TG", "0") == "1")
            if not send_mc_tg:
                log(f"[BACKUP] memecoins.db salvato in locale ({mc_mb:.2f} MB), invio TG saltato per backup automatico")
            elif mc_mb <= 45.0:
                ok2, err2 = send_telegram_document(
                    mc_zip,
                    caption=f"🗄️ <b>memecoins.db ({ts_str})</b> — {mc_mb:.2f} MB",
                )
                if not ok2:
                    time.sleep(2)
                    ok2, err2 = send_telegram_document(
                        mc_zip,
                        caption=f"🗄️ <b>memecoins.db ({ts_str})</b> — {mc_mb:.2f} MB",
                    )
                if not ok2:
                    send_telegram(f"⚠️ memecoins.db salvato in locale, errore invio TG: <code>{html.escape(str(err2)[:200])}</code>")
            else:
                chunk_bytes = 40 * 1024 * 1024
                total_size = os.path.getsize(mc_zip)
                n_parts = (total_size + chunk_bytes - 1) // chunk_bytes
                base_name = os.path.basename(mc_zip)
                failed_parts = []
                with open(mc_zip, "rb") as src_f:
                    for idx in range(1, n_parts + 1):
                        data = src_f.read(chunk_bytes)
                        if not data:
                            break
                        part_path = os.path.join(tmp_dir, f"{base_name}.part{idx:03d}")
                        with open(part_path, "wb") as pf:
                            pf.write(data)
                        part_mb = len(data) / (1024 * 1024)
                        part_cap = (
                            f"🗄️ <b>memecoins.db ({ts_str})</b> — parte <b>{idx}/{n_parts}</b> "
                            f"({part_mb:.2f} MB / tot {mc_mb:.2f} MB)"
                        )
                        ok_p, err_p = send_telegram_document(part_path, caption=part_cap)
                        if not ok_p:
                            time.sleep(2)
                            ok_p, err_p = send_telegram_document(part_path, caption=part_cap)
                        if not ok_p:
                            failed_parts.append(f"{idx}/{n_parts}: {err_p}")
                        try:
                            os.remove(part_path)
                        except Exception:
                            pass
                        if idx < n_parts:
                            time.sleep(1)
                if failed_parts:
                    send_telegram(
                        f"⚠️ <b>memecoins.db</b> salvato in locale (<code>{mc_zip}</code>), "
                        f"errori invio parti TG: <code>{html.escape('; '.join(failed_parts)[:250])}</code>"
                    )

        if is_auto:
            # The day counts as backed up only once the local zips exist
            try:
                with open(BACKUP_STATE_FILE, "w", encoding="utf-8") as f:
                    f.write(datetime.now(LOCAL_TZ).strftime("%Y-%m-%d"))
            except Exception as exc:
                log(f"[BACKUP] stato giornaliero non salvato: {exc}")

        # Pulizia backup locali più vecchi di 7 giorni
        cutoff = time.time() - 7 * 86400
        for old_f in glob.glob(os.path.join(backup_dir, "backup_*.zip")):
            try:
                if os.path.getmtime(old_f) < cutoff:
                    os.remove(old_f)
            except Exception:
                pass
    except Exception as exc:
        log(f"[BACKUP ERROR] {exc}")
        send_telegram(f"❌ Errore durante il backup: <code>{html.escape(str(exc)[:300])}</code>")
    finally:
        if tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        lock.release()


def maybe_run_daily_backup() -> None:
    if os.environ.get("DISABLE_INLINE_AUTO_BACKUP", "0") == "1":
        return
    now = datetime.now(LOCAL_TZ)
    if now.hour == 0 and now.minute < 5:
        return
    global _LAST_AUTO_BACKUP_TRY
    today = now.strftime("%Y-%m-%d")
    last_day = ""
    if os.path.exists(BACKUP_STATE_FILE):
        try:
            with open(BACKUP_STATE_FILE, "r", encoding="utf-8") as f:
                last_day = f.read().strip()
        except Exception:
            last_day = ""
    if last_day == today:
        return
    # run_backup_task writes BACKUP_STATE_FILE when it succeeds; until then retry every 30 min
    if time.time() - _LAST_AUTO_BACKUP_TRY < BACKUP_RETRY_SEC:
        return
    _LAST_AUTO_BACKUP_TRY = time.time()
    threading.Thread(target=run_backup_task, kwargs={"is_auto": True}, daemon=True).start()


def _latest_snap(src_path: str, schema: dict, token: str) -> tuple[float, float]:
    try:
        conn = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True, timeout=3)
        if schema["join_tokens"]:
            sql = (
                f"SELECT s.{schema['px_col']}, s.{schema['liq_col']} "
                f"FROM snapshots s JOIN tokens t ON s.token_id = t.id "
                f"WHERE t.{schema['tok_addr_col']} = ? "
                f"ORDER BY s.{schema['ts_col']} DESC LIMIT 1"
            )
        else:
            sql = (
                f"SELECT {schema['px_col']}, {schema['liq_col']} "
                f"FROM snapshots WHERE {schema['snap_tok_col']} = ? "
                f"ORDER BY {schema['ts_col']} DESC LIMIT 1"
            )
        row = conn.execute(sql, (token,)).fetchone()
        conn.close()
        if row and row[0]:
            return float(row[0]), float(row[1] or 0.0)
    except Exception:
        pass
    return 0.0, 0.0


def build_open_message(pconn: sqlite3.Connection, schema: dict) -> str:
    rows = pconn.execute(
        "SELECT id, token, exec_mode, size_eur, entry_px, token_amount_raw, exit_due_ts "
        "FROM positions WHERE status = 'OPEN' ORDER BY id ASC"
    ).fetchall()

    if not rows:
        return (
            "⏳ <b>POSIZIONI APERTE [V1 N1T base]</b>\n"
            "Nessuna posizione aperta al momento.\n"
            f"🕒 <i>Aggiornato: {datetime.now(LOCAL_TZ).strftime('%H:%M:%S')}</i>"
            + format_stats_footer(pconn)
        )

    now_ts = time.time()
    lines = [f"⏳ <b>POSIZIONI APERTE [V1 N1T base] ({len(rows)})</b>"]
    tot_unreal = 0.0

    for pid, tok, mode, size_eur, entry_px, tok_raw, due_ts in rows:
        size_eur = float(size_eur)
        entry_px = float(entry_px)
        rem_s = max(0, int(float(due_ts) - now_ts))
        rem_m, rem_sec = divmod(rem_s, 60)
        cur_px, cur_liq = _latest_snap(SOURCE_DB, schema, tok)

        est_out = None
        quote_src = "DB"
        if mode == "JUPITER" and tok_raw and int(tok_raw) > 0:
            q = jupiter_quote(tok, USDC_MINT, int(tok_raw))
            if q:
                usdc_out = int(q["outAmount"]) / 1_000_000.0
                est_out = max(0.0, usdc_out / EUR_USD - FIXED_FEE_EUR)
                quote_src = "JUP"

        if est_out is None:
            mult = (cur_px / entry_px) if (entry_px > 0 and cur_px > 0) else 0.0
            est_out = max(0.0, size_eur * mult * (1.0 - FALLBACK_FRICTION) - FIXED_FEE_EUR)

        pnl_eur = est_out - size_eur
        pnl_pct = (pnl_eur / size_eur) * 100.0 if size_eur > 0 else 0.0
        tot_unreal += pnl_eur
        icon = "🟢" if pnl_eur > 0 else "🔴"
        liq_txt = f" | Liq: ${cur_liq:,.0f}" if cur_liq > 0 else ""

        entry_hhmm = datetime.fromtimestamp(float(due_ts) - 1800.0, tz=LOCAL_TZ).strftime("%H:%M")
        now_px_txt = f" | Now: <code>${cur_px:.6g}</code>" if cur_px > 0 else ""
        lines.append(
            f"\n{icon} <b>#{pid}</b> <code>{tok[:8]}</code> ({quote_src})\n"
            f"   Live: <b>{pnl_eur:+.2f}€ ({pnl_pct:+.1f}%)</b>{liq_txt}\n"
            f"   Entry: <code>${entry_px:.6g}</code> ({entry_hhmm}){now_px_txt}\n"
            f"   Chiude tra: <b>{rem_m}m {rem_sec:02d}s</b> | "
            f"<a href=\"https://dexscreener.com/solana/{tok}\">DexScreener</a>"
        )

    lines.append(f"\n📊 PnL non realizzato totale: <b>{tot_unreal:+.2f}€</b>")
    lines.append(f"🕒 <i>Aggiornato: {datetime.now(LOCAL_TZ).strftime('%H:%M:%S')}</i>")
    return "\n".join(lines) + format_stats_footer(pconn)


def poll_telegram_commands(pconn: sqlite3.Connection, schema: dict, start_ts: float, offset: int, poll_timeout: int = 0) -> int:
    updates = _tg_get_updates(offset, poll_timeout=poll_timeout)
    for upd in updates:
        offset = max(offset, int(upd["update_id"]) + 1)
        try:
            cb = upd.get("callback_query")
            if cb:
                cb_id = cb.get("id", "")
                cb_msg = cb.get("message") or {}
                cb_chat_id = str(cb_msg.get("chat", {}).get("id", ""))
                cb_msg_id = cb_msg.get("message_id")
                cb_data = (cb.get("data") or "").strip()
                if cb_chat_id == TG_CHAT_ID and cb_msg_id:
                    if cb_data == "refresh_open":
                        import wave2_ui
                        answer_callback_query(cb_id, "Aggiornato")
                        op_txt, op_mk = wave2_ui.build_w2_open_message()
                        edit_telegram_message(cb_chat_id, int(cb_msg_id), op_txt, reply_markup=op_mk)
                    elif cb_data == "send_open":
                        import wave2_ui
                        answer_callback_query(cb_id, "Apro /open")
                        send_chat_action("typing", cb_chat_id)
                        op_txt, op_mk = wave2_ui.build_w2_open_message()
                        send_telegram(op_txt, reply_markup=op_mk)
                    elif cb_data == "open_moonbag":
                        import wave2_ui
                        answer_callback_query(cb_id, "Moonbag aperte")
                        op_txt, op_mk = wave2_ui.build_w2_open_message(only_moonbag=True)
                        edit_telegram_message(cb_chat_id, int(cb_msg_id), op_txt, reply_markup=op_mk)
                    elif cb_data.startswith("daily:"):
                        import daily_report
                        d_arg = cb_data.split(":", 1)[1].strip()
                        answer_callback_query(cb_id, "Aggiornato")
                        d_txt, d_mk = daily_report.build_daily_view(d_arg)
                        edit_telegram_message(cb_chat_id, int(cb_msg_id), d_txt, reply_markup=d_mk)
                    elif cb_data.startswith("alpha:"):
                        import sys_commands
                        parts_a = cb_data.split(":", 2)
                        a_mode = parts_a[1] if len(parts_a) > 1 else "main"
                        a_arg = parts_a[2] if len(parts_a) > 2 else ""
                        answer_callback_query(cb_id, "Aggiornato")
                        a_txt, a_mk = sys_commands.build_alpha_view(a_mode, a_arg)
                        edit_telegram_message(cb_chat_id, int(cb_msg_id), a_txt, reply_markup=a_mk)
                    elif cb_data.startswith("snow:"):
                        import sys_commands
                        s_tab = cb_data.split(":", 1)[1].strip() or "main"
                        answer_callback_query(cb_id, "Aggiornato")
                        s_txt, s_mk = sys_commands.build_snow_view(s_tab)
                        edit_telegram_message(cb_chat_id, int(cb_msg_id), s_txt, reply_markup=s_mk)
                    elif cb_data.startswith("veritas:"):
                        import sys_commands
                        v_tab = cb_data.split(":", 1)[1].strip() or "main"
                        answer_callback_query(cb_id, "Aggiornato")
                        v_txt, v_mk = sys_commands.build_veritas_view(v_tab)
                        edit_telegram_message(cb_chat_id, int(cb_msg_id), v_txt, reply_markup=v_mk)
                    elif cb_data.startswith("daily_coin:"):
                        coin_arg = cb_data.split(":", 1)[1].strip()
                        answer_callback_query(cb_id, "Apro TRACK COIN...")
                        coin_msg = build_coin_track_message(pconn, coin_arg)
                        send_telegram(coin_msg, reply_markup=coin_refresh_markup(coin_msg))
                    elif cb_data.startswith("refresh_coin:"):
                        coin_arg = cb_data.split(":", 1)[1].strip()
                        answer_callback_query(cb_id, "Aggiornato")
                        coin_msg = build_coin_track_message(pconn, coin_arg)
                        edit_telegram_message(
                            cb_chat_id,
                            int(cb_msg_id),
                            coin_msg,
                            reply_markup=coin_refresh_markup(coin_msg),
                        )
                    elif cb_data == "refresh_open_all":
                        import wave2_ui
                        answer_callback_query(cb_id, "Aggiornato")
                        op_txt, op_mk = wave2_ui.build_w2_open_message()
                        edit_telegram_message(cb_chat_id, int(cb_msg_id), op_txt, reply_markup=op_mk)
                    elif cb_data == "hist:noop":
                        answer_callback_query(cb_id)
                    elif cb_data == "restart:cancel":
                        answer_callback_query(cb_id, "Annullato")
                        edit_telegram_message(cb_chat_id, int(cb_msg_id), "❌ Riavvio annullato.")
                    elif cb_data == "refresh_compare":
                        import wave2_ui
                        answer_callback_query(cb_id, "Aggiornato")
                        cmp_txt, cmp_mk = wave2_ui.build_w2_compare_message()
                        edit_telegram_message(cb_chat_id, int(cb_msg_id), cmp_txt, reply_markup=cmp_mk)
                    elif cb_data == "refresh_stats":
                        import wave2_ui
                        answer_callback_query(cb_id, "Aggiornato")
                        st_txt, st_mk = wave2_ui.build_w2_stats_message()
                        edit_telegram_message(cb_chat_id, int(cb_msg_id), st_txt, reply_markup=st_mk)
                    elif cb_data == "refresh_stats_today":
                        import wave2_ui
                        answer_callback_query(cb_id, "Statistiche di oggi")
                        st_txt, st_mk = wave2_ui.build_w2_stats_message("today")
                        edit_telegram_message(cb_chat_id, int(cb_msg_id), st_txt, reply_markup=st_mk)
                    elif cb_data.startswith("w2_stats_day:"):
                        import wave2_ui
                        d_arg = cb_data.split(":", 1)[1].strip()
                        answer_callback_query(cb_id, f"Statistiche {d_arg}")
                        st_txt, st_mk = wave2_ui.build_w2_stats_message(d_arg)
                        edit_telegram_message(cb_chat_id, int(cb_msg_id), st_txt, reply_markup=st_mk)
                    elif cb_data in ("w2_wallet:active", "w2_wallet:arch"):
                        import wave2_ui
                        is_arch = (cb_data == "w2_wallet:arch")
                        answer_callback_query(cb_id, "Archivio" if is_arch else "Portafogli attivi")
                        w_txt, w_mk = wave2_ui.build_w2_wallet_view(show_archived=is_arch)
                        edit_telegram_message(cb_chat_id, int(cb_msg_id), w_txt, reply_markup=w_mk)
                    elif cb_data == "restart:confirm":
                        # restart_expired_60s
                        cb_msg_date = int((cb.get('message') or {}).get('date') or 0)
                        if not cb_msg_date or (time.time() - cb_msg_date) > 60:
                            answer_callback_query(cb_id, '⏳ Richiesta scaduta (oltre 60s)')
                            edit_telegram_message(
                                cb_chat_id,
                                int(cb_msg_id),
                                '⏳ <b>Richiesta di riavvio scaduta</b> (oltre 60s).\n<i>Invia di nuovo /restart se necessario.</i>',
                                reply_markup={'inline_keyboard': []},
                            )
                            continue
                        answer_callback_query(cb_id, "Riavvio in corso...")
                        edit_telegram_message(
                            cb_chat_id,
                            int(cb_msg_id),
                            "🔄 <b>Riavvio di tutti i 6 servizi Solana in corso...</b>\n"
                            "• memecoin-collector\n• paper-tick-logger\n• alpha-listener\n• alpha-paper\n• wave2-trader\n• paper-telegram\n\n"
                            "<i>Attendi 5 secondi e verifica con /status.</i>",
                        )
                        try:
                            ack_url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/getUpdates?offset={offset}&timeout=0"
                            with http_client.open_url(ack_url, timeout=5) as resp:
                                resp.read()
                        except Exception:
                            pass
                        res = subprocess.run(
                            [
                                "sudo", "-n", "systemctl", "restart", "--no-block",
                                "memecoin-collector", "paper-tick-logger", "alpha-listener",
                                "alpha-paper", "wave2-trader", "paper-telegram",
                            ],
                            capture_output=True,
                            text=True,
                            timeout=5,
                        )
                        if res.returncode != 0:
                            err = (res.stderr or res.stdout or "errore sconosciuto").strip()
                            send_telegram(f"❌ Errore riavvio servizi: <code>{html.escape(err[:300])}</code>")
                    elif cb_data.startswith("coin:"):
                        c_addr = cb_data.split(":", 1)[1].strip()
                        answer_callback_query(cb_id, "Apro scheda coin...")
                        coin_msg = build_coin_track_message(pconn, c_addr)
                        send_telegram(coin_msg, reply_markup=coin_refresh_markup(coin_msg))
                    elif cb_data.startswith("w2_hist:"):
                        import wave2_ui
                        hp = cb_data.split(":")
                        wk = hp[1] if len(hp) > 1 else "B1"
                        pg = int(hp[2]) if len(hp) > 2 and hp[2].isdigit() else 0
                        answer_callback_query(cb_id, f"Storico {wk}")
                        h_txt, h_mk = wave2_ui.build_w2_history_page(wk, pg)
                        edit_telegram_message(cb_chat_id, int(cb_msg_id), h_txt, reply_markup=h_mk)
                continue
            msg = upd.get("message") or {}
            if str(msg.get("chat", {}).get("id", "")) != TG_CHAT_ID:
                continue
            text = (msg.get("text") or "").strip().lower()
            log(f"[TG MSG] chat={msg.get('chat', {}).get('id')} text={text!r}")
            if text.startswith("/status") or text == "status":
                up_min = int((time.time() - start_ts) // 60)
                up_h, up_m = divmod(up_min, 60)
                alpha_db_str = "n/d"
                adb_p = "/home/azureuser/memecoin_bot/alpha_calls.db"
                if os.path.exists(adb_p):
                    try:
                        adb_mb = os.path.getsize(adb_p) / (1024 * 1024)
                        ac = sqlite3.connect(f"file:{adb_p}?mode=ro", uri=True, timeout=2)
                        try:
                            n_c = ac.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
                            n_t = ac.execute("SELECT COUNT(*) FROM calls WHERE status='TRACKING'").fetchone()[0]
                        finally:
                            ac.close()
                        alpha_db_str = f"{adb_mb:.2f} MB ({n_c} call, {n_t} track)"
                    except Exception:
                        alpha_db_str = "errore lettura"
                send_telegram(
                    f"🖥️ <b>STATO VM AZURE</b>\n\n"
                    f"⚙️ <b>Servizi</b>\n"
                    f"• collector.py: {_proc_status('collector.py')}{_proc_uptime('collector.py')}\n"
                    f"• wave2_trader.py: {_proc_status('wave2_trader.py')}{_proc_uptime('wave2_trader.py')}\n"
                    f"• tick_logger.py: {_proc_status('tick_logger.py')}{_proc_uptime('tick_logger.py')}\n"
                    f"• telegram_bot.py: {_proc_status('telegram_bot.py')} (up {up_h}h {up_m}m)\n"
                    f"• alpha_listener.py: {_proc_status('alpha_listener.py')}{_proc_uptime('alpha_listener.py')}\n"
                    f"• alpha_paper_wallet.py: {_proc_status('alpha_paper_wallet.py')}{_proc_uptime('alpha_paper_wallet.py')}\n"
                    f"──────────\n"
                    f"🗄️ <b>Database</b>\n"
                    f"• <b>🌊 v4</b>: {_wave2_dbs_info()}\n"
                    f"• <b>Tick 🌊 v4</b>: {_ticks_db_info()}\n"
                    f"• <b>Alpha Calls</b>: {alpha_db_str}\n"
                    f"• <b>memecoins.db</b>: {_last_snap_info(SOURCE_DB, schema)}\n"
                    f"• <b>Snapshot totali</b>: {_db_entries_approx(SOURCE_DB, schema)}\n"
                    f"──────────\n"
                    f"📊 <b>Risorse VM</b>\n" + _vm_resources_info()
                )
            elif text in ("/wallet", "wallet", "/wallets", "wallets", "/portafogli", "portafogli"):
                import wave2_ui
                w_txt, w_mk = wave2_ui.build_w2_wallet_view(show_archived=False)
                send_telegram(w_txt, reply_markup=w_mk)
            elif text in ("/storico", "storico") or text.startswith(("/storico ", "storico ")):
                import wave2_ui
                parts = text.split(maxsplit=1)
                h_txt, h_mk = wave2_ui.build_w2_history_page(parts[1].strip() if len(parts) > 1 else "B1", 0)
                send_telegram(h_txt, reply_markup=h_mk)
            elif text in ("/restart", "restart"):
                send_telegram(
                    "⚠️ <b>Vuoi riavviare tutti i 6 servizi Solana sulla VM?</b>\n"
                    "• memecoin-collector\n• paper-tick-logger\n• alpha-listener\n• alpha-paper\n• wave2-trader\n• paper-telegram",
                    reply_markup=RESTART_CONFIRM_MARKUP,
                )
            elif text in ("/statistiche", "statistiche", "/stats", "stats"):
                import wave2_ui
                st_txt, st_mk = wave2_ui.build_w2_stats_message()
                send_telegram(st_txt, reply_markup=st_mk)
            elif text in ("/backup", "backup"):
                import threading
                send_telegram("📦 Creazione backup di codici e database in corso...")
                threading.Thread(target=run_backup_task, kwargs={"is_auto": False}, daemon=True).start()
            elif text in ("/help", "help", "/aiuto", "aiuto"):
                help_msg = chr(10).join([
                    '<b>🌊 v4 — STRATEGIE IN USO</b>',
                    '──────────',
                    '<b>🛡️ Base comune (10€ fissi · Latenza 3s)</b>',
                    '• Round-trip anti-honeypot + conferma Jupiter sugli stop',
                    '• Capitale iniziale: 1000€/wallet (B6 size variabile)',
                    '',
                    '<b>💎 Breakout (30m · Age ≤ 8.5m · M/F OK · Liq $25k–$60k · AvgTx ≤ $300 · SL -25% · BE +50%→+5%)</b>',
                    '💎 <b>B1 [Core]</b> — N1 + filtri base',
                    '🛡️ <b>B2 [Clean]</b> — B1 + VL ≥ 1x · BuyR ≤ 85%',
                    '🦉 <b>B5 [Clean No-AM]</b> — B2 · stop 06–12 IT',
                    '⚖️ <b>B6 [VarSize]</b> — B2 · 5€ (06–12 IT) · 10€ (VL&lt;2x) · 15€ (VL≥2x)',
                    '🧪 <b>B5_REAL [Shadow]</b> — B5 · delayed quote ~2.7s + slippage cap +3.0%',
                    '',
                    '<b>🚀 Boost &amp; Combo (30m · SL -25% · BE +50%→+5%)</b>',
                    '🚀 <b>K1 [Boost Young]</b> — Boost ≤ 2m · M/F · Age ≤ 15m · Liq ≥ $20k · BR ≥ 55%',
                    '💥 <b>K2 [Combo DP+Boost]</b> — DP + Boost ≤ 3m · M/F · Liq ≥ $20k · BR ≥ 55%',
                    '🧭 <b>K2_CURVE120</b> — K2 + curve_duration_sec ≥ 120s (no fallback)',
                    '🛰️ <b>K2_REAL [Shadow]</b> — K2 · delayed quote ~2.7s + slippage cap +3.0%',
                    '',
                    '<b>🔥 Frenzy v4 (SL -20% · Liq ≥ $15k · Vol5 ≥ $15k · TX5 ≥ 150 · AvgTx $30–$120 · BR 55–75% · MC ≤ $100k · Px↑ · RC ≤ 15 strict · Veritas)</b>',
                    '🎯 <b>F2 [NoAge]</b> — Age ≤ 30m | 75% + 25% MB (TR -35%@+200%, 6h)',
                    '🔱 <b>F2_V4</b> — F2 · 100% TIME_15M (no MB) · 0 &lt; Imp &lt; 4% · NO SNOW_DNG ≤ 30m',
                    '',
                    '<b>🌅 Wake-Up (60m · 06–12 IT · Dormancy → Wake · SL -25% · TP 3x)</b>',
                    '🌅 <b>W1_WAKE</b> — Age 2h–12h · Liq $15k–$150k · quiet ≤18 tx · wake ≥35 tx · BuyR ≥ 58% · Imp ≤ 3% (Gate 30t)',
                    '',
                    '<b>🔥 Alpha (/alpha) · ❄️ Sn0wiper (/snow) · 🟣 Veritas (/veritas)</b>',
                    '🔥 <b>/alpha</b> — Riepilogo 4 wallet attivi (sub: arch · room · top)',
                    '❄️ <b>/snow</b> — PRO S 3.0 (S70_25 · S70_GH25_VL2 · T18_CONF) + tab Storico / Note / Archivio',
                    '🟣 <b>/veritas</b> — W_VERITAS_V3 (Gate 30t · Curve ≥ 90s · HM 55%@2x + TRAIL_30/6h) + tab Ultimi / Archivio',
                    '',
                    '📦 <i>Archivio Wave2: B3 · B4 · C1 · F1 · F3 · F4 · F5 · F6</i>',
                ])
                send_telegram(help_msg)
            elif text in ("/open", "open", "/allopen", "allopen"):
                import wave2_ui
                send_chat_action("typing")
                op_txt, op_mk = wave2_ui.build_w2_open_message()
                send_telegram(op_txt, reply_markup=op_mk)
            elif text in ("/target", "/targets", "target", "targets"):
                try:
                    import importlib, check_milestones as _cm
                    importlib.reload(_cm)
                    send_telegram(_cm.build_target_message())
                except Exception as _exc:
                    send_telegram(f"⚠️ Errore /target: {html.escape(str(_exc))}")
            elif text.startswith("/compare") or text == "compare":
                import wave2_ui
                cmp_txt, cmp_mk = wave2_ui.build_w2_compare_message()
                send_telegram(cmp_txt, reply_markup=cmp_mk)
            elif text in ("/mercato", "mercato", "/market", "market"):
                send_telegram(build_market_context_message())
            elif text.startswith("/coin") or text.startswith("coin ") or text == "coin" or text.startswith("/track"):
                parts = text.split(maxsplit=1)
                arg = parts[1].strip() if len(parts) > 1 else ""
                coin_msg = build_coin_track_message(pconn, arg.strip().rstrip(".…"))
                send_telegram(coin_msg, reply_markup=coin_refresh_markup(coin_msg))
            elif text in ("/smart", "smart"):
                send_telegram(build_smart_status_message())
            elif text in ("/snow", "snow", "/sn0w", "/sn0wiper") or text.startswith(("/snow ", "snow ")):
                import sys_commands
                parts = text.split(maxsplit=1)
                al = (parts[1].strip().lower() if len(parts) > 1 else "main")
                s_tab = "all" if al in ("all", "storico", "tot") else ("notes" if al in ("note", "notes", "tipo") else ("arch" if al in ("arch", "archivio") else "main"))
                s_txt, s_mk = sys_commands.build_snow_view(s_tab)
                send_telegram(s_txt, reply_markup=s_mk)
            elif text in ("/veritas", "veritas", "/ver") or text.startswith(("/veritas ", "veritas ")):
                import sys_commands
                parts = text.split(maxsplit=1)
                al = (parts[1].strip().lower() if len(parts) > 1 else "main")
                v_tab = "recent" if al in ("recent", "ultimi", "storico") else ("arch" if al in ("arch", "archivio") else "main")
                v_txt, v_mk = sys_commands.build_veritas_view(v_tab)
                send_telegram(v_txt, reply_markup=v_mk)
            elif text in ("/alpha", "alpha") or text.startswith(("/alpha ", "alpha ")):
                import sys_commands
                parts = text.split(maxsplit=1)
                arg = parts[1].strip() if len(parts) > 1 else ""
                al = arg.lower()
                if al in ("arch", "archivio", "archived"):
                    mode, clean_arg = "arch", ""
                elif al in ("trades", "trade", "wallet", "wallets", "alpha"):
                    mode, clean_arg = "trades", ""
                elif al in ("snow", "sn0wiper"):
                    mode, clean_arg = "snow", ""
                elif al in ("veritas", "ver"):
                    mode, clean_arg = "veritas", ""
                elif al in ("top", "caller", "callers", "classifica"):
                    mode, clean_arg = "top", ""
                elif al in ("room", "feed", "group") or al.isdigit():
                    mode, clean_arg = "group", (arg if al.isdigit() else "")
                elif al.startswith(("room ", "feed ", "group ")):
                    sub = arg.split(maxsplit=1)[1].strip()
                    if sub.lower() in ("top", "caller", "callers", "classifica"):
                        mode, clean_arg = "top", ""
                    else:
                        mode, clean_arg = "group", sub
                else:
                    mode, clean_arg = "main", ""
                a_txt, a_mk = sys_commands.build_alpha_view(mode, clean_arg)
                send_telegram(a_txt, reply_markup=a_mk)
            elif text in ("/daily", "daily") or text.startswith(("/daily ", "daily ")):
                import daily_report
                parts = text.split(maxsplit=1)
                arg = parts[1].strip() if len(parts) > 1 else ""
                d_txt, d_mk = daily_report.build_daily_view(arg)
                send_telegram(d_txt, reply_markup=d_mk)
            elif text == "/lat" or text.startswith("/lat ") or text == "/latency":
                import sys_commands
                send_telegram(sys_commands.build_latency_message())
            elif text in ("/disk", "disk", "/disco", "disco"):
                import sys_commands
                send_telegram(sys_commands.build_disk_message())
            elif text in ("/stato", "stato"):
                import sys_commands
                send_telegram(sys_commands.build_status_message())
            elif text in ("/health", "health", "/salute", "salute"):
                import sys_commands
                send_telegram(sys_commands.build_health_message())
            elif text in ("/logs", "logs", "/log", "log") or text.startswith(("/logs ", "logs ", "/log ", "log ")):
                import sys_commands
                parts = text.split(maxsplit=1)
                arg = parts[1].strip() if len(parts) > 1 else ""
                send_telegram(sys_commands.build_logs_message(arg))
            elif text in ("/schema", "schema") or text.startswith("/schema ") or text.startswith("schema "):
                import sys_commands
                raw_text = (msg.get("text") or "").strip()
                parts = raw_text.split(None, 1)
                arg = parts[1].strip() if len(parts) > 1 else ""
                send_telegram(sys_commands.build_schema_message(arg))
            elif text in ("/sql", "sql") or text.startswith(("/sql ", "/sql" + chr(10), "sql ", "sql" + chr(10))):
                import sys_commands
                raw_text = (msg.get("text") or "").strip()
                parts = raw_text.split(None, 1)
                arg = parts[1].strip() if len(parts) > 1 else ""
                send_telegram(sys_commands.build_sql_message(arg))
        except Exception as exc:
            log(f"[TG CMD ERROR] {exc}")
    maybe_run_daily_backup()
    return offset





ALPHA_PAPER_DB = "/home/azureuser/memecoin_bot/alpha_paper.db"


def _alpha_position_lines(tok_addr: str | None) -> list[str]:
    """/coin lines for the Sn0wiper/Veritas/Alpha paper positions on a mint (alpha_paper.db)."""
    if not tok_addr or not os.path.exists(ALPHA_PAPER_DB):
        return []
    try:
        conn = sqlite3.connect(f"file:{ALPHA_PAPER_DB}?mode=ro", uri=True, timeout=3)
        try:
            rows = conn.execute(
                "SELECT wallet, id, status, last_mult, peak_mult, exit_mult, exit_reason, pnl_eur "
                "FROM positions WHERE mint = ? ORDER BY id",
                (tok_addr,),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        log(f"[COIN] alpha_paper.db non leggibile: {exc}")
        return []
    out = []
    for wallet, pid, status, last_m, peak_m, exit_m, reason, pnl in rows:
        tag = html.escape(str(wallet).removeprefix("W_"))
        if status == "CLOSED" and pnl is not None:
            rsn = f" [{html.escape(str(reason))}]" if reason else ""
            out.append(f"❄️ <b>{tag} #{pid}</b>: <b>{float(pnl):+.2f}€</b> @ {float(exit_m or 0):.2f}x{rsn}")
        else:
            out.append(f"❄️ <b>{tag} #{pid}</b>: <b>OPEN</b> {float(last_m or 1):.2f}x (pk {float(peak_m or 1):.2f}x)")
    return out


def coin_refresh_markup(msg: str) -> dict | None:
    import re
    m = re.search(r"Mint:</b> <code>([A-Za-z0-9]+)</code>", msg)
    full_mint = m.group(1) if m else None
    if not m:
        m = re.search(r"TRACK COIN:</b> <code>([A-Za-z0-9]+)\.\.\.</code>", msg)
    if not m:
        return None
    prefix = m.group(1)[:12]
    row = [{"text": "🔄 Aggiorna", "callback_data": f"refresh_coin:{prefix}"}]
    if full_mint:
        row.append({"text": "🔎 DexScreener", "url": f"https://dexscreener.com/solana/{full_mint}"})
    return {"inline_keyboard": [row]}


def build_coin_track_message(pconn, query_arg: str = "") -> str:
    import html
    try:
        from zoneinfo import ZoneInfo
        tz_it = ZoneInfo("Europe/Rome")
    except Exception:
        tz_it = timezone.utc

    arg = (query_arg or "").strip()
    pos_v1 = None
    pos_v2 = None
    tok_addr = None

    try:
        if not arg:
            pos_v1 = pconn.execute(
                """
                SELECT id, token, status, entry_ts, exit_ts, entry_px, exit_px,
                       pnl_eur, pnl_pct, avg_trade, buy_ratio
                FROM positions
                ORDER BY id DESC
                LIMIT 1
                """
            ).fetchone()
        elif arg.lstrip("#").isdigit():
            pid = int(arg.lstrip("#"))
            pos_v1 = pconn.execute(
                """
                SELECT id, token, status, entry_ts, exit_ts, entry_px, exit_px,
                       pnl_eur, pnl_pct, avg_trade, buy_ratio
                FROM positions
                WHERE id = ?
                """,
                (pid,),
            ).fetchone()
        else:
            pos_v1 = pconn.execute(
                """
                SELECT id, token, status, entry_ts, exit_ts, entry_px, exit_px,
                       pnl_eur, pnl_pct, avg_trade, buy_ratio
                FROM positions
                WHERE token LIKE ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (arg + "%",),
            ).fetchone()
    except Exception as exc:
        return f"⚠️ Errore lettura posizioni: {html.escape(str(exc))}"

    if pos_v1:
        tok_addr = pos_v1[1]

    # Metadati + snapshot + contesto macro da memecoins.db
    tok_meta = None
    snaps = []
    macro_row = None
    try:
        mconn = sqlite3.connect(f"file:{SOURCE_DB}?mode=ro", uri=True, timeout=3)
        if not tok_addr and arg:
            trow = mconn.execute(
                """
                SELECT token_address
                FROM tokens
                WHERE token_address LIKE ? OR symbol LIKE ?
                ORDER BY rowid DESC
                LIMIT 1
                """,
                (arg + "%", arg),
            ).fetchone()
            if trow:
                tok_addr = trow[0]

        if not tok_addr and arg:
            for _wp in (w["db"] for w in WALLETS):
                if not os.path.exists(_wp):
                    continue
                try:
                    _wc = sqlite3.connect(f"file:{_wp}?mode=ro", uri=True, timeout=3)
                    _wr = _wc.execute(
                        "SELECT token FROM positions WHERE lower(token) LIKE lower(?) OR lower(symbol) = lower(?) ORDER BY id DESC LIMIT 1",
                        (arg + "%", arg),
                    ).fetchone()
                    _wc.close()
                    if _wr:
                        tok_addr = _wr[0]
                        break
                except Exception:
                    pass

        if not tok_addr and arg:
            _adb = "/home/azureuser/memecoin_bot/alpha_calls.db"
            if os.path.exists(_adb):
                try:
                    _ac = sqlite3.connect(f"file:{_adb}?mode=ro", uri=True, timeout=3)
                    _ar = _ac.execute(
                        "SELECT mint FROM calls WHERE lower(mint) LIKE lower(?) OR lower(symbol) = lower(?) ORDER BY id DESC LIMIT 1",
                        (arg + "%", arg),
                    ).fetchone()
                    _ac.close()
                    if _ar:
                        tok_addr = _ar[0]
                except Exception:
                    pass

        if not tok_addr:
            mconn.close()
            return f"🔍 Nessun token trovato per <code>{html.escape(arg)}</code>."

        tok_meta = mconn.execute(
            """
            SELECT symbol, name, source, rugcheck_score, mint_revoked, freeze_revoked,
                   top10_holders_pct, lp_locked_pct, risks_summary,
                   has_boost, boost_total_amount, latest_holder_count, dex_paid
            FROM tokens
            WHERE token_address = ?
            """,
            (tok_addr,),
        ).fetchone()

        snaps = mconn.execute(
            """
            SELECT collected_at_utc, price_usd, liquidity_usd, market_cap,
                   volume_m5, buys_m5, sells_m5, age_minutes, dex_id
            FROM snapshots
            WHERE token_address = ?
            ORDER BY collected_at_utc ASC
            """,
            (tok_addr,),
        ).fetchall()

        ref_ts_lookup = float(pos_v1[3]) if (pos_v1 and pos_v1[3]) else None
        if ref_ts_lookup is None and snaps:
            try:
                dt0 = datetime.fromisoformat(snaps[0][0])
                if dt0.tzinfo is None:
                    dt0 = dt0.replace(tzinfo=timezone.utc)
                ref_ts_lookup = dt0.timestamp()
            except Exception:
                ref_ts_lookup = None

        if ref_ts_lookup is not None:
            try:
                macro_row = mconn.execute(
                    """
                    SELECT btc_chg_1h, sol_usd, sol_chg_1h, sol_chg_24h, fng_value, fng_class,
                           ABS(ts_sec - ?) AS diff_s
                    FROM market_context
                    WHERE ABS(ts_sec - ?) <= 900
                    ORDER BY diff_s ASC
                    LIMIT 1
                    """,
                    (ref_ts_lookup, ref_ts_lookup),
                ).fetchone()
            except Exception:
                macro_row = None

        mconn.close()
    except Exception as exc:
        return f"⚠️ Errore lettura memecoins.db: {html.escape(str(exc))}"

    # Posizione V2 sullo stesso token (se presente)
    v2_path = "/home/azureuser/memecoin_bot/paper_trades_v2.db"
    if tok_addr and os.path.exists(v2_path):
        try:
            c2 = sqlite3.connect(f"file:{v2_path}?mode=ro", uri=True, timeout=3)
            pos_v2 = c2.execute(
                """
                SELECT id, status, entry_ts, exit_ts, pnl_eur, pnl_pct, be_armed, exit_reason
                FROM positions
                WHERE token = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (tok_addr,),
            ).fetchone()
            c2.close()
        except Exception:
            pos_v2 = None

    if not snaps:
        _adb = "/home/azureuser/memecoin_bot/alpha_calls.db"
        if tok_addr and os.path.exists(_adb):
            try:
                _ac = sqlite3.connect(f"file:{_adb}?mode=ro", uri=True, timeout=3)
                _ac.row_factory = sqlite3.Row
                _ar = _ac.execute(
                    "SELECT * FROM calls WHERE lower(mint) = lower(?) ORDER BY id DESC LIMIT 1",
                    (tok_addr,),
                ).fetchone()
                _ac.close()
                if _ar:
                    _sym = html.escape(str(_ar["symbol"] or tok_addr[:8]))
                    _dex = html.escape(str(_ar["dex"] or "-"))
                    _st = html.escape(str(_ar["status"] or "-"))
                    _caller = html.escape(str(_ar["sender_username"] or "-"))
                    _ico = "👑" if _ar["is_top_caller"] else "👤"
                    _fm = lambda v: f"{float(v):.2f}x" if v is not None else "-"
                    _pk_m = f"{int(round(float(_ar['peak_min'])))}m" if _ar["peak_min"] is not None else "-"
                    _rc_s = f"{float(_ar['rc_score']):.0f}" if _ar["rc_score"] is not None else "-"
                    _imp_s = f"{float(_ar['entry_price_impact']):.2f}%" if _ar["entry_price_impact"] is not None else "-"
                    _px_s = f"${float(_ar['entry_px_dex']):.7f}" if _ar["entry_px_dex"] is not None else "-"
                    _mc_s = f"${float(_ar['entry_mc']):,.0f}" if _ar["entry_mc"] is not None else "-"
                    _liq_s = f"${float(_ar['entry_liq']):,.0f}" if _ar["entry_liq"] is not None else "-"
                    _v5_s = f"${float(_ar['entry_vol5']):,.0f}" if _ar["entry_vol5"] is not None else "-"
                    _lines = [
                        f"📡 <b>ALPHA COIN: {_sym}</b> ({_dex} | {_st})",
                        f"<code>{_ar['mint']}</code>",
                        f"{_ico} Caller: <b>{_caller}</b>",
                        f"Entry: {_px_s} | MC: {_mc_s} | Liq: {_liq_s}",
                        f"Vol5: {_v5_s} | Impact: {_imp_s} | RC: {_rc_s}",
                        f"📈 Now: <b>{_fm(_ar['last_mult'])}</b> | Peak: <b>{_fm(_ar['peak_mult'])}</b> ({_pk_m})",
                        f"⏱ 5m: {_fm(_ar['m5_mult'])} | 15m: {_fm(_ar['m15_mult'])} | 30m: {_fm(_ar['m30_mult'])} | 1h: {_fm(_ar['m60_mult'])}",
                        f"⏱ 2h: {_fm(_ar['h2_mult'])} | 4h: {_fm(_ar['h4_mult'])} | 12h: {_fm(_ar['h12_mult'])} | 24h: {_fm(_ar['h24_mult'])}",
                        f'🔗 <a href="https://dexscreener.com/solana/{_ar["mint"]}">Grafico DexScreener</a>',
                    ]
                    if _ar["rc_risks"]:
                        _lines.insert(5, f"⚠️ Risks: {html.escape(str(_ar['rc_risks'])[:120])}")
                    return chr(10).join(_lines)
            except Exception:
                pass
        return f"📊 Nessuno snapshot in <code>memecoins.db</code> per <code>{tok_addr}</code>."

    pos_w2 = {}
    if tok_addr:
        for _wk, _wp in ((w["key"], w["db"]) for w in WALLETS):
            if not os.path.exists(_wp):
                continue
            try:
                _wc = sqlite3.connect(f"file:{_wp}?mode=ro", uri=True, timeout=3)
                _wc.row_factory = sqlite3.Row
                _wr = _wc.execute("SELECT * FROM positions WHERE token = ? ORDER BY id DESC LIMIT 1", (tok_addr,)).fetchone()
                _wc.close()
                if _wr:
                    pos_w2[_wk] = dict(_wr)
            except Exception:
                pass

    entry_ts = float(pos_v1[3]) if (pos_v1 and pos_v1[3]) else None
    entry_px = float(pos_v1[5]) if (pos_v1 and pos_v1[5]) else None
    if entry_ts is None and pos_w2:
        _wref = next(iter(pos_w2.values()))
        if _wref.get("entry_ts"):
            entry_ts = float(_wref["entry_ts"])
        if _wref.get("entry_px"):
            entry_px = float(_wref["entry_px"])

    parsed = []
    for ts_iso, px, liq, mc, vol5, b5, s5, age_m, dex_id in snaps:
        try:
            dt = datetime.fromisoformat(ts_iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ts_s = dt.timestamp()
        except Exception:
            continue
        if entry_ts is not None and ts_s < entry_ts - 5:
            continue
        parsed.append((
            ts_s, dt, float(px or 0.0), float(liq or 0.0), float(mc or 0.0),
            float(vol5 or 0.0), int(b5 or 0), int(s5 or 0),
            float(age_m) if age_m is not None else None, dex_id or ""
        ))

    if not parsed:
        for ts_iso, px, liq, mc, vol5, b5, s5, age_m, dex_id in snaps:
            try:
                dt = datetime.fromisoformat(ts_iso)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                parsed.append((
                    dt.timestamp(), dt, float(px or 0.0), float(liq or 0.0), float(mc or 0.0),
                    float(vol5 or 0.0), int(b5 or 0), int(s5 or 0),
                    float(age_m) if age_m is not None else None, dex_id or ""
                ))
            except Exception:
                continue

    used_ticks_fb = False
    if True:
        try:
            tdb = "/home/azureuser/memecoin_bot/wave2_ticks.db"
            if os.path.exists(tdb):
                tconn = sqlite3.connect(f"file:{tdb}?mode=ro", uri=True, timeout=3)
                trows = []
                if pos_v1:
                    trows = tconn.execute(
                        "SELECT ts_sec, price_usd, liq_usd, mc_usd, vol5_usd, buys5, sells5 FROM ticks WHERE pos_id = ? AND token = ? ORDER BY ts_sec ASC",
                        (pos_v1[0], tok_addr),
                    ).fetchall()
                if not trows:
                    trows = tconn.execute(
                        "SELECT ts_sec, price_usd, liq_usd, mc_usd, vol5_usd, buys5, sells5 FROM ticks WHERE token = ? ORDER BY ts_sec ASC",
                        (tok_addr,),
                    ).fetchall()
                tconn.close()
                if trows:
                    base_age = parsed[0][8] if parsed else None
                    base_dex = parsed[0][9] if parsed else ""
                    fb_parsed = []
                    for idx_t, tr in enumerate(trows):
                        ts_f, px_f, liq_f, mc_f, v5_f, b5_i, s5_i = tr
                        dt_f = datetime.fromtimestamp(float(ts_f), tz=timezone.utc)
                        fb_parsed.append((
                            float(ts_f), dt_f, float(px_f or 0.0), float(liq_f or 0.0),
                            float(mc_f or 0.0), float(v5_f or 0.0), int(b5_i or 0), int(s5_i or 0),
                            base_age if idx_t == 0 else None, base_dex
                        ))
                    merged = list(parsed) + list(fb_parsed)
                    merged.sort(key=lambda r: r[0])
                    dedup = []
                    for row in merged:
                        if dedup and abs(row[0] - dedup[-1][0]) < 5.0:
                            prev = dedup[-1]
                            age_m = prev[8] if prev[8] is not None else row[8]
                            dex_v = prev[9] or row[9]
                            dedup[-1] = (row[0], row[1], row[2], row[3], row[4] or prev[4], row[5] or prev[5], row[6] or prev[6], row[7] or prev[7], age_m, dex_v)
                        else:
                            dedup.append(row)
                    parsed = dedup
                    used_ticks_fb = True
        except Exception:
            pass

    if not parsed:
        return f"📊 Dati snapshot non leggibili per <code>{tok_addr}</code>."

    ref_ts = entry_ts if entry_ts is not None else parsed[0][0]
    ref_px = entry_px if (entry_px and entry_px > 0) else parsed[0][2]

    max_idx = max(range(len(parsed)), key=lambda i: parsed[i][2])
    max_row = parsed[max_idx]
    first_row = parsed[0]
    last_row = parsed[-1]

    max_pct = ((max_row[2] / ref_px) - 1.0) * 100.0 if ref_px > 0 else 0.0
    last_pct = ((last_row[2] / ref_px) - 1.0) * 100.0 if ref_px > 0 else 0.0
    last_age_m = max(0, int((time.time() - last_row[0]) // 60))

    # Selezione tappe chiave (max ~12 righe: start, ~10m, ~30m, picco, ultimo + intermedi)
    n = len(parsed)
    if n <= 12:
        idxs = list(range(n))
    else:
        t0, t1 = parsed[0][0], parsed[-1][0]
        span = t1 - t0
        must = {0, max_idx, n - 1}
        for tm in (10.0, 15.0, 30.0):
            if span >= tm * 60.0:
                must.add(min(range(n), key=lambda i: abs((parsed[i][0] - ref_ts) / 60.0 - tm)))
        if span > 0:
            for k in range(1, 9):
                target_ts = t0 + (span * k) / 9.0
                must.add(min(range(n), key=lambda i: abs(parsed[i][0] - target_ts)))
        else:
            step = max(1, (n - 1) // 8)
            for i in range(0, n, step):
                must.add(i)
        idxs = sorted(must)

    def fmt_k(val: float) -> str:
        if val >= 1_000_000:
            return f"{val/1_000_000:.2f}M"
        if val >= 1_000:
            return f"{val/1_000:.1f}k"
        return f"{val:.0f}"

    def fmt_ks(val: float) -> str:
        if val >= 1_000_000:
            return f"{val/1_000_000:.1f}M"
        if val >= 1_000:
            return f"{val/1_000:.0f}k"
        return f"{val:.0f}"

    symbol = html.escape(tok_meta[0]) if (tok_meta and tok_meta[0]) else ""
    name = html.escape(tok_meta[1]) if (tok_meta and tok_meta[1]) else ""
    source = html.escape(tok_meta[2]) if (tok_meta and tok_meta[2]) else "N/D"
    dex_id = html.escape(first_row[9]) if first_row[9] else "N/D"

    status_tag = " 💀 <b>RUG/DUMP</b>" if (last_pct <= -85.0 or last_row[3] < 3000) else ""
    title_sym = f"<b>{symbol}</b>" if symbol else f"<code>{tok_addr[:10]}...</code>"
    name_part = f" — {name}" if name else ""

    lines = [
        f"📈 <b>TRACK COIN:</b> {title_sym}{name_part}{status_tag}",
        f"🔑 <b>Mint:</b> <code>{tok_addr}</code>",
        f"🏷️ DEX: <code>{dex_id}</code> | Src: <code>{source}</code> | Age@entry: <b>{first_row[8]:.1f}m</b>"
        if first_row[8] is not None
        else f"🏷️ DEX: <code>{dex_id}</code> | Src: <code>{source}</code>",
    ]

    # Sezione Trade V1 / V2 (dedup pconn=wave2_w1.db alias storico di B1/W1)
    _w1_ref = pos_w2.get('B1') or pos_w2.get('W1')
    _dup_v1_w1 = bool(
        pos_v1 and _w1_ref
        and int(pos_v1[0]) == int(_w1_ref.get('id') or -1)
        and abs(float(pos_v1[3] or 0) - float(_w1_ref.get('entry_ts') or 0)) < 5.0
    )
    if pos_v1 and not _dup_v1_w1:
        pid, _t, st, e_ts, _x_ts, _epx, _xpx, pnl_eur, pnl_pct, avg_tr, buy_r = pos_v1
        e_str = datetime.fromtimestamp(float(e_ts), tz=timezone.utc).astimezone(tz_it).strftime("%d/%m %H:%M")
        if st == "CLOSED" and pnl_eur is not None:
            v1_res = f"<b>{pnl_eur:+.2f}€ ({pnl_pct:+.1f}%)</b>"
        else:
            v1_res = f"<b>{st}</b>"
        extra_in = []
        if avg_tr is not None:
            extra_in.append(f"AvgTx ${avg_tr:.0f}")
        if buy_r is not None:
            extra_in.append(f"BuyR {buy_r*100:.0f}%")
        extra_str = f" | {' | '.join(extra_in)}" if extra_in else ""
        lines.append(f"🤖 <b>V1 #{pid}</b> ({e_str}): {v1_res}{extra_str}")

    if pos_v2:
        pid2, st2, _e2, _x2, pnl2, pct2, be2, rsn2 = pos_v2
        if st2 == "CLOSED" and pnl2 is not None:
            rsn_txt = f" [{html.escape(str(rsn2))}]" if rsn2 else ""
            lines.append(f"🧪 <b>V2 #{pid2}</b>: <b>{pnl2:+.2f}€ ({pct2:+.1f}%)</b>{rsn_txt} | BE={be2}")
        else:
            lines.append(f"🧪 <b>V2 #{pid2}</b>: <b>{st2}</b> | BE={be2}")

    if pos_w2:
        _w_icons = {w["key"]: w["icon"] for w in WALLETS}
        _first_w = True
        for _wk in (w["key"] for w in WALLETS):
            _wp_row = pos_w2.get(_wk)
            if not _wp_row:
                continue
            _pid = _wp_row.get("id")
            _st = str(_wp_row.get("status") or "OPEN")
            _sz = _wp_row.get("size_eur")
            _sz_txt = f" ({float(_sz):.0f}€)" if _sz is not None else ""
            _pnl = _wp_row.get("pnl_eur") if _wp_row.get("pnl_eur") is not None else _wp_row.get("realized_pnl_eur")
            _pct = _wp_row.get("pnl_pct")
            _rsn = _wp_row.get("exit_reason")
            if _st == "CLOSED" and _pnl is not None:
                _pct_s = f" ({float(_pct):+.1f}%)" if _pct is not None else ""
                _rsn_s = f" [{html.escape(str(_rsn))}]" if _rsn else ""
                _res = f"<b>{float(_pnl):+.2f}€{_pct_s}</b>{_rsn_s}"
            else:
                _res = f"<b>{html.escape(_st)}</b>{_sz_txt}"
            _e_part = ""
            if _first_w and _wp_row.get("entry_ts"):
                _e_dt = datetime.fromtimestamp(float(_wp_row["entry_ts"]), tz=timezone.utc).astimezone(tz_it).strftime("%d/%m %H:%M")
                _e_part = f" ({_e_dt})"
            _extra_w = []
            if _first_w:
                if _wp_row.get("avg_trade") is not None:
                    _extra_w.append(f"AvgTx ${float(_wp_row['avg_trade']):.0f}")
                if _wp_row.get("buy_ratio") is not None:
                    _extra_w.append(f"BuyR {float(_wp_row['buy_ratio'])*100:.0f}%")
            _ex_s = f" | {' | '.join(_extra_w)}" if _extra_w else ""
            lines.append(f"{_w_icons.get(_wk, '')} <b>{_wk} #{_pid}</b>{_e_part}: {_res}{_ex_s}")
            _first_w = False

    lines.extend(_alpha_position_lines(tok_addr))

    if not pos_w2 or not any(pos_w2.values()):
        _skip_diag = _diagnose_wave2_skip(tok_addr, SOURCE_DB)
        if _skip_diag:
            lines.append(_skip_diag)

    # Sezione Sicurezza & Token Meta
    if tok_meta:
        (
            _sym, _nm, _src, rc_score, mint_rev, frz_rev,
            top10, lp_lock, risks, has_boost, boost_amt, holders, dex_paid
        ) = tok_meta
        rc_txt = f"{rc_score}" if rc_score is not None else "N/D"
        t10_txt = f"{top10:.1f}%" if top10 is not None else "N/D"
        lp_txt = f"{lp_lock:.0f}%" if lp_lock is not None else "N/D"
        h_txt = ("1000+" if holders >= 1000 else f"{holders}") if holders is not None else "N/D"
        dp_txt = "Sì" if dex_paid else "No"
        b_txt = f"Sì (${boost_amt:.0f})" if has_boost else "No"
        m_txt = "✅" if mint_rev == 1 else ("❌" if mint_rev == 0 else "?")
        f_txt = "✅" if frz_rev == 1 else ("❌" if frz_rev == 0 else "?")
        lines.append(
            f"🛡️ RC: <b>{rc_txt}</b> | Top10: <b>{t10_txt}</b> | LP: <b>{lp_txt}</b> | M/F: {m_txt}/{f_txt}"
        )
        lines.append(
            f"👥 Holders: <b>{h_txt}</b> | DexPaid: <b>{dp_txt}</b> | Boost: <b>{b_txt}</b>"
        )
        if risks:
            lines.append(f"⚠️ Risks: <code>{html.escape(str(risks)[:140])}</code>")

    # Contesto macro all'ingresso
    if macro_row:
        b1h, s_px, s1h, s24h, fng_v, fng_c, _diff = macro_row
        lines.append(
            f"🌍 Macro@entry: SOL <b>${s_px:.2f}</b> ({s1h:+.2f}% 1h) | BTC {b1h:+.2f}% 1h | F&amp;G <b>{fng_v}</b> ({html.escape(str(fng_c or ''))})"
        )

    # Metriche prezzo & MC
    max_it = max_row[1].astimezone(tz_it).strftime("%H:%M")
    max_m = (max_row[0] - ref_ts) / 60.0
    last_m = (last_row[0] - ref_ts) / 60.0
    lines.append(
        f"🏔️ Picco: <b>{max_pct:+.1f}%</b> (+{max_m:.0f}m alle {max_it}) | MC <b>${fmt_k(max_row[4])}</b>"
    )
    lines.append(
        f"📍 Ultimo: <b>{last_pct:+.1f}%</b> (+{last_m:.0f}m, {last_age_m}m fa) | Liq <b>${fmt_k(last_row[3])}</b> | MC <b>${fmt_k(last_row[4])}</b>"
    )

    filt_idxs = [i for i in idxs if ((parsed[i][0] - ref_ts) / 60.0) >= -30.0]
    if not filt_idxs:
        filt_idxs = list(idxs)

    disp_rows = []
    last_sig = None
    last_min = None
    for i in filt_idxs:
        ts_s, _dt, px, liq, _mc, v5, b5, s5, _am, _dx = parsed[i]
        m = (ts_s - ref_ts) / 60.0
        pct = ((px / ref_px) - 1.0) * 100.0 if ref_px > 0 else 0.0
        tx_cnt = b5 + s5
        avg_t = (v5 / tx_cnt) if tx_cnt > 0 else 0.0
        sig = (round(pct), fmt_ks(liq), fmt_ks(v5), b5, s5)
        m_key = int(round(m))
        is_peak = (i == max_idx)
        row_txt = f"{m:>3.0f}m{'*' if is_peak else ' '}{pct:>+6.0f}% {fmt_ks(liq):>5} {fmt_ks(v5):>5} {avg_t:>4.0f} {b5}/{s5}"

        if not is_peak and sig == last_sig:
            continue
        if last_min is not None and m_key == last_min:
            if is_peak:
                disp_rows[-1] = row_txt
                last_sig = sig
            continue
        disp_rows.append(row_txt)
        last_sig = sig
        last_min = m_key

    table_lines = ["Min   vsEnt   Liq  Vol5 $/tx  B/S", *disp_rows]

    lines.append("<pre>" + "\n".join(table_lines) + "</pre>")
    src_lbl = "Snapshot + Tick" if used_ticks_fb else "Snapshot"
    if tok_addr:
        lines.append(f"🕵️ {html.escape(format_smart_dev_line(tok_addr))}")
    lines.append(f"🗄️ {src_lbl}: <b>{len(parsed)}</b> (*=picco) | 🕒 <i>{datetime.now(tz_it).strftime('%H:%M:%S')}</i>")
    return "\n".join(lines)


def build_market_context_message() -> str:
    try:
        from zoneinfo import ZoneInfo
        tz_it = ZoneInfo("Europe/Rome")
    except Exception:
        tz_it = None

    hist_rows = []
    grad_1h = None
    grad_24h = None

    try:
        conn = sqlite3.connect(f"file:{SOURCE_DB}?mode=ro", uri=True, timeout=3)
        latest = conn.execute(
            """
            SELECT ts_sec, ts_utc,
                   btc_usd, btc_chg_15m, btc_chg_1h, btc_chg_24h,
                   sol_usd, sol_chg_15m, sol_chg_1h, sol_chg_24h,
                   fng_value, fng_class
            FROM market_context
            ORDER BY ts_sec DESC
            LIMIT 1
            """
        ).fetchone()
        total_rows = conn.execute("SELECT COUNT(*) FROM market_context").fetchone()[0]

        if latest:
            now_ts = float(latest[0])
            for lbl, sec in [("-1h ", 3600), ("-4h ", 14400), ("-12h", 43200), ("-24h", 86400)]:
                target = now_ts - sec
                row = conn.execute(
                    """
                    SELECT ts_sec, btc_usd, sol_usd
                    FROM market_context
                    WHERE ABS(ts_sec - ?) <= 1800
                    ORDER BY ABS(ts_sec - ?) ASC
                    LIMIT 1
                    """,
                    (target, target),
                ).fetchone()
                if row:
                    hist_rows.append((lbl, row[0], row[1], row[2]))

        try:
            grad_1h = conn.execute(
                """
                SELECT COUNT(*) FROM tokens
                WHERE source = 'pumpfun_grad'
                  AND julianday(first_seen_utc) >= julianday('now', '-1 hour')
                """
            ).fetchone()[0]
            grad_24h = conn.execute(
                """
                SELECT COUNT(*) FROM tokens
                WHERE source = 'pumpfun_grad'
                  AND julianday(first_seen_utc) >= julianday('now', '-24 hours')
                """
            ).fetchone()[0]
        except Exception:
            grad_1h = None
            grad_24h = None

        conn.close()
    except Exception as exc:
        return f"⚠️ Tabella <code>market_context</code> non disponibile ({html.escape(str(exc))})."

    if not latest:
        return "📊 Nessun dato ancora salvato in <code>market_context</code>."

    (
        ts_sec, _ts_utc,
        btc_px, btc_15m, btc_1h, btc_24h,
        sol_px, sol_15m, sol_1h, sol_24h,
        fng_val, fng_cls,
    ) = latest

    dt = datetime.fromtimestamp(float(ts_sec), tz=timezone.utc)
    ts_str = dt.astimezone(tz_it).strftime("%d/%m %H:%M") if tz_it else dt.strftime("%d/%m %H:%M UTC")
    age_min = max(0, int((time.time() - float(ts_sec)) // 60))

    def dot(v):
        if v is None:
            return "⚪"
        return "🟢" if v >= 0 else "🔴"

    def fpct(v):
        return f"{v:+.2f}%" if v is not None else "N/D"

    def fng_icon(v):
        if v is None:
            return "⚪"
        if v <= 25:
            return "🥶"
        if v <= 45:
            return "😟"
        if v <= 55:
            return "😐"
        if v <= 75:
            return "😏"
        return "🤑"

    lines = [
        f"🌍 <b>CONTESTO MERCATO</b> ({ts_str} | {age_min}m fa)",
        "",
        f"₿ <b>BTC:</b> <b>${btc_px:,.2f}</b>",
        f"   {dot(btc_15m)} 15m: <code>{fpct(btc_15m)}</code> | {dot(btc_1h)} 1h: <code>{fpct(btc_1h)}</code> | {dot(btc_24h)} 24h: <code>{fpct(btc_24h)}</code>",
        "",
        f"◎ <b>SOL:</b> <b>${sol_px:,.2f}</b>",
        f"   {dot(sol_15m)} 15m: <code>{fpct(sol_15m)}</code> | {dot(sol_1h)} 1h: <code>{fpct(sol_1h)}</code> | {dot(sol_24h)} 24h: <code>{fpct(sol_24h)}</code>",
    ]

    rel_1h = (sol_1h - btc_1h) if (sol_1h is not None and btc_1h is not None) else None
    rel_24h = (sol_24h - btc_24h) if (sol_24h is not None and btc_24h is not None) else None
    if rel_1h is not None or rel_24h is not None:
        lines.append("")
        lines.append(
            f"⚖️ <b>SOL vs BTC:</b> {dot(rel_1h)} 1h <code>{fpct(rel_1h)}</code> | {dot(rel_24h)} 24h <code>{fpct(rel_24h)}</code>"
        )

    lines.append("")
    fng_cls_s = html.escape(str(fng_cls)) if fng_cls else "N/D"
    lines.append(
        f"{fng_icon(fng_val)} <b>Fear &amp; Greed:</b> <b>{fng_val if fng_val is not None else 'N/D'}</b> ({fng_cls_s})"
    )

    if grad_1h is not None and grad_24h is not None:
        avg_h = grad_24h / 24.0
        g_diff = ((grad_1h - avg_h) / avg_h * 100.0) if avg_h > 0 else 0.0
        g_trend = "📈" if g_diff >= 10 else ("📉" if g_diff <= -10 else "➡️")
        g_icon = "🔥" if (avg_h > 0 and grad_1h >= avg_h * 1.2) else ("❄️" if (avg_h > 0 and grad_1h <= avg_h * 0.6) else "⚡")
        lines.append("")
        lines.append(
            f"{g_icon} <b>Pump.fun grad:</b> <b>{grad_1h}/h</b> {g_trend} <code>{g_diff:+.0f}%</code> (media 24h: {avg_h:.1f}/h · tot {grad_24h})"
        )

    if hist_rows:
        lines.append("")
        lines.append("🕒 <b>Storico (variazione a ora):</b>")
        for lbl, _rts, r_btc, r_sol in hist_rows:
            s_chg = ((sol_px - r_sol) / r_sol * 100.0) if (r_sol and sol_px) else 0.0
            b_chg = ((btc_px - r_btc) / r_btc * 100.0) if (r_btc and btc_px) else 0.0
            lines.append(
                f"• <code>{lbl}</code> | SOL <b>${r_sol:.2f}</b> (<code>{s_chg:+.1f}%</code>) | BTC ${r_btc:,.0f} (<code>{b_chg:+.1f}%</code>)"
            )

    lines.append("")
    lines.append(f"🗄️ Rilevazioni salvate: <b>{total_rows}</b>")
    return chr(10).join(lines)


def maybe_send_daily_summary(pconn: sqlite3.Connection, last_day_sent: str) -> str:
    today_utc = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d")
    if today_utc == last_day_sent:
        return last_day_sent

    # Calcola statistiche del giorno UTC appena concluso
    prev_ts_end = datetime.strptime(today_utc, "%Y-%m-%d").replace(tzinfo=LOCAL_TZ).timestamp()
    prev_ts_start = prev_ts_end - 86400
    rows = pconn.execute(
        "SELECT pnl_eur FROM positions WHERE status='CLOSED' AND exit_ts >= ? AND exit_ts < ?",
        (prev_ts_start, prev_ts_end),
    ).fetchall()
    n = len(rows)
    pnl_day = sum(float(r[0]) for r in rows) if n else 0.0
    wr = (sum(1 for r in rows if float(r[0]) > 0) / n * 100.0) if n else 0.0
    cash = get_cash(pconn)
    locked = float(pconn.execute("SELECT COALESCE(SUM(size_eur), 0) FROM positions WHERE status='OPEN'").fetchone()[0])
    eq = cash + locked
    tot_pnl = eq - (INITIAL_BUDGET_EUR + get_total_refills(pconn))

    send_telegram(
        f"📊 <b>RIEPILOGO GIORNALIERO [N1T]</b>\n"
        f"Trade chiusi (ieri): <b>{n}</b> (WR {wr:.1f}%)\n"
        f"PnL giornata: <b>{pnl_day:+.2f}€</b>\n"
        f"Equity attuale: <b>{eq:.2f}€</b> ({tot_pnl:+.2f}€ tot)\n"
        f"Cassa libera: {cash:.2f}€"
    )
    return today_utc


def main() -> None:
    schema = detect_schema(SOURCE_DB)
    pconn = init_paper_db(PAPER_DB)
    start_ts = time.time()
    last_day_sent = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d")
    tg_offset = init_tg_offset()
    collector_alerted = False
    cash = get_cash(pconn)

    log(f"Paper Trader N1T avviato | schema={schema}")
    send_telegram(
        f"🤖 <b>Paper Trader [V1 N1T base] avviato</b>\n"
        f"Taglia: {TRADE_SIZE_EUR:.0f}€ fissi | Hold: {HOLD_SECONDS // 60}m | Fee: {FIXED_FEE_EUR:.2f}€"
        + _labeled_footer(pconn, "🤖 <b>V1 [N1T base]</b>")
        + _v2_stats_footer()
    )

    while True:
        try:
            # Polling Telegram spostato nel servizio dedicato paper-telegram.service
            now_ts = time.time()
            by_token = fetch_recent_snapshots(SOURCE_DB, schema)

            # 1. Chiudi posizioni scadute (30m)
            close_due_positions(pconn, by_token, now_ts)

            # 2. Cerca nuovi segnali N1T
            seen = {r[0] for r in pconn.execute("SELECT token FROM positions").fetchall()}
            for token, series in by_token.items():
                if token in seen:
                    continue
                ok, info = check_n1_signal(series, start_ts, now_ts)
                if not ok:
                    continue

                cash = get_cash(pconn)
                if cash < TRADE_SIZE_EUR:
                    pconn.execute(
                        "INSERT INTO positions(token, status, exec_mode, entry_ts, exit_due_ts, size_eur, entry_px, liq_usd, avg_trade, buy_ratio) "
                        "VALUES (?, 'SKIPPED', 'NO_CASH', ?, ?, ?, ?, ?, ?, ?)",
                        (token, now_ts, now_ts, TRADE_SIZE_EUR, info["px"], info["liq"], info["avg_trade"], info["buy_ratio"]),
                    )
                    pconn.commit()
                    seen.add(token)
                    log(f"SKIP {token[:8]} | cassa insufficiente ({cash:.2f}€)")
                    continue

                usdc_in_raw = int(round(TRADE_SIZE_EUR * EUR_USD * 1_000_000))
                q = jupiter_quote(USDC_MINT, token, usdc_in_raw)
                if q:
                    exec_mode = "JUPITER"
                    tok_raw = int(q["outAmount"])
                else:
                    exec_mode = "SIM_6%"
                    tok_raw = 0

                cash -= TRADE_SIZE_EUR
                exit_due = now_ts + HOLD_SECONDS
                cur_ins = pconn.execute(
                    "INSERT INTO positions(token, status, exec_mode, entry_ts, exit_due_ts, size_eur, entry_px, token_amount_raw, liq_usd, avg_trade, buy_ratio) "
                    "VALUES (?, 'OPEN', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (token, exec_mode, now_ts, exit_due, TRADE_SIZE_EUR, info["px"], tok_raw, info["liq"], info["avg_trade"], info["buy_ratio"]),
                )
                new_pid = cur_ins.lastrowid
                set_cash(pconn, cash)  # commits the position and the cash together
                seen.add(token)

                n_open = pconn.execute("SELECT COUNT(*) FROM positions WHERE status='OPEN'").fetchone()[0]
                log(f"OPEN #{new_pid} {token[:8]} | {exec_mode} | liq={info['liq']:.0f}$ avgTrd={info['avg_trade']:.0f}$ buy={info['buy_ratio']*100:.0f}% | open={n_open}")
                send_telegram(
                    f"🚀 <b>INGRESSO [V1 N1T base] #{new_pid}</b>\n"
                    f"Token: <code>{token[:8]}...</code> ({exec_mode})\n"
                    f"Taglia: {TRADE_SIZE_EUR:.0f}€ | Uscita: tra {HOLD_SECONDS // 60}m\n"
                    f"Liq: ${info['liq']:,.0f} | AvgTrd: ${info['avg_trade']:.0f} | Buy: {info['buy_ratio']*100:.0f}%\n"
                    f"🔗 <a href=\"https://dexscreener.com/solana/{token}\">Grafico DexScreener</a>"
                    + format_stats_footer(pconn)
                )

            # 3. Riepilogo giornaliero a mezzanotte UTC
            last_day_sent = maybe_send_daily_summary(pconn, last_day_sent)

        except Exception as exc:
            log(f"[LOOP ERROR] {exc}")

        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
