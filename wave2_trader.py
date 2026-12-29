from __future__ import annotations

import contextlib
import errno
import fcntl
import html
import json
import os
import random
import shutil
import signal
import sqlite3
import sys
import threading
import time
import traceback
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import paper_trader as pt
import http_client
from wallets_config import WALLETS

NL = chr(10)
BASE_DIR = "/home/azureuser/memecoin_bot"
SRC_DB = os.path.join(BASE_DIR, "memecoins.db")
LAT_DB = os.path.join(BASE_DIR, "wave2_latency.db")
ALPHA_CALLS_DB = os.path.join(BASE_DIR, "alpha_calls.db")
EXCLUDED_MEME_SOURCES = frozenset(("gecko_fallback_pumpswap", "gecko_fallback_polluted"))
LOCK_PATH = os.environ.get("WAVE2_LOCK_PATH", os.path.join(BASE_DIR, "wave2_trader.lock"))
EUR_USD = float(os.environ.get("EUR_USD", str(pt.EUR_USD)))
START_CAPITAL = 1000.0

HOLD_SECONDS_BREAKOUT = 30 * 60
HOLD_SECONDS_FRENZY = 15 * 60
HOLD_SECONDS_WAKE = 60 * 60
HOLD_SECONDS_MOONBAG = 6 * 3600

SL_PCT_BREAKOUT = -25.0
BE_ARM_MULT_BREAKOUT = 1.50
BE_FLOOR_MULT_BREAKOUT = 1.05

SL_PCT_WAKE = -25.0
TP_MULT_WAKE = 3.0
TP_PCT_WAKE = 200.0
WAKE_EXCLUDED_SOURCES = ("gecko_fallback_pumpswap", "gecko_fallback_polluted")

SL_PCT_FRENZY = -20.0
TRAIL_ARM_MULT_FRENZY = 1.35
TRAIL_DD_PCT_FRENZY = -25.0
MOONBAG_TRAIL_ARM_MULT = 3.0
MOONBAG_TRAIL_DD_PCT = -35.0

POLL_SECONDS = 2.0
SIGNAL_INTERVAL = 2.0
DEX_PRICE_INTERVAL = 2.0
VM_CHECK_INTERVAL = 300.0
VM_ALERT_COOLDOWN = 6 * 3600.0
VM_THRESHOLD_PCT = 85.0
DAILY_LOSS_LIMIT = -35.0
COOLDOWN_SECONDS = 2 * 3600.0
MAX_ROUNDTRIP_LOSS = 0.18
CLOSE_RETRY_BASE_SEC = 5.0
CLOSE_RETRY_MAX_BACKOFF_SEC = 30.0
CLOSE_TRANSIENT_MAX_SEC = 300.0
CLOSE_NOROUTE_CONFIRM_ATTEMPTS = 2
CLOSE_NOROUTE_MAX_SEC = 120.0
ROME_TZ = ZoneInfo("Europe/Rome")

SHADOW_FEE_BASE_SOL = 0.0015
SHADOW_FEE_STRESS_SOL = 0.0030 + 0.002039  # 0.005039 SOL (priority+Jito + ATA rent)

_PENDING_CLOSES: list[dict] = []
_CLOSE_RETRY_STATE: dict[tuple[str, int], dict] = {}
_DEX_STATUS_CACHE: dict[str, tuple[float, tuple[str, float, float]]] = {}
_PEAK_PX: dict[tuple[str, int], float] = {}
_PENDING_CONFIRM: dict[str, dict] = {}
_SHADOW_LOCK = threading.Lock()
_PENDING_SHADOW_KEYS: set[tuple[str, str]] = set()
_ACTIVE_SHADOW_BATCHES: dict[tuple[str, int], dict] = {}
_SHADOW_RESULTS: list[dict] = []
_NM_DEDUP: dict[tuple[str, str, str], float] = {}
_WALLET_STEP_ERR_TS: dict[tuple[str, str], float] = {}
WALLET_STEP_ERR_COOLDOWN_SEC = 60.0
WAKE_OUTSIDE_TTL_SEC = 24 * 3600.0
_WAKE_OUTSIDE_SEEN: dict[str, float] = {}
_TOK_DEC_CACHE: dict[str, int] = {}
# getTokenSupply endpoints, tried in order (SOLANA_RPC_URL, if set, first)
RPC_URLS = list(dict.fromkeys(u for u in (
    os.environ.get("SOLANA_RPC_URL", "").strip(),
    "https://api.mainnet-beta.solana.com",
    "https://solana-rpc.publicnode.com",
) if u))
MARKET_WINDOW_SEC = 4 * 3600
SIGNAL_FALLBACK_SCAN_SEC = 30.0
CB_SHADOW_INTERVAL_SEC = 60.0
# Snapshots of the last MARKET_WINDOW_SEC by token, extended incrementally by id (snapshots is append-only).
_MD_SNAPS: dict[str, list[dict]] = {}
_MD_LAST_SNAP_ID = 0
_MD_LAST_TOK_SEEN = ""
_MD_CACHED_RESULT: tuple[dict[str, list[dict]], dict[str, dict], int, float] | None = None
_SRC_CONN: sqlite3.Connection | None = None
_SRC_CONN_PATH: str | None = None
_SRC_CONN_INODE: int | None = None
_NM_CONN: sqlite3.Connection | None = None
_NM_CONN_PATH: str | None = None
_CB_SHADOW_CACHE: dict[str, tuple[str, int, int, float]] = {}
TICKS_DB = os.path.join(BASE_DIR, "wave2_ticks.db")
_STOP_EVENT = threading.Event()
_W_ICONS = {w["key"]: w["icon"] for w in WALLETS}
_W_MAP = {w["key"]: w for w in WALLETS}
_SEP = "──────────"


def _send_unified_open(addr: str, sym: str, sig: dict, last: dict, opened: list[dict]) -> None:
    if not opened:
        return
    tok_lbl = html.escape(str(sym or addr[:8]))
    w_parts = [
        f"{_W_ICONS.get(x['wk'], '')} {x['wk']} #{x['id']}: {x['sz']:.0f}€"
        + (f" (delay slip {x['shadow_slip_pct']:+.2f}%)" if x.get("shadow_slip_pct") is not None else "")
        for x in opened
    ]
    cats = {_W_MAP.get(x["wk"], {}).get("category") for x in opened}
    is_brk_like = cats.issubset({"BREAKOUT", "CONFIRM", "BOOST"})
    if cats == {"WAKE"}:
        cat_lbl = "WAKE"
        hold_m = int(HOLD_SECONDS_WAKE // 60)
    else:
        cat_lbl = "BOOST" if cats == {"BOOST"} else ("CONFIRM" if cats == {"CONFIRM"} else ("BREAKOUT" if is_brk_like else "FRENZY"))
        hold_m = int((HOLD_SECONDS_BREAKOUT if is_brk_like else HOLD_SECONDS_FRENZY) // 60)
    lines = [
        f"🚀 <b>INGRESSO [🌊 v4 · {cat_lbl}]</b>",
        f"Token: <b>{tok_lbl}</b> (JUPITER)",
        f"<code>{addr}</code>",
        *w_parts,
        f"Uscita: tra {hold_m}m | Liq: ${sig['liq']:,.0f} | AvgTrd: ${sig['avg_trade']:,.0f} | Buy: {sig['buy_ratio']*100:.0f}%",
        f'🔗 <a href="https://dexscreener.com/solana/{addr}">Grafico DexScreener</a>',
    ]
    entry_mk = {"inline_keyboard": [[{"text": "⏳ Open", "callback_data": "send_open"}]]}
    pt.send_telegram(NL.join(lines), reply_markup=entry_mk)


def _flush_unified_closes(conns: dict[str, sqlite3.Connection], now_ts: float) -> None:
    if not _PENDING_CLOSES:
        return
    by_tok: dict[str, list[dict]] = {}
    for item in _PENDING_CLOSES:
        by_tok.setdefault(item["token"], []).append(item)
    _PENDING_CLOSES.clear()

    for addr, items in by_tok.items():
        avg_pnl = sum(x["pnl_eur"] for x in items) / len(items)
        em_hdr = "🟢" if avg_pnl > 0 else "🔴"
        reason = html.escape(str(items[0]["reason"]))
        sym = html.escape(str(items[0]["sym"] or addr[:8]))
        lines = [
            f"{em_hdr} <b>USCITA {reason} [🌊 v4]</b>",
            f"Token: <b>{sym}</b> (JUPITER)",
            f"<code>{addr}</code>",
        ]
        _ticks_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wave2_ticks.db")
        _item_stats = []
        try:
            _tconn = sqlite3.connect(f"file:{_ticks_path}?mode=ro", uri=True, timeout=3)
        except Exception:
            _tconn = None

        for x in items:
            _sline = None
            if _tconn is not None:
                try:
                    _pr = conns[x["wk"]].execute(
                        "SELECT entry_ts, COALESCE(exit_ts, ?), entry_px FROM positions WHERE id=?",
                        (now_ts, x["id"]),
                    ).fetchone()
                    if _pr and _pr[2] and _pr[2] > 0:
                        _e_ts, _x_ts, _e_px = float(_pr[0]), float(_pr[1]), float(_pr[2])
                        _tr = _tconn.execute(
                            "SELECT MAX(price_usd), MIN(price_usd), AVG(price_usd) "
                            "FROM ticks WHERE token=? AND ts_sec>=? AND ts_sec<=? AND price_usd>0 AND COALESCE(is_outlier,0)=0",
                            (addr, _e_ts - 2.0, _x_ts + 2.0),
                        ).fetchone()
                        if _tr and _tr[0] is not None:
                            _max_p = (_tr[0] / _e_px - 1.0) * 100.0
                            _min_p = (_tr[1] / _e_px - 1.0) * 100.0
                            _avg_p = (_tr[2] / _e_px - 1.0) * 100.0
                            _pk_r = _tconn.execute(
                                "SELECT ts_sec FROM ticks WHERE token=? AND ts_sec>=? AND ts_sec<=? AND price_usd>0 AND COALESCE(is_outlier,0)=0 "
                                "ORDER BY price_usd DESC, ts_sec ASC LIMIT 1",
                                (addr, _e_ts - 2.0, _x_ts + 2.0),
                            ).fetchone()
                            _pk_tag = ""
                            if _pk_r and _pk_r[0] is not None:
                                _pk_m = max(0, int(round((float(_pk_r[0]) - _e_ts) / 60.0)))
                                _pk_tag = f" ({_pk_m}m)"
                            _sline = (
                                f"📊 Picco: <b>{_max_p:+.1f}%</b>{_pk_tag} | "
                                f"Min: <b>{_min_p:+.1f}%</b> | "
                                f"Media: <b>{_avg_p:+.1f}%</b>"
                            )
                except Exception:
                    _sline = None
            _item_stats.append(_sline)

        if _tconn is not None:
            try:
                _tconn.close()
            except Exception:
                pass

        _valid_stats = [s for s in _item_stats if s]
        _single_shared_stat = len(_valid_stats) > 0 and len(set(_valid_stats)) == 1

        for x, _sline in zip(items, _item_stats):
            ico = _W_ICONS.get(x["wk"], "")
            tag = ""
            if _W_MAP.get(x["wk"], {}).get("moonbag"):
                r_sc = conns[x["wk"]].execute(
                    "SELECT t1_done FROM positions WHERE id=?", (x["id"],)
                ).fetchone()
                if r_sc and r_sc[0]:
                    tag = " [MB75]"
            lines.append(
                f"{ico} <b>{x['wk']}</b> #{x['id']} ({x['sz']:.0f}€): "
                f"<b>{x['pnl_eur']:+.2f}€</b> ({x['pnl_pct']:+.1f}%) | Incasso: {x['out']:.2f}€{tag}"
            )
            if _sline and not _single_shared_stat:
                lines.append(_sline)
        if _single_shared_stat:
            lines.append(_valid_stats[0])
        lines.append(f'🔗 <a href="https://dexscreener.com/solana/{addr}">Grafico DexScreener</a>')
        _btn_lbl = str(items[0]["sym"] or addr[:8])[:20]
        close_mk = {"inline_keyboard": [[{"text": f"📈 {_btn_lbl}", "callback_data": f"coin:{addr}"}]]}
        pt.send_telegram(NL.join(lines), reply_markup=close_mk)


def tg_send(msg: str) -> None:
    pt.send_telegram(html.escape(msg))


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[WAVE3 {ts}] {msg}", flush=True)


_LOG_THROTTLE: dict[str, float] = {}


def log_throttled(key: str, msg: str, every_sec: float = 60.0) -> None:
    """log() at most once per every_sec for the same key (for errors repeating every cycle)."""
    now = time.time()
    if now - _LOG_THROTTLE.get(key, 0.0) >= every_sec:
        _LOG_THROTTLE[key] = now
        log(msg)


def init_wallet_db(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=15)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS positions ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "token TEXT NOT NULL,"
        "symbol TEXT DEFAULT '',"
        "status TEXT NOT NULL,"
        "entry_ts REAL NOT NULL,"
        "exit_due_ts REAL NOT NULL,"
        "exit_ts REAL,"
        "size_eur REAL NOT NULL,"
        "entry_px REAL NOT NULL,"
        "exit_px REAL,"
        "token_amount_raw INTEGER DEFAULT 0,"
        "rem_token_raw INTEGER DEFAULT 0,"
        "realized_eur REAL DEFAULT 0.0,"
        "t1_done INTEGER DEFAULT 0,"
        "t2_done INTEGER DEFAULT 0,"
        "out_eur REAL,"
        "pnl_eur REAL,"
        "pnl_pct REAL,"
        "liq_usd REAL,"
        "vol5_usd REAL,"
        "avg_trade REAL,"
        "buy_ratio REAL,"
        "age_min REAL,"
        "entry_impact_pct REAL,"
        "grads_1h INTEGER DEFAULT 0,"
        "avg_vol5_1h REAL DEFAULT 0.0,"
        "exit_reason TEXT DEFAULT '')"
    )
    pcols = {r[1] for r in conn.execute("PRAGMA table_info(positions)").fetchall()}
    for col, col_type in (
        ("jup_rt_spread_pct", "REAL"),
        ("tok_dec", "INTEGER"),
        ("peak_px", "REAL"),
        ("shadow_slip_pct", "REAL"),
        ("shadow_fee_base_eur", "REAL"),
        ("shadow_fee_stress_eur", "REAL"),
    ):
        if col not in pcols:
            conn.execute(f"ALTER TABLE positions ADD COLUMN {col} {col_type}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pos_token ON positions(token)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pos_status_exit ON positions(status, exit_ts)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS circuit_breaker_events ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, reason TEXT, day_pnl REAL)"
    )
    if conn.execute("SELECT 1 FROM state WHERE key='cash_eur'").fetchone() is None:
        conn.execute("INSERT INTO state(key, value) VALUES('cash_eur', ?)", (f"{START_CAPITAL:.6f}",))
    conn.commit()
    return conn


def _get_nm_conn() -> sqlite3.Connection:
    global _NM_CONN, _NM_CONN_PATH
    if _NM_CONN is not None and _NM_CONN_PATH == TICKS_DB:
        return _NM_CONN
    if _NM_CONN is not None:
        try:
            _NM_CONN.close()
        except Exception:
            pass
        _NM_CONN = None
        _NM_CONN_PATH = None
    tconn = sqlite3.connect(TICKS_DB, timeout=2.0)
    tconn.execute("PRAGMA journal_mode=WAL")
    tconn.execute(
        "CREATE TABLE IF NOT EXISTS near_miss ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, ts_sec REAL NOT NULL, ts_utc TEXT NOT NULL, "
        "source TEXT NOT NULL, engine TEXT NOT NULL, block_reason TEXT NOT NULL, "
        "token TEXT NOT NULL, symbol TEXT DEFAULT '', entry_px REAL, liq_usd REAL, "
        "vol5_usd REAL, avg_trade REAL, buy_ratio REAL, age_min REAL, grads_1h INTEGER, "
        "jup_impact_pct REAL, jup_rt_spread_pct REAL)"
    )
    tconn.commit()
    _NM_CONN = tconn
    _NM_CONN_PATH = TICKS_DB
    return tconn


def _close_aux_conns() -> None:
    global _SRC_CONN, _SRC_CONN_PATH, _SRC_CONN_INODE, _NM_CONN, _NM_CONN_PATH
    for ref_name in ("src", "nm"):
        c = _SRC_CONN if ref_name == "src" else _NM_CONN
        if c is not None:
            try:
                c.close()
            except Exception:
                pass
    _SRC_CONN = None
    _SRC_CONN_PATH = None
    _SRC_CONN_INODE = None
    _NM_CONN = None
    _NM_CONN_PATH = None


def _record_near_miss(
    engine: str,
    block_reason: str,
    token: str,
    symbol: str,
    now_ts: float,
    entry_px: float | None = None,
    liq_usd: float | None = None,
    vol5_usd: float | None = None,
    avg_trade: float | None = None,
    buy_ratio: float | None = None,
    age_min: float | None = None,
    grads_1h: int | None = None,
    jup_impact_pct: float | None = None,
    jup_rt_spread_pct: float | None = None,
) -> None:
    dkey = (engine, block_reason, token)
    if (now_ts - _NM_DEDUP.get(dkey, 0.0)) < 1800.0:
        return
    if len(_NM_DEDUP) > 1000:
        for k in [k for k, ts in _NM_DEDUP.items() if now_ts - ts >= 1800.0]:
            _NM_DEDUP.pop(k, None)
    global _NM_CONN, _NM_CONN_PATH
    try:
        tconn = _get_nm_conn()
        ts_utc = datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat()
        tconn.execute(
            "INSERT INTO near_miss(ts_sec,ts_utc,source,engine,block_reason,token,symbol,"
            "entry_px,liq_usd,vol5_usd,avg_trade,buy_ratio,age_min,grads_1h,jup_impact_pct,jup_rt_spread_pct) "
            "VALUES(?,?,'WAVE3',?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                now_ts, ts_utc, engine, block_reason, token, str(symbol or "")[:24],
                entry_px, liq_usd, vol5_usd, avg_trade, buy_ratio, age_min,
                grads_1h, jup_impact_pct, jup_rt_spread_pct,
            ),
        )
        tconn.commit()
        _NM_DEDUP[dkey] = now_ts
    except Exception as exc:
        if _NM_CONN is not None:
            try:
                _NM_CONN.close()
            except Exception:
                pass
            _NM_CONN = None
            _NM_CONN_PATH = None
        log_throttled("near_miss_db", f"near_miss non salvato ({engine} {block_reason} {token}): {exc}")


def init_latency_db(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=15, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS latency_logs ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "ts REAL NOT NULL,"
        "wallet TEXT NOT NULL,"
        "pos_id INTEGER NOT NULL,"
        "token TEXT NOT NULL,"
        "side TEXT NOT NULL,"
        "size_eur REAL,"
        "q0_out_raw INTEGER,"
        "q0_impact_pct REAL,"
        "q3_out_raw INTEGER,"
        "q3_impact_pct REAL,"
        "slippage_3s_pct REAL)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_lat_ts ON latency_logs(ts)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_lat_wallet_pos ON latency_logs(wallet, pos_id)")
    conn.commit()
    return conn


LAT_LOCK = threading.Lock()


def schedule_latency_check(
    lat_conn: sqlite3.Connection,
    wallet_key: str,
    pos_id: int,
    token: str,
    side: str,
    size_eur: float,
    in_mint: str,
    out_mint: str,
    amount_raw: int,
    q0_out_raw: int,
    q0_impact: float,
    also: list[tuple[str, int]] | tuple = (),
) -> None:
    """Re-quote after ~3s and log the slippage; `also` lists sibling (wallet, pos_id) rows sharing the quote."""
    def _worker() -> None:
        try:
            time.sleep(2.0)
            q3 = pt.jupiter_quote(in_mint, out_mint, amount_raw, use_cache=False)
            q3_out = int(q3.get("outAmount", 0)) if q3 else 0
            q3_imp = _parse_impact(q3) if q3 else None
            slip = ((q0_out_raw - q3_out) / q0_out_raw) * 100.0 if (q0_out_raw > 0 and q3_out > 0) else None
            ts = time.time()
            with LAT_LOCK:
                lat_conn.executemany(
                    "INSERT INTO latency_logs(ts,wallet,pos_id,token,side,size_eur,q0_out_raw,q0_impact_pct,q3_out_raw,q3_impact_pct,slippage_3s_pct) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    [
                        (ts, wk_, pid_, token, side, size_eur, q0_out_raw, q0_impact, q3_out, q3_imp, slip)
                        for wk_, pid_ in ((wallet_key, pos_id), *also)
                    ],
                )
                lat_conn.commit()
        except Exception as e:
            log(f"latency_check err ({wallet_key} {side}): {e}")

    threading.Thread(target=_worker, daemon=True).start()


def _parse_impact(q: dict | None) -> float:
    if not q:
        return 0.0
    try:
        return float(q.get("priceImpactPct") or 0.0) * 100.0
    except Exception:
        return 0.0


def get_cash(conn: sqlite3.Connection) -> float:
    row = conn.execute("SELECT value FROM state WHERE key='cash_eur'").fetchone()
    return float(row[0]) if row else START_CAPITAL


def set_cash(conn: sqlite3.Connection, val: float, commit: bool = True) -> None:
    conn.execute("INSERT OR REPLACE INTO state(key, value) VALUES('cash_eur', ?)", (f"{val:.6f}",))
    if commit:
        conn.commit()


@contextlib.contextmanager
def _wallet_tx(conn: sqlite3.Connection):
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        if conn.in_transaction:
            conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise


def _fetch_token_decimals(mint: str) -> int | None:
    """SPL decimals of a mint via RPC getTokenSupply (cached per mint; None if unknown)."""
    dec = _TOK_DEC_CACHE.get(mint)
    if dec is not None:
        return dec
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getTokenSupply", "params": [mint]}).encode()
    dec = None
    for idx, url in enumerate(RPC_URLS, 1):
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        try:
            with http_client.open_url(req, timeout=5) as resp:
                dec = int(json.loads(resp.read().decode("utf-8"))["result"]["value"]["decimals"])
            break
        except Exception as e:
            log(f"getTokenSupply err {mint} (RPC {idx}/{len(RPC_URLS)}): {e}")
    if dec is None:
        return None
    if len(_TOK_DEC_CACHE) > 5000:
        _TOK_DEC_CACHE.clear()
    _TOK_DEC_CACHE[mint] = dec
    return dec


def _position_decimals(conn: sqlite3.Connection, pos_id: int, token: str) -> int:
    """Token decimals stored on the position; resolves and stores them when tok_dec is NULL."""
    row = conn.execute("SELECT tok_dec FROM positions WHERE id=?", (pos_id,)).fetchone()
    if row and row[0] is not None:
        return int(row[0])
    dec = _fetch_token_decimals(token)
    if dec is None:
        log(f"#{pos_id} {token}: decimals unknown, assuming 6")
        return 6
    conn.execute("UPDATE positions SET tok_dec=? WHERE id=?", (dec, pos_id))
    conn.commit()
    return dec


def _persist_peak(conn: sqlite3.Connection, pos_id: int, peak_px: float) -> None:
    """Store an armed BE/trailing peak so it survives restarts (see _load_peaks)."""
    conn.execute("UPDATE positions SET peak_px=? WHERE id=? AND status='OPEN'", (peak_px, pos_id))
    conn.commit()


def _load_peaks(conns: dict[str, sqlite3.Connection]) -> None:
    for wk, c in conns.items():
        for pos_id, peak in c.execute(
            "SELECT id, peak_px FROM positions WHERE status='OPEN' AND peak_px IS NOT NULL"
        ).fetchall():
            _PEAK_PX[(wk, int(pos_id))] = float(peak)


def _acquire_instance_lock(lock_path: str | None = None):
    path = lock_path or LOCK_PATH
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            existing_pid = ""
            try:
                existing_pid = os.read(fd, 64).decode("utf-8", errors="ignore").strip()
            except Exception:
                pass
            os.close(fd)
            log(f"Altra istanza wave2_trader gia attiva (lock={path}, pid={existing_pid or '?'}). Esco.")
            return None
        os.close(fd)
        raise
    lock_f = os.fdopen(fd, "r+", encoding="utf-8")
    lock_f.seek(0)
    lock_f.truncate()
    lock_f.write(f"{os.getpid()}\n")
    lock_f.flush()
    return lock_f


def _release_instance_lock(lock_f) -> None:
    if lock_f is None:
        return
    try:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        lock_f.close()
    except Exception:
        pass


def _open_position_atomic(
    conn: sqlite3.Connection,
    addr: str,
    sym: str,
    now_ts: float,
    exit_due_ts: float,
    sz: float,
    entry_px_jup: float,
    tok_raw: int,
    liq: float,
    vol5: float,
    avg_trade: float,
    buy_ratio: float,
    age: float | None,
    imp: float,
    grads_1h: int,
    avg_vol5_1h: float,
    rt_spread_pct: float | None = None,
    tok_dec: int | None = None,
    shadow_slip_pct: float | None = None,
    shadow_fee_base_eur: float | None = None,
    shadow_fee_stress_eur: float | None = None,
) -> int | None:
    if sz <= 0 or tok_raw <= 0:
        return None
    with _wallet_tx(conn):
        if conn.execute("SELECT 1 FROM positions WHERE token=? LIMIT 1", (addr,)).fetchone():
            conn.rollback()
            return None
        cash = get_cash(conn)
        if cash < sz:
            conn.rollback()
            return None
        cur = conn.execute(
            "INSERT INTO positions(token,symbol,status,entry_ts,exit_due_ts,size_eur,entry_px,"
            "token_amount_raw,rem_token_raw,liq_usd,vol5_usd,avg_trade,buy_ratio,age_min,"
            "entry_impact_pct,grads_1h,avg_vol5_1h,jup_rt_spread_pct,tok_dec,"
            "shadow_slip_pct,shadow_fee_base_eur,shadow_fee_stress_eur) "
            "VALUES(?,?,'OPEN',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                addr, sym, now_ts, exit_due_ts, sz, entry_px_jup,
                tok_raw, tok_raw, liq, vol5, avg_trade,
                buy_ratio, age, imp, grads_1h, avg_vol5_1h, rt_spread_pct, tok_dec,
                shadow_slip_pct, shadow_fee_base_eur, shadow_fee_stress_eur,
            ),
        )
        if cur.rowcount != 1 or not cur.lastrowid:
            conn.rollback()
            return None
        pos_id = int(cur.lastrowid)
        set_cash(conn, cash - sz, commit=False)
    return pos_id


def _apply_moonbag_75(
    conn: sqlite3.Connection,
    pos_id: int,
    sell_raw: int,
    got_eur: float,
    new_exit_due_ts: float,
) -> bool:
    """Moonbag (F2/F3/F4/F6): vende 75% della posizione e lascia il 25% fino a 6h."""
    if sell_raw <= 0 or got_eur < 0:
        return False
    with _wallet_tx(conn):
        cur = conn.execute(
            "UPDATE positions SET rem_token_raw = rem_token_raw - ?, "
            "realized_eur = COALESCE(realized_eur, 0.0) + ?, t1_done = 1, exit_due_ts = ?, peak_px = NULL "
            "WHERE id = ? AND status = 'OPEN' AND COALESCE(t1_done, 0) = 0 AND rem_token_raw >= ?",
            (sell_raw, got_eur, new_exit_due_ts, pos_id, sell_raw),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return False
        set_cash(conn, get_cash(conn) + got_eur, commit=False)
    return True


def _get_cycle_sell_quote(
    token: str,
    amount_raw: int,
    cycle_sell_quotes: dict | None = None,
    **quote_kwargs,
) -> tuple[dict | None, str, str]:
    """Sell quote toward USDC cached only for the current 2s loop cycle by (token, amount_raw).
    Caches errors/None too so sibling wallets stay aligned and don't hammer Jupiter on 429s."""
    key = (token, int(amount_raw))
    if cycle_sell_quotes is not None and key in cycle_sell_quotes:
        return cycle_sell_quotes[key]
    res = pt.jupiter_quote_ex(token, pt.USDC_MINT, int(amount_raw), use_cache=False, **quote_kwargs)
    if cycle_sell_quotes is not None:
        cycle_sell_quotes[key] = res
    return res


def _try_moonbag_75(
    wcfg: dict,
    conn: sqlite3.Connection,
    lat_conn: sqlite3.Connection,
    row: tuple,
    now_ts: float,
    trigger_reason: str,
    cycle_sell_quotes: dict | None = None,
) -> bool:
    """Se la posizione moonbag e' in profitto, incassa 75% ed estende 25% a 6h. Ritorna True se gestito."""
    pos_id, token, sym, size_eur, entry_px, rem_raw, realized_eur = row
    rem_int = int(rem_raw or 0)
    sell_raw = int(rem_int * 0.75)
    if sell_raw <= 0 or entry_px <= 0:
        return False
    rkey = (wcfg["key"], pos_id)
    q, err_kind, err_detail = _get_cycle_sell_quote(token, sell_raw, cycle_sell_quotes)
    if not q or int(q.get("outAmount", 0)) <= 0:
        rstate = _CLOSE_RETRY_STATE.get(rkey)
        if err_kind == "transient" and (rstate is None or now_ts - rstate["first_fail_ts"] < CLOSE_TRANSIENT_MAX_SEC):
            # Jupiter hiccup: retry the moonbag (same trigger) instead of selling 100% right after.
            # Past CLOSE_TRANSIENT_MAX_SEC the caller's close_full_position takes over (DEXFB/RUG fallbacks).
            if rstate is None:
                rstate = {"first_fail_ts": now_ts, "attempts": 0, "next_retry_ts": 0.0, "reason": trigger_reason, "alerted": False}
                _CLOSE_RETRY_STATE[rkey] = rstate
            rstate["attempts"] += 1
            delay = _close_retry_delay(rstate["attempts"])
            rstate["next_retry_ts"] = now_ts + delay
            log(f"{wcfg['key']} MOONBAG_DEFER ({trigger_reason}) #{pos_id} {sym} err={err_kind}({err_detail}) att={rstate['attempts']} retry={delay:.1f}s")
            return True
        log(f"{wcfg['key']} MOONBAG_SKIP ({trigger_reason}) #{pos_id} {sym} quote_empty err={err_kind}")
        return False
    out_raw = int(q["outAmount"])
    dec = _position_decimals(conn, pos_id, token)
    jup_px = (out_raw / 1e6) / (sell_raw / (10 ** dec))
    if jup_px <= entry_px:
        log(f"{wcfg['key']} MOONBAG_SKIP ({trigger_reason}) #{pos_id} {sym} jup_px<=entry ({jup_px:.8f}<={entry_px:.8f})")
        return False
    got_eur = (out_raw / 1e6) / EUR_USD
    pr = conn.execute("SELECT entry_ts FROM positions WHERE id=?", (pos_id,)).fetchone()
    entry_ts = float(pr[0]) if pr else now_ts
    new_due = entry_ts + HOLD_SECONDS_MOONBAG
    if _apply_moonbag_75(conn, pos_id, sell_raw, got_eur, new_due):
        # A close that was deferring must not liquidate the 25% left in the moonbag;
        # mb_trail starts from a fresh peak (peak_px is cleared in the DB too).
        _CLOSE_RETRY_STATE.pop(rkey, None)
        _PEAK_PX.pop(rkey, None)
        schedule_latency_check(
            lat_conn, wcfg["key"], pos_id, token, "MB75", size_eur * 0.75,
            token, pt.USDC_MINT, sell_raw, out_raw, _parse_impact(q),
        )
        chg = ((jup_px / entry_px) - 1.0) * 100.0
        wk_ico = _W_ICONS.get(wcfg["key"], "🌙")
        mb_mode = "TRAIL -35%@+200% (6h)" if wcfg.get("mb_trail") else "libero fino a 6h"
        log(f"{wcfg['key']} MOONBAG_75 ({trigger_reason}) #{pos_id} {sym} +{got_eur:.2f}e ({chg:+.1f}%) | 25% {mb_mode}")
        pt.send_telegram(NL.join([
            f"{wk_ico} <b>MOONBAG 75% ({html.escape(trigger_reason)}) [🌊 v4]</b>",
            f"Token: <b>{html.escape(str(sym or token[:8]))}</b> (JUPITER)",
            f"<code>{token}</code>",
            f"{wk_ico} <b>{wcfg['key']}</b> #{pos_id}: incassato 75% = <b>{got_eur:.2f}€</b> ({chg:+.1f}%) | 25% {mb_mode}",
        ]))
        return True
    return False


def wallet_closed_summary(
    conn: sqlite3.Connection, since_ts: float | None = None
) -> tuple[int, float, float, int]:
    if since_ts is not None:
        rows = conn.execute(
            "SELECT pnl_eur, pnl_pct FROM positions "
            "WHERE status='CLOSED' AND pnl_eur IS NOT NULL AND exit_ts >= ?",
            (since_ts,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT pnl_eur, pnl_pct FROM positions WHERE status='CLOSED' AND pnl_eur IS NOT NULL"
        ).fetchall()
    n = len(rows)
    if n == 0:
        return 0, 0.0, 0.0, 0
    pnl = sum(r[0] for r in rows)
    wr = 100.0 * sum(1 for r in rows if r[0] > 0) / n
    rugs = sum(1 for r in rows if (r[1] or 0.0) <= -95.0)
    return n, pnl, wr, rugs


def _ensure_cb_events_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS circuit_breaker_events ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, reason TEXT, day_pnl REAL)"
    )
    conn.commit()


def check_circuit_breaker(conn: sqlite3.Connection, now_ts: float) -> tuple[bool, str]:
    now_rome = datetime.fromtimestamp(now_ts, tz=ROME_TZ)
    midnight_rome = now_rome.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    day_pnl = conn.execute(
        "SELECT COALESCE(SUM(pnl_eur), 0.0) FROM positions WHERE status='CLOSED' AND exit_ts >= ?",
        (midnight_rome,),
    ).fetchone()[0]
    if day_pnl <= DAILY_LOSS_LIMIT:
        return True, f"DAILY_STOP ({day_pnl:+.2f}e <= {DAILY_LOSS_LIMIT:.0f}e)"

    last3 = conn.execute(
        "SELECT exit_ts, pnl_eur, pnl_pct FROM positions WHERE status='CLOSED' AND pnl_eur IS NOT NULL ORDER BY exit_ts DESC LIMIT 3"
    ).fetchall()
    if len(last3) >= 2:
        if (last3[0][2] or 0.0) <= -95.0 and (last3[1][2] or 0.0) <= -95.0:
            rem = COOLDOWN_SECONDS - (now_ts - (last3[0][0] or 0.0))
            if rem > 0:
                return True, f"COOLDOWN_2RUG ({int(rem/60)}m)"
    if len(last3) >= 3:
        if last3[0][1] <= 0 and last3[1][1] <= 0 and last3[2][1] <= 0:
            rem = COOLDOWN_SECONDS - (now_ts - (last3[0][0] or 0.0))
            if rem > 0:
                return True, f"COOLDOWN_3LOSS ({int(rem/60)}m)"
    return False, ""


def record_circuit_breaker_shadow(
    conn: sqlite3.Connection, now_ts: float, ensure_table: bool = True
) -> tuple[bool, str]:
    if ensure_table:
        _ensure_cb_events_table(conn)
    triggered, reason = check_circuit_breaker(conn, now_ts)
    if not triggered:
        return False, ""
    day_start = datetime.fromtimestamp(now_ts, tz=ROME_TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    day_pnl = float(
        conn.execute("SELECT COALESCE(SUM(pnl_eur), 0.0) FROM positions WHERE status='CLOSED' AND exit_ts >= ?", (day_start,)).fetchone()[0]
    )
    code = reason.split(" ")[0]
    last_row = conn.execute("SELECT ts, reason FROM circuit_breaker_events ORDER BY id DESC LIMIT 1").fetchone()
    if not last_row or last_row[1] != code or (now_ts - float(last_row[0] or 0.0)) >= 900.0:
        conn.execute(
            "INSERT INTO circuit_breaker_events(ts, reason, day_pnl) VALUES(?, ?, ?)",
            (now_ts, code, day_pnl),
        )
        conn.commit()
    return False, reason


def _maybe_record_cb_shadow(wk: str, conn: sqlite3.Connection, now_ts: float) -> tuple[bool, str]:
    day_str = datetime.fromtimestamp(now_ts, tz=ROME_TZ).strftime("%Y-%m-%d")
    cnt_row = conn.execute(
        "SELECT COUNT(*), COALESCE(MAX(id), 0) FROM positions WHERE status='CLOSED'"
    ).fetchone()
    closed_cnt, max_closed_id = int(cnt_row[0]), int(cnt_row[1])
    prev = _CB_SHADOW_CACHE.get(wk)
    if (
        prev is not None
        and prev[0] == day_str
        and prev[1] == closed_cnt
        and prev[2] == max_closed_id
        and (now_ts - prev[3]) < CB_SHADOW_INTERVAL_SEC
    ):
        return False, ""
    _CB_SHADOW_CACHE[wk] = (day_str, closed_cnt, max_closed_id, now_ts)
    return record_circuit_breaker_shadow(conn, now_ts, ensure_table=False)


def _get_src_conn() -> sqlite3.Connection:
    global _SRC_CONN, _SRC_CONN_PATH, _SRC_CONN_INODE
    cur_inode = os.stat(SRC_DB).st_ino if os.path.exists(SRC_DB) else None
    if (
        _SRC_CONN is not None
        and _SRC_CONN_PATH == SRC_DB
        and cur_inode is not None
        and cur_inode == _SRC_CONN_INODE
    ):
        return _SRC_CONN
    if _SRC_CONN is not None:
        try:
            _SRC_CONN.close()
        except Exception:
            pass
        _SRC_CONN = None
    conn = sqlite3.connect(f"file:{SRC_DB}?mode=ro", uri=True, timeout=8)
    conn.execute("PRAGMA query_only = ON;")
    _SRC_CONN = conn
    _SRC_CONN_PATH = SRC_DB
    _SRC_CONN_INODE = cur_inode
    return conn


def market_data_changed() -> bool:
    """Fast index-only check for new snapshots or token updates in memecoins.db."""
    if _MD_CACHED_RESULT is None:
        return True
    conn = _get_src_conn()
    max_id = int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM snapshots").fetchone()[0] or 0)
    max_tok_seen = str(conn.execute("SELECT COALESCE(MAX(last_seen_utc), '') FROM tokens").fetchone()[0] or "")
    return (max_id != _MD_LAST_SNAP_ID) or (max_tok_seen != _MD_LAST_TOK_SEEN)


def fetch_market_data(now_ts: float) -> tuple[dict[str, list[dict]], dict[str, dict], int, float]:
    global _MD_LAST_SNAP_ID, _MD_LAST_TOK_SEEN, _MD_CACHED_RESULT
    conn = _get_src_conn()
    cutoff_ts = now_ts - MARKET_WINDOW_SEC
    cutoff_iso = datetime.fromtimestamp(cutoff_ts, tz=timezone.utc).isoformat()
    snap_cols = (
        "SELECT id, token_address, collected_at_utc, dex_id, price_usd, liquidity_usd, market_cap, "
        "volume_m5, buys_m5, sells_m5, age_minutes FROM snapshots "
    )
    max_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM snapshots").fetchone()[0]
    if max_id < _MD_LAST_SNAP_ID:
        # memecoins.db was replaced (e.g. restored): start over
        _MD_SNAPS.clear()
        _MD_LAST_SNAP_ID = 0
    if _MD_LAST_SNAP_ID:
        snaps = conn.execute(snap_cols + "WHERE id > ? ORDER BY id ASC", (_MD_LAST_SNAP_ID,)).fetchall()
    else:
        # ORDER BY collected_at_utc uses idx_snap_collected_at (avoids full SCAN snapshots),
        # then sort by id ASC in Python for identical deterministic ordering on ties.
        snaps = conn.execute(snap_cols + "WHERE collected_at_utc >= ? ORDER BY collected_at_utc ASC", (cutoff_iso,)).fetchall()
        snaps.sort(key=lambda r: r[0])

    by_token = _MD_SNAPS
    for sid, addr, ts_raw, dex_id, px, liq, mc, vol5, b5, s5, age in snaps:
        _MD_LAST_SNAP_ID = sid
        if not addr or px is None or px <= 0:
            continue
        bf = float(b5 or 0.0)
        sf = float(s5 or 0.0)
        by_token.setdefault(str(addr), []).append({
            "ts": pt.parse_ts(ts_raw),
            "dex": str(dex_id or "").lower(),
            "px": float(px),
            "liq": float(liq or 0.0),
            "mc": float(mc or 0.0),
            "vol5": float(vol5 or 0.0),
            "buys5": bf,
            "txns5": bf + sf,
            "age": float(age) if age is not None else None,
        })
    for addr in list(by_token):
        series = by_token[addr]
        if series[0]["ts"] < cutoff_ts:
            series = [x for x in series if x["ts"] >= cutoff_ts]
            if series:
                by_token[addr] = series
            else:
                del by_token[addr]

    tok_cols = {r[1] for r in conn.execute("PRAGMA table_info(tokens)").fetchall()}
    curve_sel = "curve_duration_sec" if "curve_duration_sec" in tok_cols else "NULL AS curve_duration_sec"
    tok_rows = conn.execute(
        f"SELECT token_address, symbol, first_seen_utc, source, rugcheck_score, mint_revoked, freeze_revoked, risks_summary, dex_paid, first_dex_paid_utc, has_boost, first_boost_utc, top10_clean_pct, insider_pct, {curve_sel} "
        "FROM tokens WHERE last_seen_utc >= ?",
        (cutoff_iso,),
    ).fetchall()
    _MD_LAST_TOK_SEEN = str(conn.execute("SELECT COALESCE(MAX(last_seen_utc), '') FROM tokens").fetchone()[0] or "")

    meta: dict[str, dict] = {}
    one_h_ago = now_ts - 3600.0
    grad_addrs = []
    for addr, sym, fseen, src, rc, mr, fr, risks, dp, dp_utc, hb, fb_utc, t10c, ins, curve_dur in tok_rows:
        f_ts = pt.parse_ts(fseen)
        meta[str(addr)] = {
            "symbol": str(sym or addr[:6]),
            "source": str(src or ""),
            "rc": rc,
            "mint_revoked": mr,
            "freeze_revoked": fr,
            "risks": str(risks or "").lower(),
            "dex_paid": bool(dp),
            "first_dex_paid_utc": dp_utc,
            "has_boost": bool(hb),
            "first_boost_utc": fb_utc,
            "top10_clean_pct": t10c,
            "insider_pct": ins,
            "curve_duration_sec": float(curve_dur) if curve_dur is not None else None,
        }
        if src == "pumpfun_grad" and f_ts >= one_h_ago:
            grad_addrs.append(str(addr))

    grad_vols = [by_token[a][0]["vol5"] for a in grad_addrs if a in by_token and by_token[a]]
    avg_vol5_1h = (sum(grad_vols) / len(grad_vols)) if grad_vols else 0.0
    _MD_CACHED_RESULT = (by_token, meta, len(grad_addrs), avg_vol5_1h)
    return _MD_CACHED_RESULT


def fetch_dex_prices(tokens: list[str]) -> dict[str, float]:
    out: dict[str, float] = {}
    if not tokens:
        return out
    for i in range(0, len(tokens), 25):
        batch = ",".join(tokens[i:i + 25])
        url = f"https://api.dexscreener.com/latest/dex/tokens/{batch}"
        req = urllib.request.Request(url, headers={"User-Agent": "wave3-trader/1.0"})
        try:
            with http_client.open_url(req, timeout=6) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            best: dict[str, tuple[float, float]] = {}
            for p in data.get("pairs") or []:
                addr = (p.get("baseToken") or {}).get("address")
                try:
                    px = float(p.get("priceUsd") or 0.0)
                    liq = float((p.get("liquidity") or {}).get("usd") or 0.0)
                except (TypeError, ValueError):
                    continue
                if addr and px > 0 and (addr not in best or liq > best[addr][0]):
                    best[addr] = (liq, px)
            for addr, (_, px) in best.items():
                out[addr] = px
        except Exception as exc:
            log_throttled("dex_prices", f"DexScreener prezzi live KO ({len(tokens[i:i + 25])} token, SL/BE/trail saltati): {exc}")
            continue
    return out


def check_frenzy_signal(
    series: list[dict],
    tmeta: dict,
    start_ts: float,
    now_ts: float,
    req_dp: bool,
    dp_max_sec: float,
    br_min: float,
    br_max: float,
    vl_min: float,
    mc_max: float,
    liq_min: float = 15000.0,
    avgtx_min: float = 30.0,
    age_min: float = 0.0,
    req_veritas: bool = False,
    strict_rc: bool = True,
) -> tuple[bool, dict]:
    if not series:
        return False, {"reason": "empty"}
    if tmeta.get("source") not in ("pumpfun_grad", "pumpswap"):
        return False, {"reason": "src"}
    last = series[-1]
    ts = float(last.get("ts") or 0.0)
    if ts < start_ts:
        return False, {"reason": "pre_start"}
    if (now_ts - ts) > 120.0:
        return False, {"reason": "stale"}
    if req_dp:
        if not tmeta.get("dex_paid"):
            return False, {"reason": "no_dp"}
        dp_utc = tmeta.get("first_dex_paid_utc")
        dp_ts = pt.parse_ts(dp_utc) if dp_utc else 0.0
        if dp_ts <= 0.0 or ts < dp_ts or (ts - dp_ts) > dp_max_sec:
            return False, {"reason": "dp_stale"}
    age = last.get("age")
    if age is None or age < age_min or age > 30.0:
        return False, {"reason": "age"}
    liq = float(last.get("liq") or 0.0)
    vol5 = float(last.get("vol5") or 0.0)
    txns = int(last.get("txns5") or 0)
    buys = int(last.get("buys5") or 0)
    mc = float(last.get("mc") or 0.0)
    if liq < liq_min:
        return False, {"reason": "liq"}
    if vol5 < 15000.0:
        return False, {"reason": "vol5"}
    if txns < 150:
        return False, {"reason": "txns"}
    if vl_min > 0.0 and (vol5 / liq) < vl_min:
        return False, {"reason": "vl_low"}
    avg_trade = vol5 / txns
    buy_ratio = buys / txns
    if not (avgtx_min <= avg_trade <= 120.0):
        return False, {"reason": "avgtx"}
    if not (br_min <= buy_ratio <= br_max):
        return False, {"reason": "buyr"}
    if mc <= 0:
        return False, {"reason": "mc_na"}
    if mc > mc_max:
        return False, {"reason": "mc_high"}
    if (liq / mc) > 1.0:
        return False, {"reason": "liq_mc"}
    if len(series) < 2:
        return False, {"reason": "not_up"}
    cur_px = float(last.get("px") or 0.0)
    prev_px = float(series[-2].get("px") or 0.0)
    if cur_px > 0 and prev_px > 0 and cur_px <= prev_px:
        return False, {"reason": "not_up"}
    if tmeta.get("mint_revoked") == 0 or tmeta.get("freeze_revoked") == 0:
        return False, {"reason": "mf"}
    rc = tmeta.get("rc")
    if (strict_rc and rc is None) or (rc is not None and float(rc) > 15.0):
        return False, {"reason": "rc_high"}
    rlow = (tmeta.get("risks") or "").lower()
    if any(k in rlow for k in ("low liquidity", "copycat token", "creator history of rugged")):
        return False, {"reason": "toxic_rc"}
    t10c = tmeta.get("top10_clean_pct")
    ins = tmeta.get("insider_pct")
    veritas_ok = (t10c is not None and float(t10c) <= 25.0 and ins is not None and float(ins) <= 5.0)
    if req_veritas and not veritas_ok:
        return False, {"reason": "veritas"}
    return True, {"liq": liq, "avg_trade": avg_trade, "buy_ratio": buy_ratio, "age": float(age), "veritas_ok": veritas_ok}


def _wake_series_prefilter(series: list[dict], now_ts: float) -> bool:
    """Fast in-memory prefilter for W1_WAKE before any SQLite token metadata lookup."""
    if len(series) < 4:
        return False
    last = series[-1]
    ts = float(last.get("ts") or 0.0)
    if ts <= 0.0 or (now_ts - ts) > 90.0 or (now_ts - ts) < -30.0:
        return False
    liq = float(last.get("liq") or 0.0)
    prev1, prev2, prev3 = series[-2], series[-3], series[-4]
    if not (15000.0 <= liq <= 150000.0):
        return False
    if liq < float(prev1.get("liq") or 0.0):
        return False
    avg_prev3_tx = (
        float(prev1.get("txns5") or 0.0)
        + float(prev2.get("txns5") or 0.0)
        + float(prev3.get("txns5") or 0.0)
    ) / 3.0
    if avg_prev3_tx > 18.0:
        return False
    tx5 = float(last.get("txns5") or 0.0)
    vol5 = float(last.get("vol5") or 0.0)
    buys5 = float(last.get("buys5") or 0.0)
    if tx5 < 35.0 or vol5 < 3500.0:
        return False
    if (buys5 / tx5) < 0.58:
        return False
    cur_px = float(last.get("px") or 0.0)
    max3_px = max(
        float(prev1.get("px") or 0.0),
        float(prev2.get("px") or 0.0),
        float(prev3.get("px") or 0.0),
    )
    return cur_px > 0.0 and max3_px > 0.0 and cur_px > 1.03 * max3_px


def check_wake_signal(
    series: list[dict],
    tmeta: dict,
    now_ts: float,
) -> tuple[bool, dict]:
    """Frozen PIT signal check for W1_WAKE (Dormancy -> Wake-Up, 06-12 Europe/Rome)."""
    if len(series) < 4:
        return False, {"reason": "short_series"}
    src = str((tmeta or {}).get("source") or "")
    if src in WAKE_EXCLUDED_SOURCES:
        return False, {"reason": "excluded_src"}
    last = series[-1]
    ts = float(last.get("ts") or 0.0)
    if ts <= 0.0 or (now_ts - ts) > 90.0 or (now_ts - ts) < -30.0:
        return False, {"reason": "stale"}
    fs_utc = (tmeta or {}).get("first_seen_utc")
    age_min = None
    if fs_utc:
        fs_ts = pt.parse_ts(fs_utc)
        if fs_ts > 0.0:
            age_min = (ts - fs_ts) / 60.0
    if age_min is None:
        raw_age = last.get("age")
        age_min = float(raw_age) if raw_age is not None else None
    if age_min is None or not (120.0 <= age_min <= 720.0):
        return False, {"reason": "age"}
    liq = float(last.get("liq") or 0.0)
    prev1, prev2, prev3 = series[-2], series[-3], series[-4]
    if not (15000.0 <= liq <= 150000.0):
        return False, {"reason": "liq"}
    if liq < float(prev1.get("liq") or 0.0):
        return False, {"reason": "liq_drop"}
    avg_prev3_tx = (
        float(prev1.get("txns5") or 0.0)
        + float(prev2.get("txns5") or 0.0)
        + float(prev3.get("txns5") or 0.0)
    ) / 3.0
    if avg_prev3_tx > 18.0:
        return False, {"reason": "not_quiet"}
    tx5 = float(last.get("txns5") or 0.0)
    vol5 = float(last.get("vol5") or 0.0)
    buys5 = float(last.get("buys5") or 0.0)
    if tx5 < 35.0:
        return False, {"reason": "tx_low"}
    if vol5 < 3500.0:
        return False, {"reason": "vol_low"}
    buy_ratio = buys5 / tx5
    if buy_ratio < 0.58:
        return False, {"reason": "buyr_low"}
    cur_px = float(last.get("px") or 0.0)
    max3_px = max(
        float(prev1.get("px") or 0.0),
        float(prev2.get("px") or 0.0),
        float(prev3.get("px") or 0.0),
    )
    if cur_px <= 0.0 or max3_px <= 0.0 or cur_px <= 1.03 * max3_px:
        return False, {"reason": "no_breakout"}
    sig_info = {
        "liq": liq,
        "avg_trade": vol5 / tx5,
        "buy_ratio": buy_ratio,
        "age": round(age_min, 2),
        "avg_prev3_tx": round(avg_prev3_tx, 2),
    }
    hour_it = datetime.fromtimestamp(now_ts, tz=ROME_TZ).hour
    if not (6 <= hour_it < 12):
        sig_info["reason"] = "WAKE_OUTSIDE_06_12"
        return False, sig_info
    return True, sig_info


def prune_wake_outside_seen(now_ts: float) -> int:
    """Drop _WAKE_OUTSIDE_SEEN entries older than WAKE_OUTSIDE_TTL_SEC (24h)."""
    expired = [m for m, ts in _WAKE_OUTSIDE_SEEN.items() if (now_ts - float(ts)) > WAKE_OUTSIDE_TTL_SEC]
    for m in expired:
        _WAKE_OUTSIDE_SEEN.pop(m, None)
    return len(expired)


def _fetch_wake_token_meta(addrs: list[str]) -> dict[str, dict]:
    """Lightweight primary-key lookup on memecoins.db only for tokens passing in-memory WAKE prefilter."""
    out: dict[str, dict] = {}
    if not addrs:
        return out
    try:
        conn = _get_src_conn()
        placeholders = ",".join("?" for _ in addrs)
        rows = conn.execute(
            f"SELECT token_address, symbol, first_seen_utc, source FROM tokens WHERE token_address IN ({placeholders})",
            addrs,
        ).fetchall()
        for addr, sym, fs_utc, src in rows:
            out[str(addr)] = {
                "symbol": str(sym or str(addr)[:6]),
                "first_seen_utc": fs_utc,
                "source": str(src or ""),
            }
    except Exception as exc:
        log_throttled("wake_meta_err", f"WAKE meta lookup err: {exc}")
    return out


def maybe_sl_tp_wake(
    w_cfg: dict,
    conn,
    lat_conn,
    px_map: dict,
    now_ts: float,
    cycle_sell_quotes: dict | None = None,
) -> None:
    """W1_WAKE exit state machine: TP_3X (>=3.0x), SL_25 (-25%), TIME_60M (handled in Step 1). No BE_50, no Moonbag."""
    wk = w_cfg["key"]
    quotes = cycle_sell_quotes if cycle_sell_quotes is not None else {}
    rows = conn.execute(
        "SELECT id, token, symbol, size_eur, entry_px, rem_token_raw, realized_eur "
        "FROM positions WHERE status='OPEN'"
    ).fetchall()
    _drop_closed_state(wk, {r[0] for r in rows})

    for row in rows:
        pos_id, token, sym, sz, entry_px, rem_raw, realized_eur = row
        if (wk, pos_id) in _CLOSE_RETRY_STATE:
            continue
        cur_px = px_map.get(token)
        if not cur_px or not entry_px or entry_px <= 0:
            continue
        dec = _position_decimals(conn, pos_id, token)
        pk_key = (wk, pos_id)
        prev_peak = _PEAK_PX.get(pk_key, entry_px)
        if cur_px > prev_peak:
            _PEAK_PX[pk_key] = cur_px
            _persist_peak(conn, pos_id, cur_px)

        chg_pct = ((cur_px / entry_px) - 1.0) * 100.0
        if cur_px >= entry_px * TP_MULT_WAKE:
            jup_chg = _gated_confirm(wk, pos_id, "exit", now_ts, token, rem_raw, entry_px, dec, quotes)
            if jup_chg is None or jup_chg < TP_PCT_WAKE:
                continue
            log(f"{wk} TP_3X #{pos_id} {sym} dex={chg_pct:+.1f}% jup={jup_chg:+.1f}%")
            _PEAK_PX.pop(pk_key, None)
            pref_q = (quotes.get((token, int(rem_raw or 0))) or (None, "", ""))[0]
            close_full_position(w_cfg, conn, lat_conn, row, now_ts, "TP_3X", prefetched_quote=pref_q, cycle_sell_quotes=quotes)
            continue

        if chg_pct <= SL_PCT_WAKE:
            jup_chg = _gated_confirm(wk, pos_id, "exit", now_ts, token, rem_raw, entry_px, dec, quotes)
            if jup_chg is None or jup_chg > SL_PCT_WAKE:
                continue
            log(f"{wk} SL_25 #{pos_id} {sym} dex={chg_pct:.1f}% jup={jup_chg:.1f}%")
            _PEAK_PX.pop(pk_key, None)
            pref_q = (quotes.get((token, int(rem_raw or 0))) or (None, "", ""))[0]
            close_full_position(w_cfg, conn, lat_conn, row, now_ts, "SL_25", prefetched_quote=pref_q, cycle_sell_quotes=quotes)


CONFIRM_QUOTE_TIMEOUT_SEC = 3.0
JUP_BREAKER_FAILS = 3
JUP_BREAKER_COOLDOWN_SEC = 25.0
# Consecutive transient failures of SL/trail confirmations; when open, new confirmations are skipped
_JUP_BREAKER = {"fails": 0, "open_until": 0.0}


def _confirm_jup_sl_pct(
    token: str,
    rem_raw: int,
    entry_px: float,
    dec: int,
    cycle_sell_quotes: dict | None = None,
) -> float | None:
    """Jupiter sell-quote change vs entry (%), or None. One short attempt per endpoint: an SL/trail
    confirmation that cannot answer quickly is retried next cycle rather than stalling the loop."""
    rem_int = int(rem_raw or 0)
    if rem_int <= 0 or not entry_px or entry_px <= 0:
        return None
    cache_hit = cycle_sell_quotes is not None and (token, rem_int) in cycle_sell_quotes
    q, err_kind, _ = _get_cycle_sell_quote(
        token, rem_int, cycle_sell_quotes, timeout=CONFIRM_QUOTE_TIMEOUT_SEC, attempts=1
    )
    if not cache_hit:
        if err_kind == "transient":
            _JUP_BREAKER["fails"] += 1
            if _JUP_BREAKER["fails"] >= JUP_BREAKER_FAILS:
                _JUP_BREAKER.update(fails=0, open_until=time.time() + JUP_BREAKER_COOLDOWN_SEC)
                log(f"JUP_BREAKER: {JUP_BREAKER_FAILS} conferme SL/trail fallite di fila, pausa {JUP_BREAKER_COOLDOWN_SEC:.0f}s (le chiusure dovute proseguono)")
        else:
            _JUP_BREAKER["fails"] = 0
    if not q or int(q.get("outAmount", 0)) <= 0:
        return None
    jup_px = (int(q["outAmount"]) / 1e6) / (rem_int / (10 ** dec))
    return ((jup_px / entry_px) - 1.0) * 100.0


CONFIRM_FAIL_BACKOFF_BASE_SEC = 5.0
CONFIRM_FAIL_BACKOFF_MAX_SEC = 60.0
PEAK_RECONFIRM_GAP_SEC = 10.0
# Pacing of Jupiter confirmations per (wallet, pos_id, "peak" | "exit")
_CONFIRM_GATE: dict[tuple[str, int, str], dict] = {}


def _gated_confirm(
    wk: str,
    pos_id: int,
    kind: str,
    now_ts: float,
    token: str,
    rem_raw: int,
    entry_px: float,
    dec: int,
    cycle_sell_quotes: dict | None = None,
) -> float | None:
    """_confirm_jup_sl_pct paced per position: after a failed quote (no route, rug, 429) wait 5s
    doubling up to 60s; peak (arm/trail) confirmations at most every PEAK_RECONFIRM_GAP_SEC.
    Exit confirmations that get a quote are never delayed. A skipped call returns None.
    If a sibling wallet already fetched a valid quote for (token, rem_raw) in this cycle,
    reuse it without extra HTTP calls so sibling wallets stay aligned."""
    rem_int = int(rem_raw or 0)
    cached_entry = cycle_sell_quotes.get((token, rem_int)) if cycle_sell_quotes is not None else None
    has_valid_cache = bool(cached_entry and cached_entry[0] and int(cached_entry[0].get("outAmount", 0)) > 0)
    key = (wk, pos_id, kind)
    st = _CONFIRM_GATE.get(key)
    if not has_valid_cache:
        if time.time() < _JUP_BREAKER["open_until"]:
            return None
        if st and now_ts < st["next_ts"]:
            return None
    chg = (
        _confirm_jup_sl_pct(token, rem_raw, entry_px, dec, cycle_sell_quotes)
        if cycle_sell_quotes is not None
        else _confirm_jup_sl_pct(token, rem_raw, entry_px, dec)
    )
    if chg is None:
        fails = (st["fails"] if st else 0) + 1
        delay = min(CONFIRM_FAIL_BACKOFF_MAX_SEC, CONFIRM_FAIL_BACKOFF_BASE_SEC * 2 ** (fails - 1))
    else:
        fails = 0
        delay = PEAK_RECONFIRM_GAP_SEC if kind == "peak" else 0.0
    _CONFIRM_GATE[key] = {"fails": fails, "next_ts": now_ts + delay}
    return chg


def _drop_closed_state(wk: str, open_ids: set) -> None:
    for k in list(_PEAK_PX.keys()):
        if k[0] == wk and k[1] not in open_ids:
            _PEAK_PX.pop(k, None)
    for k in list(_CONFIRM_GATE.keys()):
        if k[0] == wk and k[1] not in open_ids:
            _CONFIRM_GATE.pop(k, None)


def maybe_sl_breakout(
    w_cfg: dict,
    conn,
    lat_conn,
    px_map: dict,
    now_ts: float,
    cycle_sell_quotes: dict | None = None,
) -> None:
    """Breakout/Confirm/Boost (B1-B6, C1, K1-K2): SL -25% + BE parametrizzato da wallets_config."""
    wk = w_cfg["key"]
    quotes = cycle_sell_quotes if cycle_sell_quotes is not None else {}
    be_arm = float(w_cfg.get("be_arm", BE_ARM_MULT_BREAKOUT))
    be_floor = float(w_cfg.get("be_floor", BE_FLOOR_MULT_BREAKOUT))
    be_tag = str(w_cfg.get("be_tag", "BE_50"))
    rows = conn.execute(
        "SELECT id, token, symbol, size_eur, entry_px, rem_token_raw, realized_eur "
        "FROM positions WHERE status='OPEN'"
    ).fetchall()
    _drop_closed_state(wk, {r[0] for r in rows})

    for row in rows:
        pos_id, token, sym, sz, entry_px, rem_raw, realized_eur = row
        if (wk, pos_id) in _CLOSE_RETRY_STATE:
            continue
        cur_px = px_map.get(token)
        if not cur_px or not entry_px or entry_px <= 0:
            continue
        dec = _position_decimals(conn, pos_id, token)
        pk_key = (wk, pos_id)
        prev_peak = _PEAK_PX.get(pk_key, entry_px)
        chg_pct = ((cur_px / entry_px) - 1.0) * 100.0
        if cur_px > prev_peak:
            if cur_px >= entry_px * be_arm and prev_peak < entry_px * be_arm:
                jup_chg = _gated_confirm(wk, pos_id, "peak", now_ts, token, rem_raw, entry_px, dec, quotes)
                jup_px = entry_px * (1.0 + jup_chg / 100.0) if jup_chg is not None else None
                if jup_px is None or jup_px < entry_px * be_arm:
                    peak_px = prev_peak
                else:
                    peak_px = max(prev_peak, jup_px)
            else:
                peak_px = cur_px
        else:
            peak_px = prev_peak
        _PEAK_PX[pk_key] = peak_px
        if peak_px != prev_peak and peak_px >= entry_px * be_arm:
            _persist_peak(conn, pos_id, peak_px)

        if peak_px >= entry_px * be_arm and cur_px <= entry_px * be_floor:
            jup_chg = _gated_confirm(wk, pos_id, "exit", now_ts, token, rem_raw, entry_px, dec, quotes)
            jup_px = entry_px * (1.0 + jup_chg / 100.0) if jup_chg is not None else None
            if jup_px is None or jup_px > entry_px * be_floor:
                continue
            log(f"{wk} {be_tag} #{pos_id} {sym} chg={chg_pct:.1f}% jup={jup_chg:.1f}%")
            _PEAK_PX.pop(pk_key, None)
            pref_q = (quotes.get((token, int(rem_raw or 0))) or (None, "", ""))[0]
            close_full_position(w_cfg, conn, lat_conn, row, now_ts, be_tag, prefetched_quote=pref_q, cycle_sell_quotes=quotes)
            continue

        if chg_pct <= SL_PCT_BREAKOUT:
            jup_chg = _gated_confirm(wk, pos_id, "exit", now_ts, token, rem_raw, entry_px, dec, quotes)
            if jup_chg is None or jup_chg > SL_PCT_BREAKOUT:
                continue
            log(f"{wk} SL_25 #{pos_id} {sym} dex={chg_pct:.1f}% jup={jup_chg:.1f}%")
            _PEAK_PX.pop(pk_key, None)
            pref_q = (quotes.get((token, int(rem_raw or 0))) or (None, "", ""))[0]
            close_full_position(w_cfg, conn, lat_conn, row, now_ts, "SL_25", prefetched_quote=pref_q, cycle_sell_quotes=quotes)


def maybe_sl_frenzy(
    w_cfg: dict,
    conn,
    lat_conn,
    px_map: dict,
    now_ts: float,
    use_trail: bool = True,
    moonbag: bool = False,
    mb_trail: bool = False,
    cycle_sell_quotes: dict | None = None,
) -> None:
    """Frenzy (F1-F6): SL -20% + TRAIL -25%@+35% (use_trail) | moonbag: 75% se in profitto, 25% libero (F6) o con mb_trail (F2/F3/F4)."""
    wk = w_cfg["key"]
    quotes = cycle_sell_quotes if cycle_sell_quotes is not None else {}
    rows = conn.execute(
        "SELECT id, token, symbol, size_eur, entry_px, rem_token_raw, realized_eur, COALESCE(t1_done, 0) "
        "FROM positions WHERE status='OPEN'"
    ).fetchall()
    _drop_closed_state(wk, {r[0] for r in rows})

    for full_row in rows:
        pos_id, token, sym, sz, entry_px, rem_raw, realized_eur, t1_done = full_row
        if moonbag and t1_done:
            if not mb_trail:
                continue  # F6: 25% residuo libero fino a 6h
            if (wk, pos_id) in _CLOSE_RETRY_STATE:
                continue
            cur_px = px_map.get(token)
            if not cur_px or not entry_px or entry_px <= 0:
                continue
            row = full_row[:7]
            dec = _position_decimals(conn, pos_id, token)
            pk_key = (wk, pos_id)
            prev_peak = _PEAK_PX.get(pk_key, entry_px)
            if cur_px > prev_peak:
                if cur_px >= entry_px * MOONBAG_TRAIL_ARM_MULT:
                    jup_chg = _gated_confirm(wk, pos_id, "peak", now_ts, token, rem_raw, entry_px, dec, quotes)
                    jup_px = entry_px * (1.0 + jup_chg / 100.0) if jup_chg is not None else None
                    if jup_px is None or jup_px < entry_px * MOONBAG_TRAIL_ARM_MULT:
                        peak_px = prev_peak
                    else:
                        peak_px = max(prev_peak, jup_px)
                else:
                    peak_px = cur_px
            else:
                peak_px = prev_peak
            _PEAK_PX[pk_key] = peak_px
            if peak_px != prev_peak and peak_px >= entry_px * MOONBAG_TRAIL_ARM_MULT:
                _persist_peak(conn, pos_id, peak_px)
            if peak_px >= entry_px * MOONBAG_TRAIL_ARM_MULT:
                dd_peak = ((cur_px / peak_px) - 1.0) * 100.0
                if dd_peak <= MOONBAG_TRAIL_DD_PCT:
                    jup_chg = _gated_confirm(wk, pos_id, "exit", now_ts, token, rem_raw, entry_px, dec, quotes)
                    jup_px = entry_px * (1.0 + jup_chg / 100.0) if jup_chg is not None else None
                    jup_dd = ((jup_px / peak_px) - 1.0) * 100.0 if jup_px is not None else None
                    if jup_dd is not None and jup_dd <= MOONBAG_TRAIL_DD_PCT:
                        log(f"{wk} MB_TRAIL35 #{pos_id} {sym} dd_peak={dd_peak:.1f}% jup_dd={jup_dd:.1f}%")
                        _PEAK_PX.pop(pk_key, None)
                        pref_q = (quotes.get((token, int(rem_raw or 0))) or (None, "", ""))[0]
                        close_full_position(w_cfg, conn, lat_conn, row, now_ts, "MB_TRAIL35", prefetched_quote=pref_q, cycle_sell_quotes=quotes)
            continue
        if (wk, pos_id) in _CLOSE_RETRY_STATE:
            continue
        cur_px = px_map.get(token)
        if not cur_px or not entry_px or entry_px <= 0:
            continue
        row = full_row[:7]
        dec = _position_decimals(conn, pos_id, token)
        pk_key = (wk, pos_id)
        prev_peak = _PEAK_PX.get(pk_key, entry_px)
        chg_pct = ((cur_px / entry_px) - 1.0) * 100.0
        if use_trail:
            if cur_px > prev_peak:
                if cur_px >= entry_px * TRAIL_ARM_MULT_FRENZY:
                    jup_chg = _gated_confirm(wk, pos_id, "peak", now_ts, token, rem_raw, entry_px, dec, quotes)
                    jup_px = entry_px * (1.0 + jup_chg / 100.0) if jup_chg is not None else None
                    if jup_px is None or jup_px < entry_px * TRAIL_ARM_MULT_FRENZY:
                        peak_px = prev_peak
                    else:
                        peak_px = max(prev_peak, jup_px)
                else:
                    peak_px = cur_px
            else:
                peak_px = prev_peak
            _PEAK_PX[pk_key] = peak_px
            if peak_px != prev_peak and peak_px >= entry_px * TRAIL_ARM_MULT_FRENZY:
                _persist_peak(conn, pos_id, peak_px)

        if chg_pct <= SL_PCT_FRENZY:
            jup_chg = _gated_confirm(wk, pos_id, "exit", now_ts, token, rem_raw, entry_px, dec, quotes)
            if jup_chg is None or jup_chg > SL_PCT_FRENZY:
                continue
            log(f"{wk} SL_20 #{pos_id} {sym} dex={chg_pct:.1f}% jup={jup_chg:.1f}%")
            _PEAK_PX.pop(pk_key, None)
            pref_q = (quotes.get((token, int(rem_raw or 0))) or (None, "", ""))[0]
            close_full_position(w_cfg, conn, lat_conn, row, now_ts, "SL_20", prefetched_quote=pref_q, cycle_sell_quotes=quotes)
            continue

        if use_trail and peak_px >= entry_px * TRAIL_ARM_MULT_FRENZY:
            dd_peak = ((cur_px / peak_px) - 1.0) * 100.0
            if dd_peak <= TRAIL_DD_PCT_FRENZY:
                jup_chg = _gated_confirm(wk, pos_id, "exit", now_ts, token, rem_raw, entry_px, dec, quotes)
                jup_px = entry_px * (1.0 + jup_chg / 100.0) if jup_chg is not None else None
                jup_dd = ((jup_px / peak_px) - 1.0) * 100.0 if jup_px is not None else None
                if jup_dd is None or jup_dd > TRAIL_DD_PCT_FRENZY:
                    continue
                log(f"{wk} TRAIL_25 #{pos_id} {sym} chg={chg_pct:.1f}% dd_peak={dd_peak:.1f}% jup_dd={jup_dd:.1f}%")
                _PEAK_PX.pop(pk_key, None)
                if moonbag and _try_moonbag_75(w_cfg, conn, lat_conn, row, now_ts, "TRAIL_25", cycle_sell_quotes=quotes):
                    continue
                pref_q = (quotes.get((token, int(rem_raw or 0))) or (None, "", ""))[0]
                close_full_position(w_cfg, conn, lat_conn, row, now_ts, "TRAIL_25", prefetched_quote=pref_q, cycle_sell_quotes=quotes)


def _fetch_dex_token_status(token: str, now_ts: float | None = None) -> tuple[str, float, float]:
    now_v = now_ts if now_ts is not None else time.time()
    cached = _DEX_STATUS_CACHE.get(token)
    if cached:
        c_ts, c_res = cached
        if (now_v - c_ts) <= (2.0 if c_res[0] == "err" else 3.0):
            return c_res
    if len(_DEX_STATUS_CACHE) > 200:
        _DEX_STATUS_CACHE.clear()
    url = f"https://api.dexscreener.com/latest/dex/tokens/{token}"
    req = urllib.request.Request(url, headers={"User-Agent": "wave3-trader/1.0"})
    try:
        with http_client.open_url(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        best_liq, best_px, found = -1.0, 0.0, False
        for p in data.get("pairs") or []:
            if p.get("chainId") not in (None, "solana"):
                continue
            if (p.get("baseToken") or {}).get("address") != token:
                continue
            found = True
            px = float(p.get("priceUsd") or 0.0)
            liq = float((p.get("liquidity") or {}).get("usd") or 0.0)
            if liq > best_liq:
                best_liq, best_px = liq, px
        res = ("ok", best_px, max(0.0, best_liq)) if found else ("empty", 0.0, 0.0)
    except Exception:
        res = ("err", 0.0, 0.0)
    _DEX_STATUS_CACHE[token] = (now_v, res)
    return res


def _commit_position_close(
    wcfg: dict,
    conn: sqlite3.Connection,
    pos_id: int,
    token: str,
    sym: str,
    size_eur: float,
    realized_eur: float,
    final_eur: float,
    exit_px: float,
    now_ts: float,
    exit_reason: str,
) -> bool:
    wk = wcfg["key"]
    total_out = float(realized_eur or 0.0) + final_eur
    pnl_eur = total_out - size_eur
    pnl_pct = (pnl_eur / size_eur) * 100.0 if size_eur > 0 else 0.0

    with _wallet_tx(conn):
        cur = conn.execute(
            "UPDATE positions SET status='CLOSED', exit_ts=?, exit_px=?, rem_token_raw=0, "
            "out_eur=?, pnl_eur=?, pnl_pct=?, exit_reason=? WHERE id=? AND status='OPEN'",
            (now_ts, exit_px, total_out, pnl_eur, pnl_pct, exit_reason, pos_id),
        )
        if cur.rowcount != 1:
            conn.rollback()
            _CLOSE_RETRY_STATE.pop((wk, pos_id), None)
            return False
        set_cash(conn, get_cash(conn) + final_eur, commit=False)
    _CLOSE_RETRY_STATE.pop((wk, pos_id), None)
    log(f"{wk} CLOSE #{pos_id} {sym} ({exit_reason}) pnl={pnl_eur:+.2f}e ({pnl_pct:+.1f}%)")
    _PENDING_CLOSES.append({
        "wk": wk, "id": pos_id, "token": token, "sym": sym,
        "sz": size_eur, "out": total_out, "pnl_eur": pnl_eur, "pnl_pct": pnl_pct, "reason": exit_reason,
    })
    return True


def _close_retry_delay(attempts: int) -> float:
    """Backoff before retrying a deferred close: 5s doubling up to 30s, plus jitter."""
    return min(CLOSE_RETRY_MAX_BACKOFF_SEC, CLOSE_RETRY_BASE_SEC * (2 ** min(attempts - 1, 3))) + random.uniform(0.5, 2.0)


def close_full_position(
    wcfg: dict,
    conn: sqlite3.Connection,
    lat_conn: sqlite3.Connection,
    row: tuple,
    now_ts: float,
    reason: str,
    prefetched_quote: dict | None = None,
    cycle_sell_quotes: dict | None = None,
) -> bool:
    pos_id, token, sym, size_eur, entry_px, rem_raw, realized_eur = row
    wk = wcfg["key"]
    rkey = (wk, pos_id)
    rstate = _CLOSE_RETRY_STATE.get(rkey)
    if rstate and now_ts < rstate["next_retry_ts"]:
        return False

    base_reason = rstate["reason"] if rstate else reason
    rem_int = int(rem_raw or 0)
    if rem_int <= 0:
        return _commit_position_close(wcfg, conn, pos_id, token, sym, size_eur, realized_eur, 0.0, 0.0, now_ts, base_reason)

    if prefetched_quote is not None and int(prefetched_quote.get("outAmount", 0)) > 0:
        q, err_kind, err_detail = prefetched_quote, "", ""
    else:
        q, err_kind, err_detail = _get_cycle_sell_quote(token, rem_int, cycle_sell_quotes)
    if q and int(q.get("outAmount", 0)) > 0:
        out_usdc_raw = int(q["outAmount"])
        impact = _parse_impact(q)
        final_eur = (out_usdc_raw / 1e6) / EUR_USD
        exit_px = (out_usdc_raw / 1e6) / (rem_int / (10 ** _position_decimals(conn, pos_id, token)))
        if _commit_position_close(wcfg, conn, pos_id, token, sym, size_eur, realized_eur, final_eur, exit_px, now_ts, base_reason):
            schedule_latency_check(lat_conn, wk, pos_id, token, "SELL", size_eur, token, pt.USDC_MINT, rem_int, out_usdc_raw, impact)
            return True
        return False

    if rstate is None:
        rstate = {"first_fail_ts": now_ts, "attempts": 0, "next_retry_ts": 0.0, "reason": base_reason, "alerted": False}
        _CLOSE_RETRY_STATE[rkey] = rstate
    rstate["attempts"] += 1
    elapsed_fail = now_ts - rstate["first_fail_ts"]

    if err_kind == "no_route" or elapsed_fail >= CLOSE_TRANSIENT_MAX_SEC:
        dex_st, dex_px, dex_liq = _fetch_dex_token_status(token, now_ts)
        is_dead_pool = (
            dex_st == "empty"
            or (dex_st == "ok" and (dex_liq < 500.0 or dex_px <= 0.0 or (err_kind == "no_route" and entry_px > 0 and dex_px <= entry_px * 0.05)))
        )
        if err_kind == "no_route" and is_dead_pool and rstate["attempts"] >= CLOSE_NOROUTE_CONFIRM_ATTEMPTS:
            return _commit_position_close(wcfg, conn, pos_id, token, sym, size_eur, realized_eur, 0.0, 0.0, now_ts, f"{base_reason}_RUG")
        if err_kind == "transient" and elapsed_fail >= CLOSE_TRANSIENT_MAX_SEC:
            if dex_st == "ok" and dex_px > 0.0 and dex_liq >= 500.0:
                rem_tok = rem_int / (10 ** _position_decimals(conn, pos_id, token))
                final_eur = max(0.0, (rem_tok * dex_px / EUR_USD) * (1.0 - pt.FALLBACK_FRICTION))
                return _commit_position_close(wcfg, conn, pos_id, token, sym, size_eur, realized_eur, final_eur, dex_px, now_ts, f"{base_reason}_DEXFB")
            if is_dead_pool:
                return _commit_position_close(wcfg, conn, pos_id, token, sym, size_eur, realized_eur, 0.0, 0.0, now_ts, f"{base_reason}_RUG")
        if err_kind == "no_route" and dex_st == "ok" and not is_dead_pool and elapsed_fail >= CLOSE_NOROUTE_MAX_SEC:
            rem_tok = rem_int / (10 ** _position_decimals(conn, pos_id, token))
            final_eur = max(0.0, (rem_tok * dex_px / EUR_USD) * (1.0 - pt.FALLBACK_FRICTION))
            return _commit_position_close(wcfg, conn, pos_id, token, sym, size_eur, realized_eur, final_eur, dex_px, now_ts, f"{base_reason}_DEXFB")

    delay = _close_retry_delay(rstate["attempts"])
    rstate["next_retry_ts"] = now_ts + delay
    log(f"{wk} CLOSE_DEFER #{pos_id} {sym} ({base_reason}) err={err_kind}({err_detail}) att={rstate['attempts']} retry={delay:.1f}s")
    return False


def _passes_curve_filter(tmeta: dict, min_curve_sec: float) -> bool:
    """True iff token is not from GeckoTerminal fallback and has curve_duration_sec >= min_curve_sec."""
    if str(tmeta.get("source") or "") in EXCLUDED_MEME_SOURCES:
        return False
    cd = tmeta.get("curve_duration_sec")
    if cd is None:
        return False
    try:
        return float(cd) >= float(min_curve_sec)
    except (TypeError, ValueError):
        return False


def _has_recent_snow_dangerous(mint: str, now_ts: float, window_sec: float = 1800.0) -> bool:
    """Read-only cross-DB check on alpha_calls.db for a recent sn0wiper DANGEROUS call on mint.
    Safe fallback to False if alpha_calls.db is missing or temporarily busy."""
    if not mint or not os.path.exists(ALPHA_CALLS_DB):
        return False
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{ALPHA_CALLS_DB}?mode=ro", uri=True, timeout=1.5)
        conn.execute("PRAGMA query_only = ON;")
        cols = {r[1] for r in conn.execute("PRAGMA table_info(calls)").fetchall()}
        dng_clauses = []
        if "call_type" in cols:
            dng_clauses.append("UPPER(COALESCE(call_type, '')) = 'DANGEROUS'")
        if "snow_call_type" in cols:
            dng_clauses.append("UPPER(COALESCE(snow_call_type, '')) = 'DANGEROUS'")
        if "snow_is_dangerous" in cols:
            dng_clauses.append("COALESCE(snow_is_dangerous, 0) = 1")
        if not dng_clauses:
            return False
        where_dng = "(" + " OR ".join(dng_clauses) + ")"
        row = conn.execute(
            f"SELECT 1 FROM calls WHERE sender_username = 'sn0wiper' AND mint = ? "
            f"AND call_ts >= ? AND call_ts <= ? AND {where_dng} LIMIT 1",
            (mint, now_ts - float(window_sec), now_ts),
        ).fetchone()
        return row is not None
    except Exception as exc:
        log_throttled("snow_dng_ro", f"alpha_calls.db check RO fallito ({mint[:8]}): {exc}")
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _get_sol_eur_from_market_context() -> float | None:
    """Latest SOL/EUR from memecoins.db.market_context (strictly read-only), or None if unavailable."""
    if not os.path.exists(SRC_DB) or EUR_USD <= 0:
        return None
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{SRC_DB}?mode=ro", uri=True, timeout=1.5)
        conn.execute("PRAGMA query_only = ON;")
        row = conn.execute(
            "SELECT sol_usd FROM market_context WHERE sol_usd IS NOT NULL AND sol_usd > 0 ORDER BY ts_sec DESC LIMIT 1"
        ).fetchone()
        if row and row[0]:
            return float(row[0]) / EUR_USD
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return None


def _calc_shadow_fee_telemetry(sol_eur: float | None) -> tuple[float | None, float | None]:
    """Estimated live round-trip execution cost in EUR for telemetry (Base vs Stress)."""
    if sol_eur is None or sol_eur <= 0:
        return None, None
    return (
        round(SHADOW_FEE_BASE_SOL * sol_eur, 4),
        round(SHADOW_FEE_STRESS_SOL * sol_eur, 4),
    )


def _schedule_shadow_delayed_entry(
    w: dict,
    addr: str,
    sym: str,
    sig: dict,
    last: dict,
    now_ts: float,
    hold_sec: float,
    grads_1h: int,
    avg_vol5_1h: float,
    sz: float,
    usdc_raw_w: int,
    tok_raw_q0: int,
    px_q0: float,
    imp_q0: float,
    rt_spread_pct: float | None,
    tok_dec: int,
) -> bool:
    """Non-blocking delayed re-quote for shadow pre-live wallets (B5_REAL / K2_REAL).
    Shares ONE single delayed Jupiter quote per (addr, usdc_raw) if multiple shadow wallets
    trigger on the same token before the delay elapses, then enqueues results for the main thread."""
    wk = w["key"]
    pkey = (wk, addr)
    bkey = (addr, int(usdc_raw_w))
    entry_req = {
        "w": w, "addr": addr, "sym": sym, "sig": dict(sig), "last": dict(last),
        "trigger_ts": now_ts, "hold_sec": hold_sec,
        "grads_1h": grads_1h, "avg_vol5_1h": avg_vol5_1h, "sz": sz,
        "usdc_raw": int(usdc_raw_w), "tok_raw_q0": tok_raw_q0, "px_q0": px_q0,
        "imp_q0": imp_q0, "rt_spread_pct": rt_spread_pct, "tok_dec": tok_dec,
    }
    with _SHADOW_LOCK:
        if pkey in _PENDING_SHADOW_KEYS:
            return False
        _PENDING_SHADOW_KEYS.add(pkey)
        existing_batch = _ACTIVE_SHADOW_BATCHES.get(bkey)
        if existing_batch is not None and not existing_batch["dispatched"]:
            existing_batch["entries"].append(entry_req)
            return True
        batch = {"entries": [entry_req], "dispatched": False}
        _ACTIVE_SHADOW_BATCHES[bkey] = batch

    delay_sec = float(w.get("shadow_delay_sec", 2.7))

    def _worker() -> None:
        if _STOP_EVENT.wait(delay_sec):
            with _SHADOW_LOCK:
                batch["dispatched"] = True
                if _ACTIVE_SHADOW_BATCHES.get(bkey) is batch:
                    _ACTIVE_SHADOW_BATCHES.pop(bkey, None)
                for e in batch["entries"]:
                    _PENDING_SHADOW_KEYS.discard((e["w"]["key"], addr))
            return
        with _SHADOW_LOCK:
            batch["dispatched"] = True
            if _ACTIVE_SHADOW_BATCHES.get(bkey) is batch:
                _ACTIVE_SHADOW_BATCHES.pop(bkey, None)
            entries = list(batch["entries"])
        q_delayed = None
        try:
            q_delayed = pt.jupiter_quote(pt.USDC_MINT, addr, int(usdc_raw_w), use_cache=False)
        except Exception as exc:
            log(f"SHADOW_DELAY quote err {sym}: {exc}")
            q_delayed = None
        delayed_ts = time.time()
        with _SHADOW_LOCK:
            for e in entries:
                e["q_delayed"] = q_delayed
                e["delayed_ts"] = delayed_ts
                _SHADOW_RESULTS.append(e)

    threading.Thread(target=_worker, daemon=True).start()
    return True


def _process_shadow_delayed_entries(
    conns: dict[str, sqlite3.Connection],
    lat_conn: sqlite3.Connection | None,
) -> list[dict]:
    """Drain completed delayed quotes on the main thread (SQLite-safe) and open or record near_miss."""
    with _SHADOW_LOCK:
        if not _SHADOW_RESULTS:
            return []
        batch = list(_SHADOW_RESULTS)
        _SHADOW_RESULTS.clear()

    sol_eur = _get_sol_eur_from_market_context()
    fee_base_eur, fee_stress_eur = _calc_shadow_fee_telemetry(sol_eur)
    opened_all: list[dict] = []
    for item in batch:
        w = item["w"]
        wk = w["key"]
        addr = item["addr"]
        sym = item["sym"]
        sig = item["sig"]
        last = item["last"]
        delayed_ts = float(item["delayed_ts"])
        sz = float(item["sz"])
        px_q0 = float(item["px_q0"])
        tok_dec = int(item["tok_dec"])
        rt_spread_pct = item["rt_spread_pct"]
        grads_1h = item["grads_1h"]
        avg_vol5_1h = item["avg_vol5_1h"]
        hold_sec = float(item["hold_sec"])
        cap_pct = float(w.get("slippage_cap_pct", 3.0))
        q_delayed = item["q_delayed"]

        with _SHADOW_LOCK:
            _PENDING_SHADOW_KEYS.discard((wk, addr))

        if _STOP_EVENT.is_set() or wk not in conns:
            continue
        if not q_delayed or int(q_delayed.get("outAmount", 0)) <= 0:
            log(f"{wk} SKIP {sym} SHADOW_QUOTE_FAIL (delayed quote empty)")
            _record_near_miss(
                w.get("category", "BREAKOUT"), "SHADOW_QUOTE_FAIL", addr, sym, delayed_ts,
                entry_px=px_q0, liq_usd=sig.get("liq"), vol5_usd=last.get("vol5"),
                avg_trade=sig.get("avg_trade"), buy_ratio=sig.get("buy_ratio"),
                age_min=last.get("age"), grads_1h=grads_1h,
                jup_impact_pct=item["imp_q0"], jup_rt_spread_pct=rt_spread_pct,
            )
            continue

        tok_raw_d = int(q_delayed["outAmount"])
        px_d = (sz * EUR_USD) / (tok_raw_d / (10 ** tok_dec))
        imp_d = _parse_impact(q_delayed)
        slip_pct = ((px_d / px_q0) - 1.0) * 100.0 if px_q0 > 0 else 999.0

        if slip_pct > cap_pct:
            log(f"{wk} SKIP {sym} SLIPPAGE_CAP_3PCT slip={slip_pct:+.2f}% > +{cap_pct:.1f}% (px0={px_q0:.8f} -> pxD={px_d:.8f})")
            _record_near_miss(
                w.get("category", "BREAKOUT"), "SLIPPAGE_CAP_3PCT", addr, sym, delayed_ts,
                entry_px=px_q0, liq_usd=sig.get("liq"), vol5_usd=last.get("vol5"),
                avg_trade=sig.get("avg_trade"), buy_ratio=sig.get("buy_ratio"),
                age_min=last.get("age"), grads_1h=grads_1h,
                jup_impact_pct=imp_d, jup_rt_spread_pct=rt_spread_pct,
            )
            continue

        pos_id = _open_position_atomic(
            conns[wk], addr, sym, delayed_ts, delayed_ts + hold_sec, sz, px_d,
            tok_raw_d, sig["liq"], last["vol5"], sig["avg_trade"],
            sig["buy_ratio"], last.get("age"), imp_d, grads_1h, avg_vol5_1h,
            rt_spread_pct=rt_spread_pct, tok_dec=tok_dec, shadow_slip_pct=round(slip_pct, 3),
            shadow_fee_base_eur=fee_base_eur, shadow_fee_stress_eur=fee_stress_eur,
        )
        if pos_id is None:
            continue
        fee_s = (
            f" fee_base={fee_base_eur:.3f}e fee_stress={fee_stress_eur:.3f}e"
            if fee_base_eur is not None and fee_stress_eur is not None
            else ""
        )
        log(
            f"{wk} OPEN #{pos_id} {sym} sz={sz:.0f}e px={px_d:.8f} (q0={px_q0:.8f} slip={slip_pct:+.2f}%) "
            f"imp={imp_d:.2f}% rt={rt_spread_pct if rt_spread_pct is not None else -1:.2f}% age={last.get('age')}{fee_s}"
        )
        entry_info = {"wk": wk, "id": pos_id, "sz": sz, "shadow_slip_pct": slip_pct}
        opened_all.append(entry_info)
        _send_unified_open(addr, sym, sig, last, [entry_info])
    return opened_all


def _execute_open_group(
    eligible: list[dict],
    conns: dict[str, sqlite3.Connection],
    lat_conn: sqlite3.Connection,
    addr: str,
    sym: str,
    sig: dict,
    last: dict,
    now_ts: float,
    hold_sec: float,
    grads_1h: int,
    avg_vol5_1h: float,
    size_map: dict[str, float] | None = None,
) -> None:
    if not eligible or _STOP_EVENT.is_set():
        return
    base_usdc_raw = int(round(10.0 * EUR_USD * 1e6))
    q_buy = pt.jupiter_quote(pt.USDC_MINT, addr, base_usdc_raw, use_cache=False)
    if not q_buy:
        return
    tok_raw_10 = int(q_buy.get("outAmount", 0))
    if tok_raw_10 <= 0:
        return
    imp_10 = _parse_impact(q_buy)
    q_rt = pt.jupiter_quote(addr, pt.USDC_MINT, tok_raw_10, use_cache=False)
    if not q_rt:
        log(f"SKIP {sym} round-trip sell failed")
        _record_near_miss(
            eligible[0].get("category", "WAVE3"), "JUP_RT_FAIL", addr, sym, now_ts,
            entry_px=float(last.get("px") or 0.0), liq_usd=sig.get("liq"), vol5_usd=last.get("vol5"),
            avg_trade=sig.get("avg_trade"), buy_ratio=sig.get("buy_ratio"), age_min=last.get("age"),
            grads_1h=grads_1h, jup_impact_pct=imp_10, jup_rt_spread_pct=None,
        )
        return
    back_usdc = int(q_rt.get("outAmount", 0))
    rt_spread_pct = round((1.0 - (back_usdc / base_usdc_raw)) * 100.0, 3) if base_usdc_raw > 0 else None
    if back_usdc < base_usdc_raw * (1.0 - MAX_ROUNDTRIP_LOSS):
        log(f"SKIP {sym} round-trip loss={rt_spread_pct:.1f}%")
        _record_near_miss(
            eligible[0].get("category", "WAVE3"), "JUP_RT_HIGH", addr, sym, now_ts,
            entry_px=float(last.get("px") or 0.0), liq_usd=sig.get("liq"), vol5_usd=last.get("vol5"),
            avg_trade=sig.get("avg_trade"), buy_ratio=sig.get("buy_ratio"), age_min=last.get("age"),
            grads_1h=grads_1h, jup_impact_pct=imp_10, jup_rt_spread_pct=rt_spread_pct,
        )
        return
    _tok_dec = _fetch_token_decimals(addr)
    if _tok_dec is None:
        log(f"SKIP {sym} token decimals unknown (getTokenSupply failed)")
        _record_near_miss(
            eligible[0].get("category", "WAVE3"), "DEC_FAIL", addr, sym, now_ts,
            entry_px=float(last.get("px") or 0.0), liq_usd=sig.get("liq"), vol5_usd=last.get("vol5"),
            avg_trade=sig.get("avg_trade"), buy_ratio=sig.get("buy_ratio"), age_min=last.get("age"),
            grads_1h=grads_1h, jup_impact_pct=imp_10, jup_rt_spread_pct=rt_spread_pct,
        )
        return
    entry_px_jup = (10.0 * EUR_USD) / (tok_raw_10 / (10 ** _tok_dec))
    quote_by_sz: dict[float, tuple[int, int, float, float]] = {
        10.0: (base_usdc_raw, tok_raw_10, entry_px_jup, imp_10)
    }
    opened_entries = []
    lat_targets: dict[float, list[tuple[str, int]]] = {}
    for w in eligible:
        wk = w["key"]
        sz = float((size_map or {}).get(wk, 10.0))
        if sz not in quote_by_sz:
            usdc_raw_w = int(round(sz * EUR_USD * 1e6))
            q_w = pt.jupiter_quote(pt.USDC_MINT, addr, usdc_raw_w, use_cache=False)
            if not q_w or int(q_w.get("outAmount", 0)) <= 0:
                log(f"{wk} SKIP {sym} var-size quote failed (sz={sz:.0f}e)")
                continue
            tok_raw_w = int(q_w["outAmount"])
            imp_w = _parse_impact(q_w)
            px_w = (sz * EUR_USD) / (tok_raw_w / (10 ** _tok_dec))
            quote_by_sz[sz] = (usdc_raw_w, tok_raw_w, px_w, imp_w)
        usdc_raw_w, tok_raw_w, px_w, imp_w = quote_by_sz[sz]
        max_imp = w.get("max_entry_impact_pct")
        if max_imp is not None:
            cap_val = float(max_imp)
            too_high = (imp_w > cap_val) if w.get("impact_inclusive") else (imp_w >= cap_val)
            if imp_w <= 0.0 or too_high:
                nm_reason = str(w.get("impact_nm_reason") or "IMP_GE_4") if too_high else "IMP_INVALID"
                op_sym = "<=" if w.get("impact_inclusive") else "<"
                log(f"{wk} SKIP {sym} {nm_reason} (imp={imp_w:.2f}% cap={op_sym}{cap_val:.1f}%)")
                _record_near_miss(
                    w.get("category", "WAVE3"), nm_reason, addr, sym, now_ts,
                    entry_px=px_w, liq_usd=sig.get("liq"), vol5_usd=last.get("vol5"),
                    avg_trade=sig.get("avg_trade"), buy_ratio=sig.get("buy_ratio"), age_min=sig.get("age", last.get("age")),
                    grads_1h=grads_1h, jup_impact_pct=imp_w, jup_rt_spread_pct=rt_spread_pct,
                )
                continue
        if w.get("shadow_delay"):
            _schedule_shadow_delayed_entry(
                w, addr, sym, sig, last, now_ts, hold_sec, grads_1h, avg_vol5_1h,
                sz, usdc_raw_w, tok_raw_w, px_w, imp_w, rt_spread_pct, _tok_dec,
            )
            continue
        pos_id = _open_position_atomic(
            conns[wk], addr, sym, now_ts, now_ts + hold_sec, sz, px_w,
            tok_raw_w, sig["liq"], last["vol5"], sig["avg_trade"],
            sig["buy_ratio"], last.get("age"), imp_w, grads_1h, avg_vol5_1h,
            rt_spread_pct=rt_spread_pct, tok_dec=_tok_dec,
        )
        if pos_id is None:
            continue
        lat_targets.setdefault(sz, []).append((wk, pos_id))
        log(f"{wk} OPEN #{pos_id} {sym} sz={sz:.0f}e px={px_w:.8f} imp={imp_w:.2f}% rt={rt_spread_pct if rt_spread_pct is not None else -1:.2f}% age={last.get('age')}")
        opened_entries.append({"wk": wk, "id": pos_id, "sz": sz})
    for sz, targets in lat_targets.items():
        usdc_raw_w, tok_raw_w, _, imp_w = quote_by_sz[sz]
        schedule_latency_check(
            lat_conn, targets[0][0], targets[0][1], addr, "BUY", sz,
            pt.USDC_MINT, addr, usdc_raw_w, tok_raw_w, imp_w, also=targets[1:],
        )
    _send_unified_open(addr, sym, sig, last, opened_entries)


def check_vm_resources(last_alert_ts: float, now_ts: float) -> float:
    try:
        du = shutil.disk_usage("/")
        disk_pct = (du.used / du.total) * 100.0
        mem_tot = mem_avail = 0
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    mem_tot = int(line.split()[1])
                elif line.startswith("MemAvailable:"):
                    mem_avail = int(line.split()[1])
        ram_pct = ((mem_tot - mem_avail) / mem_tot) * 100.0 if mem_tot > 0 else 0.0
        if (disk_pct >= VM_THRESHOLD_PCT or ram_pct >= VM_THRESHOLD_PCT) and (now_ts - last_alert_ts) >= VM_ALERT_COOLDOWN:
            tg_send(NL.join(["⚠️ ALERT RISORSE VM AZURE (>85%)", f"Disco (/): {disk_pct:.1f}% | RAM: {ram_pct:.1f}%"]))
            return now_ts
    except Exception as e:
        log(f"vm_check err: {e}")
    return last_alert_ts


def build_daily_recap_message(conns: dict[str, sqlite3.Connection], day_label: str) -> str:
    try:
        dt_day = datetime.strptime(day_label, "%Y-%m-%d").replace(tzinfo=ROME_TZ)
        day_start = dt_day.timestamp()
        d_short = dt_day.strftime("%d/%m")
    except Exception:
        dt_day = datetime.now(ROME_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
        day_start = dt_day.timestamp()
        d_short = dt_day.strftime("%d/%m")
    day_end = day_start + 86400.0

    families = [
        ("breakout", "📈 <b>Breakout</b>"),
        ("boost",    "🚀 <b>Boost &amp; Combo</b>"),
        ("frenzy",   "🔥 <b>Frenzy</b>"),
        ("wake",     "🌅 <b>Wake-Up</b>"),
        ("other",    "🧩 <b>Altro</b>"),
    ]
    fam_items = {k: [] for k, _ in families}
    zero_active = []
    arch_traded = []
    tot_n = tot_w = tot_rugs = 0
    tot_pnl = 0.0

    for w in WALLETS:
        c = conns.get(w["key"])
        if c is None:
            continue
        rows = c.execute(
            "SELECT pnl_eur, pnl_pct FROM positions WHERE status='CLOSED' AND exit_ts >= ? AND exit_ts < ?",
            (day_start, day_end),
        ).fetchall()
        n = len(rows)
        is_act = bool(w.get("active", True))
        if not is_act:
            if n > 0:
                ap = sum(float(r[0] or 0.0) for r in rows)
                arch_traded.append(f"{w['key']} {ap:+.2f}€ ({n}t)")
            continue
        if n == 0:
            zero_active.append(f"{w['icon']} {w['key']}")
            continue

        pnl = sum(float(r[0] or 0.0) for r in rows)
        wins = sum(1 for r in rows if float(r[0] or 0.0) > 0)
        rugs = sum(1 for r in rows if float(r[1] or 0.0) <= -95.0)
        wr = (wins / n * 100.0) if n > 0 else 0.0
        avg = pnl / n
        tot_n += n
        tot_w += wins
        tot_rugs += rugs
        tot_pnl += pnl

        k = w["key"]
        if k.startswith(("B", "C")):
            fk = "breakout"
        elif k.startswith("K"):
            fk = "boost"
        elif k.startswith("F"):
            fk = "frenzy"
        elif w.get("category") == "WAKE" or k.startswith("W"):
            fk = "wake"
        else:
            fk = "other"
        fam_items[fk].append({
            "key": k, "icon": w["icon"], "n": n,
            "pnl": pnl, "avg": avg, "wr": wr, "rugs": rugs,
        })

    tot_avg = (tot_pnl / tot_n) if tot_n > 0 else 0.0
    tot_wr = (tot_w / tot_n * 100.0) if tot_n > 0 else 0.0
    tot_dot = "🟢" if tot_pnl > 0 else ("🔴" if tot_pnl < 0 else "⚪")
    rug_hdr = f" · 💀{tot_rugs}" if tot_rugs > 0 else ""

    lines = [
        f"📊 <b>RIEPILOGO {html.escape(d_short)}</b> [🌊 v4]",
        f"{tot_dot} <b>{tot_pnl:+.2f}€</b> · {tot_n}t · WR {tot_wr:.0f}% · {tot_avg:+.2f}€/t{rug_hdr}",
    ]

    for fk, ftitle in families:
        items = fam_items[fk]
        if not items:
            continue
        items.sort(key=lambda x: x["pnl"], reverse=True)
        fpnl = sum(x["pnl"] for x in items)
        fn = sum(x["n"] for x in items)
        lines.append("")
        lines.append(f"{ftitle} (<code>{fpnl:+.2f}€</code> · {fn}t)")
        for it in items:
            dot = "🟢" if it["pnl"] > 0 else ("🔴" if it["pnl"] < 0 else "⚪")
            rug_s = f" · 💀{it['rugs']}" if it["rugs"] > 0 else ""
            lines.append(
                f"{dot} {it['icon']} <b>{html.escape(it['key'])}</b> · {it['n']}t | "
                f"<b>{it['pnl']:+.2f}€</b> ({it['avg']:+.2f}/t · WR {it['wr']:.0f}%{rug_s})"
            )

    if zero_active:
        lines.append("")
        lines.append(f"<i>0t: {' · '.join(zero_active)}</i>")
    if arch_traded:
        lines.append(f"📦 <i>Archiviati: {' · '.join(arch_traded)}</i>")
    return NL.join(lines)


def send_daily_recap(conns: dict[str, sqlite3.Connection], day_label: str) -> None:
    pt.send_telegram(build_daily_recap_message(conns, day_label))


def _log_wallet_step_err(step: str, wk: str, exc: Exception, now_ts: float) -> None:
    key = (step, wk)
    last_ts = _WALLET_STEP_ERR_TS.get(key, 0.0)
    if (now_ts - last_ts) >= WALLET_STEP_ERR_COOLDOWN_SEC:
        _WALLET_STEP_ERR_TS[key] = now_ts
        tb = traceback.format_exc().strip()
        log(f"[{step.upper()} ERR] {wk}: {exc}\n{tb}")


def _run_step1_cycle(
    wallets: list[dict],
    conns: dict[str, sqlite3.Connection],
    lat_conn: sqlite3.Connection,
    now_ts: float,
    cycle_sell_quotes: dict,
) -> None:
    """Step 1: close due/retrying positions per wallet with per-wallet error isolation."""
    for w in wallets:
        wk = w["key"]
        try:
            c = conns[wk]
            pending_ids = [pid for (pwk, pid) in _CLOSE_RETRY_STATE if pwk == wk]
            if pending_ids:
                ph = ",".join("?" for _ in pending_ids)
                due = c.execute(
                    "SELECT id, token, symbol, size_eur, entry_px, rem_token_raw, realized_eur, COALESCE(t1_done, 0) "
                    f"FROM positions WHERE status='OPEN' AND (exit_due_ts <= ? OR id IN ({ph}))",
                    (now_ts, *pending_ids),
                ).fetchall()
                due_ids = {r[0] for r in due}
                for pid in pending_ids:
                    if pid not in due_ids:
                        _CLOSE_RETRY_STATE.pop((wk, pid), None)
            else:
                due = c.execute(
                    "SELECT id, token, symbol, size_eur, entry_px, rem_token_raw, realized_eur, COALESCE(t1_done, 0) "
                    "FROM positions WHERE status='OPEN' AND exit_due_ts <= ?",
                    (now_ts,),
                ).fetchall()
            for full_row in due:
                pos_id = full_row[0]
                t1_done = full_row[7]
                rstate = _CLOSE_RETRY_STATE.get((wk, pos_id))
                if rstate and now_ts < rstate["next_retry_ts"]:
                    continue
                row = full_row[:7]
                if w.get("moonbag") and not t1_done:
                    mb_trigger = rstate["reason"] if rstate else "TIME_15M"
                    if mb_trigger in ("TIME_15M", "TRAIL_25") and _try_moonbag_75(w, c, lat_conn, row, now_ts, mb_trigger, cycle_sell_quotes=cycle_sell_quotes):
                        continue
                    def_reason = "TIME_15M"
                elif w.get("moonbag") and t1_done:
                    def_reason = "TIME_6H"
                elif w.get("category") in ("BREAKOUT", "CONFIRM", "BOOST"):
                    def_reason = "TIME_30M"
                elif w.get("category") == "WAKE":
                    def_reason = "TIME_60M"
                else:
                    def_reason = "TIME_15M"
                close_full_position(w, c, lat_conn, row, now_ts, def_reason, cycle_sell_quotes=cycle_sell_quotes)
        except Exception as exc:
            _log_wallet_step_err("step1", wk, exc, now_ts)


def _run_step2_cycle(
    wallets: list[dict],
    conns: dict[str, sqlite3.Connection],
    lat_conn: sqlite3.Connection,
    open_by_w: dict[str, list[str]],
    px_map: dict[str, float],
    now_ts: float,
    cycle_sell_quotes: dict,
) -> None:
    """Step 2: SL / BE / TP / Trailing per wallet with per-wallet error isolation."""
    for w in wallets:
        wk = w["key"]
        if not open_by_w.get(wk):
            continue
        try:
            if w.get("category") in ("BREAKOUT", "CONFIRM", "BOOST"):
                maybe_sl_breakout(w, conns[wk], lat_conn, px_map, now_ts, cycle_sell_quotes=cycle_sell_quotes)
            elif w.get("category") == "WAKE":
                maybe_sl_tp_wake(w, conns[wk], lat_conn, px_map, now_ts, cycle_sell_quotes=cycle_sell_quotes)
            else:
                maybe_sl_frenzy(w, conns[wk], lat_conn, px_map, now_ts, use_trail=bool(w.get("use_trail", True)), moonbag=bool(w.get("moonbag", False)), mb_trail=bool(w.get("mb_trail", False)), cycle_sell_quotes=cycle_sell_quotes)
        except Exception as exc:
            _log_wallet_step_err("step2", wk, exc, now_ts)


def main() -> None:
    lock_file = _acquire_instance_lock()
    if lock_file is None:
        sys.exit(1)

    _STOP_EVENT.clear()

    def _on_stop_signal(_signum, _frame) -> None:
        _STOP_EVENT.set()

    prev_sigterm = signal.getsignal(signal.SIGTERM)
    prev_sigint = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGTERM, _on_stop_signal)
    signal.signal(signal.SIGINT, _on_stop_signal)

    conns: dict[str, sqlite3.Connection] = {}
    lat_conn: sqlite3.Connection | None = None
    try:
        start_ts = time.time()
        w_by_key = {w["key"]: w for w in WALLETS}
        conns = {w["key"]: init_wallet_db(w["db"]) for w in WALLETS}
        lat_conn = init_latency_db(LAT_DB)
        _load_peaks(conns)
        last_sig_ts = 0.0
        last_full_scan_ts = 0.0
        last_dex_ts = 0.0
        last_vm_ts = 0.0
        last_vm_alert = 0.0
        _recap_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".last_recap_day")
        try:
            with open(_recap_file, "r", encoding="utf-8") as _rf:
                last_recap_day = _rf.read().strip() or datetime.now(tz=ROME_TZ).strftime("%Y-%m-%d")
        except Exception:
            last_recap_day = datetime.now(tz=ROME_TZ).strftime("%Y-%m-%d")

        log("Avvio 🌊 v4 Engine (Breakout B1/B2/B5/B6/B5_REAL | Boost K1/K2/K2_CURVE120/K2_REAL | Frenzy F2/F2_V4 | Latency 3s)")
        def _eq_now(wk: str) -> float:
            c = conns[wk]
            # Cost basis still held: a moonbag that sold 75% keeps 25% of size_eur (the 75% is already in cash).
            op_sz = float(c.execute(
                "SELECT COALESCE(SUM(CASE WHEN token_amount_raw > 0 "
                "THEN size_eur * rem_token_raw * 1.0 / token_amount_raw ELSE size_eur END), 0.0) "
                "FROM positions WHERE status='OPEN'"
            ).fetchone()[0])
            return get_cash(c) + op_sz

        def _short_nm(lbl: str) -> str:
            if "[" in lbl and "]" in lbl:
                return lbl.split("[", 1)[1].split("]", 1)[0].strip()
            return lbl

        def _fmt_start_grp(cats: tuple[str, ...]) -> list[str]:
            out = []
            for w in WALLETS:
                if w.get("active", True) and w.get("category") in cats:
                    pnl = _eq_now(w["key"]) - START_CAPITAL
                    out.append(f"{w['icon']} <b>{w['key']}</b> {html.escape(_short_nm(w['label']))} · {pnl:+.2f}€")
            return out

        start_lines = ["🚀 <b>Paper Trader [🌊 v4] avviato</b>"]
        for hdr, cats in (
            ("💎 <b>BREAKOUT (30m)</b>", ("BREAKOUT",)),
            ("🚀 <b>BOOST &amp; COMBO (30m)</b>", ("CONFIRM", "BOOST")),
            ("🔥 <b>FRENZY v4 (15m / MB 6h)</b>", ("FRENZY",)),
            ("🌅 <b>WAKE-UP (60m · 06–12 IT)</b>", ("WAKE",)),
        ):
            grp_rows = _fmt_start_grp(cats)
            if grp_rows:
                start_lines.extend(["", hdr, *grp_rows])
        pt.send_telegram(NL.join(start_lines))

        while not _STOP_EVENT.is_set():
            now_ts = time.time()
            cycle_sell_quotes: dict[tuple[str, int], tuple[dict | None, str, str]] = {}
            try:
                # 0. Elabora eventuali ingressi shadow ritardati completati (es. B5_REAL)
                _process_shadow_delayed_entries(conns, lat_conn)

                # 1. Chiudi posizioni scadute o pendenti (isolato per singolo wallet)
                _run_step1_cycle(WALLETS, conns, lat_conn, now_ts, cycle_sell_quotes)

                # 2. Controllo SL / BE / Trailing ogni 2s (isolato per singolo wallet)
                if not _STOP_EVENT.is_set() and now_ts - last_dex_ts >= DEX_PRICE_INTERVAL:
                    last_dex_ts = now_ts
                    open_by_w: dict[str, list[str]] = {}
                    for wk, wconn in conns.items():
                        try:
                            open_by_w[wk] = [r[0] for r in wconn.execute("SELECT DISTINCT token FROM positions WHERE status='OPEN'").fetchall()]
                        except Exception as exc:
                            open_by_w[wk] = []
                            _log_wallet_step_err("step2_open", wk, exc, now_ts)
                    watch_toks = list({t for toks in open_by_w.values() for t in toks})
                    if watch_toks:
                        px_map = fetch_dex_prices(watch_toks)
                        _run_step2_cycle(WALLETS, conns, lat_conn, open_by_w, px_map, now_ts, cycle_sell_quotes)

                # 3. Scansione segnali (salta il lavoro a vuoto quando memecoins.db non ha nuovi dati)
                if not _STOP_EVENT.is_set() and now_ts - last_sig_ts >= SIGNAL_INTERVAL:
                    now_ts = time.time()  # steps 1-2 may have spent seconds on quotes
                    last_sig_ts = now_ts
                    for w in WALLETS:
                        _maybe_record_cb_shadow(w["key"], conns[w["key"]], now_ts)
                    need_scan = market_data_changed() or (now_ts - last_full_scan_ts >= SIGNAL_FALLBACK_SCAN_SEC)
                    if need_scan:
                        by_token, meta, grads_1h, avg_vol5_1h = fetch_market_data(now_ts)
                        last_full_scan_ts = now_ts
                    else:
                        by_token, meta, grads_1h, avg_vol5_1h = _MD_CACHED_RESULT

                    for addr, series in (by_token.items() if need_scan else ()):
                        if _STOP_EVENT.is_set():
                            break
                        last = series[-1]
                        tmeta = meta.get(addr, {})
                        sym = tmeta.get("symbol", addr[:6])

                        # A) Motore BREAKOUT (B1 Core / B2 Clean / B3 Clean BE35) — age <= 8.5m
                        ok_b, sig_b = pt.check_n1_signal(series, start_ts, now_ts)
                        if ok_b and 25000.0 <= sig_b["liq"] <= 60000.0 and sig_b["avg_trade"] <= 300.0:
                            age_b = last.get("age")
                            mint_ok = tmeta.get("mint_revoked") in (1, True, "1", "true", "True")
                            freeze_ok = tmeta.get("freeze_revoked") in (1, True, "1", "true", "True")
                            if age_b is not None and age_b <= 8.5 and mint_ok and freeze_ok:
                                vl_b = (last["vol5"] / sig_b["liq"]) if sig_b["liq"] > 0 else 0.0
                                hour_it = datetime.fromtimestamp(now_ts, tz=ROME_TZ).hour
                                if vl_b >= 1.0 and sig_b["buy_ratio"] <= 0.85:
                                    if 6 <= hour_it < 12:
                                        _record_near_miss(
                                            "BREAKOUT", "NO_AM_06_12", addr, sym, now_ts,
                                            entry_px=float(last.get("px") or 0.0), liq_usd=sig_b["liq"], vol5_usd=last["vol5"],
                                            avg_trade=sig_b["avg_trade"], buy_ratio=sig_b["buy_ratio"], age_min=age_b, grads_1h=grads_1h,
                                        )
                                    if grads_1h < 25:
                                        _record_near_miss(
                                            "BREAKOUT", "GRAD_H_LT_25", addr, sym, now_ts,
                                            entry_px=float(last.get("px") or 0.0), liq_usd=sig_b["liq"], vol5_usd=last["vol5"],
                                            avg_trade=sig_b["avg_trade"], buy_ratio=sig_b["buy_ratio"], age_min=age_b, grads_1h=grads_1h,
                                        )
                                elig_b = []
                                size_map_b: dict[str, float] = {}
                                for w in WALLETS:
                                    if w.get("category") != "BREAKOUT" or not w.get("active", True):
                                        continue
                                    if w.get("clean") and (vl_b < 1.0 or sig_b["buy_ratio"] > 0.85):
                                        continue
                                    if w.get("no_am") and 6 <= hour_it < 12:
                                        continue
                                    if w.get("shadow_delay"):
                                        with _SHADOW_LOCK:
                                            if (w["key"], addr) in _PENDING_SHADOW_KEYS:
                                                continue
                                    if w.get("size_mode") == "am_vl":
                                        sz_w = 5.0 if (6 <= hour_it < 12) else (15.0 if vl_b >= 2.0 else 10.0)
                                    else:
                                        sz_w = 10.0
                                    c = conns[w["key"]]
                                    if not c.execute("SELECT 1 FROM positions WHERE token=? LIMIT 1", (addr,)).fetchone() and get_cash(c) >= sz_w:
                                        elig_b.append(w)
                                        size_map_b[w["key"]] = sz_w
                                if elig_b:
                                    _execute_open_group(elig_b, conns, lat_conn, addr, sym, sig_b, last, now_ts, HOLD_SECONDS_BREAKOUT, grads_1h, avg_vol5_1h, size_map=size_map_b)
                                if vl_b >= 1.0 and sig_b["buy_ratio"] <= 0.85 and addr not in _PENDING_CONFIRM:
                                    has_c = any(
                                        w.get("category") == "CONFIRM" and w.get("active", True)
                                        and not conns[w["key"]].execute("SELECT 1 FROM positions WHERE token=? LIMIT 1", (addr,)).fetchone()
                                        and get_cash(conns[w["key"]]) >= 10.0
                                        for w in WALLETS
                                    )
                                    if has_c and float(last.get("px") or 0.0) > 0:
                                        _PENDING_CONFIRM[addr] = {"t0": now_ts, "px0": float(last["px"]), "sym": sym}
                                        log(f"CONFIRM_QUEUE {sym} px0={float(last['px']):.8f} liq={sig_b['liq']:.0f}")

                        # B) Motore FRENZY 3.4 (F1/F3 Core Ver+Age>=10m | F2 NoAge | F4 NoVer)
                        ok_f33, sig_f33 = check_frenzy_signal(
                            series, tmeta, start_ts, now_ts,
                            req_dp=False, dp_max_sec=0.0, br_min=0.55, br_max=0.75, vl_min=0.0, mc_max=100000.0,
                            liq_min=15000.0, avgtx_min=30.0, age_min=0.0, req_veritas=False, strict_rc=True,
                        )
                        if ok_f33:
                            elig_f33 = []
                            for w in WALLETS:
                                if w.get("category") != "FRENZY" or not w.get("active", True):
                                    continue
                                fm = w.get("frenzy_mode")
                                if fm == "w33_core":
                                    if not (sig_f33["veritas_ok"] and sig_f33["age"] >= 10.0):
                                        continue
                                elif fm == "w33_noage":
                                    if not sig_f33["veritas_ok"]:
                                        continue
                                elif fm == "w33_nover":
                                    if sig_f33["age"] < 10.0:
                                        continue
                                else:
                                    continue
                                c = conns[w["key"]]
                                if c.execute("SELECT 1 FROM positions WHERE token=? LIMIT 1", (addr,)).fetchone() or get_cash(c) < 10.0:
                                    continue
                                block_dng_sec = w.get("block_snow_dng_sec")
                                if block_dng_sec and _has_recent_snow_dangerous(addr, now_ts, float(block_dng_sec)):
                                    log(f"{w['key']} SKIP {sym} SNOW_DNG_30M")
                                    _record_near_miss(
                                        "FRENZY", "SNOW_DNG_30M", addr, sym, now_ts,
                                        entry_px=float(last.get("px") or 0.0), liq_usd=sig_f33["liq"], vol5_usd=last.get("vol5"),
                                        avg_trade=sig_f33["avg_trade"], buy_ratio=sig_f33["buy_ratio"], age_min=last.get("age"),
                                        grads_1h=grads_1h,
                                    )
                                    continue
                                elig_f33.append(w)
                            if elig_f33:
                                _execute_open_group(elig_f33, conns, lat_conn, addr, sym, sig_f33, last, now_ts, HOLD_SECONDS_FRENZY, grads_1h, avg_vol5_1h)

                        # E) Motore BOOST (K1): has_boost + dt_boost<=120s + M/F OK + Age<=15m + Liq>=20k + BuyR>=55%
                        if tmeta.get("has_boost") and tmeta.get("first_boost_utc"):
                            fb_ts = pt.parse_ts(tmeta.get("first_boost_utc"))
                            ts_last = float(last.get("ts") or 0.0)
                            if fb_ts >= start_ts and 0.0 <= (now_ts - fb_ts) <= 120.0 and (now_ts - ts_last) <= 120.0:
                                age_k = last.get("age")
                                liq_k = float(last.get("liq") or 0.0)
                                tx_k = float(last.get("txns5") or 0.0)
                                br_k = (float(last.get("buys5") or 0.0) / tx_k) if tx_k > 0 else 0.0
                                vol_k = float(last.get("vol5") or 0.0)
                                mk_ok = tmeta.get("mint_revoked") in (1, True, "1", "true", "True")
                                fk_ok = tmeta.get("freeze_revoked") in (1, True, "1", "true", "True")
                                if mk_ok and fk_ok and age_k is not None and age_k <= 15.0 and liq_k >= 20000.0 and br_k >= 0.55:
                                    elig_k = []
                                    for w in WALLETS:
                                        if w.get("category") == "BOOST" and w.get("active", True) and w.get("boost_mode", "young") == "young":
                                            ck = conns[w["key"]]
                                            if not ck.execute("SELECT 1 FROM positions WHERE token=? LIMIT 1", (addr,)).fetchone() and get_cash(ck) >= 10.0:
                                                elig_k.append(w)
                                    if elig_k:
                                        sig_k = {"liq": liq_k, "avg_trade": (vol_k / tx_k) if tx_k > 0 else 0.0, "buy_ratio": br_k}
                                        _execute_open_group(elig_k, conns, lat_conn, addr, sym, sig_k, last, now_ts, HOLD_SECONDS_BREAKOUT, grads_1h, avg_vol5_1h)

                        # E2) Motore BOOST Combo (K2): has_boost + dex_paid + dt<=180s + M/F OK + Liq>=20k + BuyR>=55%
                        if tmeta.get("has_boost") and tmeta.get("first_boost_utc") and tmeta.get("dex_paid") and tmeta.get("first_dex_paid_utc"):
                            fb_ts2 = pt.parse_ts(tmeta.get("first_boost_utc"))
                            dp_ts2 = pt.parse_ts(tmeta.get("first_dex_paid_utc"))
                            trig_ts2 = max(fb_ts2, dp_ts2)
                            ts_last2 = float(last.get("ts") or 0.0)
                            if fb_ts2 > 0.0 and dp_ts2 > 0.0 and trig_ts2 >= start_ts and 0.0 <= (now_ts - trig_ts2) <= 180.0 and (now_ts - ts_last2) <= 120.0:
                                liq_k2 = float(last.get("liq") or 0.0)
                                tx_k2 = float(last.get("txns5") or 0.0)
                                br_k2 = (float(last.get("buys5") or 0.0) / tx_k2) if tx_k2 > 0 else 0.0
                                vol_k2 = float(last.get("vol5") or 0.0)
                                mk_ok2 = tmeta.get("mint_revoked") in (1, True, "1", "true", "True")
                                fk_ok2 = tmeta.get("freeze_revoked") in (1, True, "1", "true", "True")
                                if mk_ok2 and fk_ok2 and liq_k2 >= 20000.0 and br_k2 >= 0.55:
                                    elig_k2 = []
                                    for w in WALLETS:
                                        if w.get("category") == "BOOST" and w.get("active", True) and w.get("boost_mode") == "combo":
                                            min_curve = w.get("min_curve_sec")
                                            if min_curve is not None and not _passes_curve_filter(tmeta, float(min_curve)):
                                                continue
                                            if w.get("shadow_delay"):
                                                with _SHADOW_LOCK:
                                                    if (w["key"], addr) in _PENDING_SHADOW_KEYS:
                                                        continue
                                            ck2 = conns[w["key"]]
                                            if not ck2.execute("SELECT 1 FROM positions WHERE token=? LIMIT 1", (addr,)).fetchone() and get_cash(ck2) >= 10.0:
                                                elig_k2.append(w)
                                    if elig_k2:
                                        sig_k2 = {"liq": liq_k2, "avg_trade": (vol_k2 / tx_k2) if tx_k2 > 0 else 0.0, "buy_ratio": br_k2}
                                        _execute_open_group(elig_k2, conns, lat_conn, addr, sym, sig_k2, last, now_ts, HOLD_SECONDS_BREAKOUT, grads_1h, avg_vol5_1h)

                    # F) Motore WAKE-UP (W1_WAKE: Dormancy -> Wake-Up, 2h-12h, 06-12 Europe/Rome, TP3x / SL25 / 60m)
                    if need_scan and not _STOP_EVENT.is_set():
                        wake_wallets = [w for w in WALLETS if w.get("category") == "WAKE" and w.get("active", True)]
                        if wake_wallets:
                            prune_wake_outside_seen(now_ts)
                            wake_pre = [a for a, ser in by_token.items() if _wake_series_prefilter(ser, now_ts)]
                            if wake_pre:
                                wake_meta = _fetch_wake_token_meta(wake_pre)
                                for w_addr in wake_pre:
                                    if _STOP_EVENT.is_set():
                                        break
                                    w_ser = by_token.get(w_addr)
                                    w_tm = wake_meta.get(w_addr)
                                    if not w_ser or not w_tm:
                                        continue
                                    w_last = w_ser[-1]
                                    w_sym = w_tm.get("symbol", w_addr[:6])
                                    ok_w, sig_w = check_wake_signal(w_ser, w_tm, now_ts)
                                    if not ok_w:
                                        if sig_w.get("reason") == "WAKE_OUTSIDE_06_12" and w_addr not in _WAKE_OUTSIDE_SEEN:
                                            _WAKE_OUTSIDE_SEEN[w_addr] = now_ts
                                            _record_near_miss(
                                                "WAKE", "WAKE_OUTSIDE_06_12", w_addr, w_sym, now_ts,
                                                entry_px=float(w_last.get("px") or 0.0), liq_usd=sig_w.get("liq"),
                                                vol5_usd=w_last.get("vol5"), avg_trade=sig_w.get("avg_trade"),
                                                buy_ratio=sig_w.get("buy_ratio"), age_min=sig_w.get("age"),
                                                grads_1h=grads_1h,
                                            )
                                        continue
                                    elig_w = [
                                        w for w in wake_wallets
                                        if not conns[w["key"]].execute("SELECT 1 FROM positions WHERE token=? LIMIT 1", (w_addr,)).fetchone()
                                        and get_cash(conns[w["key"]]) >= 10.0
                                    ]
                                    if elig_w:
                                        w_last_adj = dict(w_last, age=sig_w["age"])
                                        _execute_open_group(elig_w, conns, lat_conn, w_addr, w_sym, sig_w, w_last_adj, now_ts, HOLD_SECONDS_WAKE, grads_1h, avg_vol5_1h)

                    # D) Motore CONFIRM (C1): verifica coda t+3m (180s-240s)
                    for c_addr, c_info in list(_PENDING_CONFIRM.items()):
                        if _STOP_EVENT.is_set():
                            break
                        c_el = now_ts - c_info["t0"]
                        if c_el > 240.0:
                            _PENDING_CONFIRM.pop(c_addr, None)
                            continue
                        if c_el < 180.0:
                            continue
                        c_ser = by_token.get(c_addr)
                        if not c_ser:
                            continue
                        c_last = c_ser[-1]
                        c_ts = float(c_last.get("ts") or 0.0)
                        if c_ts <= c_info["t0"] or (now_ts - c_ts) > 120.0:
                            continue  # no snapshot after the queue time yet, or a stale one
                        c_px = float(c_last.get("px") or 0.0)
                        c_liq = float(c_last.get("liq") or 0.0)
                        c_tx = float(c_last.get("txns5") or 0.0)
                        c_buys = float(c_last.get("buys5") or 0.0)
                        c_vol = float(c_last.get("vol5") or 0.0)
                        c_br = (c_buys / c_tx) if c_tx > 0 else 0.0
                        c_chg = ((c_px / c_info["px0"]) - 1.0) if c_info["px0"] > 0 else -1.0
                        if c_chg >= 0.05 and c_liq >= 25000.0 and 0.60 <= c_br <= 0.85:
                            _PENDING_CONFIRM.pop(c_addr, None)
                            elig_c = []
                            for w in WALLETS:
                                if w.get("category") == "CONFIRM" and w.get("active", True):
                                    cc = conns[w["key"]]
                                    if not cc.execute("SELECT 1 FROM positions WHERE token=? LIMIT 1", (c_addr,)).fetchone() and get_cash(cc) >= 10.0:
                                        elig_c.append(w)
                            if elig_c:
                                sig_c = {"liq": c_liq, "avg_trade": (c_vol / c_tx) if c_tx > 0 else 0.0, "buy_ratio": c_br}
                                _execute_open_group(elig_c, conns, lat_conn, c_addr, c_info["sym"], sig_c, c_last, now_ts, HOLD_SECONDS_BREAKOUT, grads_1h, avg_vol5_1h)

                _flush_unified_closes(conns, now_ts)

                # 4. Risorse VM + riepilogo giornaliero
                if not _STOP_EVENT.is_set() and now_ts - last_vm_ts >= VM_CHECK_INTERVAL:
                    last_vm_ts = now_ts
                    last_vm_alert = check_vm_resources(last_vm_alert, now_ts)
                    cur_day = datetime.now(tz=ROME_TZ).strftime("%Y-%m-%d")
                    if cur_day != last_recap_day:
                        send_daily_recap(conns, last_recap_day)
                        last_recap_day = cur_day
                        try:
                            with open(_recap_file, "w", encoding="utf-8") as _rf:
                                _rf.write(last_recap_day)
                        except Exception:
                            pass

            except Exception as e:
                log(f"LOOP ERR: {e}")
                from tg_alerts import send_alert
                send_alert("wave2_loop_err", f"🚨 <b>ERRORE LOOP WAVE3 TRADER</b>\n<code>{html.escape(str(e)[:300])}</code>", cooldown_sec=900)

            _STOP_EVENT.wait(POLL_SECONDS)

        log("Arresto wave2_trader completato (segnale ricevuto).")
    finally:
        if conns:
            try:
                _flush_unified_closes(conns, time.time())
            except Exception:
                pass
            for c in conns.values():
                try:
                    c.close()
                except Exception:
                    pass
        if lat_conn is not None:
            with LAT_LOCK:
                try:
                    lat_conn.close()
                except Exception:
                    pass
        _close_aux_conns()
        pt._close_jup_cache_conn()
        signal.signal(signal.SIGTERM, prev_sigterm)
        signal.signal(signal.SIGINT, prev_sigint)
        _release_instance_lock(lock_file)


if __name__ == "__main__":
    main()
