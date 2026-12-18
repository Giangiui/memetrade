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
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import paper_trader as pt
from wallets_config import WALLETS

NL = chr(10)
BASE_DIR = "/home/azureuser/memecoin_bot"
SRC_DB = os.path.join(BASE_DIR, "memecoins.db")
LAT_DB = os.path.join(BASE_DIR, "wave2_latency.db")
LOCK_PATH = os.environ.get("WAVE2_LOCK_PATH", os.path.join(BASE_DIR, "wave2_trader.lock"))
EUR_USD = float(os.environ.get("EUR_USD", str(pt.EUR_USD)))
START_CAPITAL = 1000.0

HOLD_SECONDS_BREAKOUT = 30 * 60
HOLD_SECONDS_FRENZY = 15 * 60
HOLD_SECONDS_MOONBAG = 6 * 3600

SL_PCT_BREAKOUT = -25.0
BE_ARM_MULT_BREAKOUT = 1.50
BE_FLOOR_MULT_BREAKOUT = 1.05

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

_PENDING_CLOSES: list[dict] = []
_CLOSE_RETRY_STATE: dict[tuple[str, int], dict] = {}
_DEX_STATUS_CACHE: dict[str, tuple[float, tuple[str, float, float]]] = {}
_PEAK_PX: dict[tuple[str, int], float] = {}
_STOP_EVENT = threading.Event()
_W_ICONS = {"W1": "💎", "W2": "🛡️", "W3": "🔥", "W4": "🎯", "W5": "⚡", "W6": "🌙", "W7": "☄️", "W8": "🧬"}
_SEP = "──────────"


def _send_unified_open(addr: str, sym: str, sig: dict, last: dict, opened: list[dict]) -> None:
    if not opened:
        return
    tok_lbl = html.escape(str(sym or addr[:8]))
    w_parts = [f"{_W_ICONS.get(x['wk'], '')} {x['wk']} #{x['id']}: {x['sz']:.0f}€" for x in opened]
    hold_m = int((HOLD_SECONDS_BREAKOUT if all(x["wk"] in ("W1", "W2") for x in opened) else HOLD_SECONDS_FRENZY) // 60)
    lines = [
        "🚀 <b>INGRESSO [🌊 3.0]</b>",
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
            f"{em_hdr} <b>USCITA {reason} [🌊 3.0]</b>",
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
                            "FROM ticks WHERE token=? AND ts_sec>=? AND ts_sec<=? AND price_usd>0",
                            (addr, _e_ts - 2.0, _x_ts + 2.0),
                        ).fetchone()
                        if _tr and _tr[0] is not None:
                            _max_p = (_tr[0] / _e_px - 1.0) * 100.0
                            _min_p = (_tr[1] / _e_px - 1.0) * 100.0
                            _avg_p = (_tr[2] / _e_px - 1.0) * 100.0
                            _pk_r = _tconn.execute(
                                "SELECT ts_sec FROM ticks WHERE token=? AND ts_sec>=? AND ts_sec<=? AND price_usd>0 "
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
            if x["wk"] in ("W6", "W7", "W8"):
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
    if conn.execute("SELECT 1 FROM state WHERE key='cash_eur'").fetchone() is None:
        conn.execute("INSERT INTO state(key, value) VALUES('cash_eur', ?)", (f"{START_CAPITAL:.6f}",))
    conn.commit()
    return conn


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
) -> None:
    def _worker() -> None:
        try:
            time.sleep(2.0)
            q3 = pt.jupiter_quote(in_mint, out_mint, amount_raw, use_cache=False)
            q3_out = int(q3.get("outAmount", 0)) if q3 else 0
            q3_imp = _parse_impact(q3) if q3 else None
            slip = ((q0_out_raw - q3_out) / q0_out_raw) * 100.0 if (q0_out_raw > 0 and q3_out > 0) else None
            with LAT_LOCK:
                lat_conn.execute(
                    "INSERT INTO latency_logs(ts,wallet,pos_id,token,side,size_eur,q0_out_raw,q0_impact_pct,q3_out_raw,q3_impact_pct,slippage_3s_pct) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (time.time(), wallet_key, pos_id, token, side, size_eur, q0_out_raw, q0_impact, q3_out, q3_imp, slip),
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
            "entry_impact_pct,grads_1h,avg_vol5_1h) VALUES(?,?,'OPEN',?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                addr, sym, now_ts, exit_due_ts, sz, entry_px_jup,
                tok_raw, tok_raw, liq, vol5, avg_trade,
                buy_ratio, age, imp, grads_1h, avg_vol5_1h,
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
    """Vende 75% della posizione W6 e lascia il 25% libero fino a 6h."""
    if sell_raw <= 0 or got_eur < 0:
        return False
    with _wallet_tx(conn):
        cur = conn.execute(
            "UPDATE positions SET rem_token_raw = rem_token_raw - ?, "
            "realized_eur = COALESCE(realized_eur, 0.0) + ?, t1_done = 1, exit_due_ts = ? "
            "WHERE id = ? AND status = 'OPEN' AND COALESCE(t1_done, 0) = 0 AND rem_token_raw >= ?",
            (sell_raw, got_eur, new_exit_due_ts, pos_id, sell_raw),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return False
        set_cash(conn, get_cash(conn) + got_eur, commit=False)
    return True


def _try_moonbag_75(
    wcfg: dict,
    conn: sqlite3.Connection,
    lat_conn: sqlite3.Connection,
    row: tuple,
    now_ts: float,
    trigger_reason: str,
) -> bool:
    """Se W6 e' in profitto, incassa 75% ed estende 25% a 6h. Ritorna True se gestito."""
    pos_id, token, sym, size_eur, entry_px, rem_raw, realized_eur = row
    rem_int = int(rem_raw or 0)
    sell_raw = int(rem_int * 0.75)
    if sell_raw <= 0 or entry_px <= 0:
        return False
    q = pt.jupiter_quote(token, pt.USDC_MINT, sell_raw, use_cache=False)
    if not q or int(q.get("outAmount", 0)) <= 0:
        return False
    out_raw = int(q["outAmount"])
    jup_px = (out_raw / 1e6) / (sell_raw / 1e6)
    if jup_px <= entry_px:
        return False
    got_eur = (out_raw / 1e6) / EUR_USD
    pr = conn.execute("SELECT entry_ts FROM positions WHERE id=?", (pos_id,)).fetchone()
    entry_ts = float(pr[0]) if pr else now_ts
    new_due = entry_ts + HOLD_SECONDS_MOONBAG
    if _apply_moonbag_75(conn, pos_id, sell_raw, got_eur, new_due):
        schedule_latency_check(
            lat_conn, wcfg["key"], pos_id, token, "MB75", size_eur * 0.75,
            token, pt.USDC_MINT, sell_raw, out_raw, _parse_impact(q),
        )
        chg = ((jup_px / entry_px) - 1.0) * 100.0
        wk_ico = _W_ICONS.get(wcfg["key"], "🌙")
        mb_mode = "TRAIL -35%@+200% (6h)" if wcfg["key"] in ("W7", "W8") else "libero fino a 6h"
        log(f"{wcfg['key']} MOONBAG_75 ({trigger_reason}) #{pos_id} {sym} +{got_eur:.2f}e ({chg:+.1f}%) | 25% {mb_mode}")
        pt.send_telegram(NL.join([
            f"{wk_ico} <b>MOONBAG 75% ({html.escape(trigger_reason)}) [🌊 3.0]</b>",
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


def record_circuit_breaker_shadow(conn: sqlite3.Connection, now_ts: float) -> tuple[bool, str]:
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


def fetch_market_data(now_ts: float) -> tuple[dict[str, list[dict]], dict[str, dict], int, float]:
    conn = sqlite3.connect(f"file:{SRC_DB}?mode=ro", uri=True, timeout=8)
    cutoff_iso = datetime.fromtimestamp(now_ts - 4 * 3600, tz=timezone.utc).isoformat()
    snaps = conn.execute(
        "SELECT token_address, collected_at_utc, dex_id, price_usd, liquidity_usd, market_cap, "
        "volume_m5, buys_m5, sells_m5, age_minutes "
        "FROM snapshots WHERE collected_at_utc >= ? ORDER BY id ASC",
        (cutoff_iso,),
    ).fetchall()

    by_token: dict[str, list[dict]] = {}
    for addr, ts_raw, dex_id, px, liq, mc, vol5, b5, s5, age in snaps:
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

    tok_rows = conn.execute(
        "SELECT token_address, symbol, first_seen_utc, source, rugcheck_score, mint_revoked, freeze_revoked, risks_summary, dex_paid, first_dex_paid_utc "
        "FROM tokens WHERE last_seen_utc >= ?",
        (cutoff_iso,),
    ).fetchall()

    meta: dict[str, dict] = {}
    one_h_ago = now_ts - 3600.0
    grad_addrs = []
    for addr, sym, fseen, src, rc, mr, fr, risks, dp, dp_utc in tok_rows:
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
        }
        if src == "pumpfun_grad" and f_ts >= one_h_ago:
            grad_addrs.append(str(addr))

    conn.close()
    grad_vols = [by_token[a][0]["vol5"] for a in grad_addrs if a in by_token and by_token[a]]
    avg_vol5_1h = (sum(grad_vols) / len(grad_vols)) if grad_vols else 0.0
    return by_token, meta, len(grad_addrs), avg_vol5_1h


def fetch_dex_prices(tokens: list[str]) -> dict[str, float]:
    out: dict[str, float] = {}
    if not tokens:
        return out
    for i in range(0, len(tokens), 25):
        batch = ",".join(tokens[i:i + 25])
        url = f"https://api.dexscreener.com/latest/dex/tokens/{batch}"
        req = urllib.request.Request(url, headers={"User-Agent": "wave3-trader/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            best: dict[str, tuple[float, float]] = {}
            for p in data.get("pairs") or []:
                addr = (p.get("baseToken") or {}).get("address")
                px = float(p.get("priceUsd") or 0.0)
                liq = float((p.get("liquidity") or {}).get("usd") or 0.0)
                if addr and px > 0 and (addr not in best or liq > best[addr][0]):
                    best[addr] = (liq, px)
            for addr, (_, px) in best.items():
                out[addr] = px
        except Exception:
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
    if age is None or age > 30.0:
        return False, {"reason": "age"}
    liq = float(last.get("liq") or 0.0)
    vol5 = float(last.get("vol5") or 0.0)
    txns = int(last.get("txns5") or 0)
    buys = int(last.get("buys5") or 0)
    mc = float(last.get("mc") or 0.0)
    if liq < 10000.0:
        return False, {"reason": "liq"}
    if vol5 < 15000.0:
        return False, {"reason": "vol5"}
    if txns < 150:
        return False, {"reason": "txns"}
    if vl_min > 0.0 and (vol5 / liq) < vl_min:
        return False, {"reason": "vl_low"}
    avg_trade = vol5 / txns
    buy_ratio = buys / txns
    if not (20.0 <= avg_trade <= 120.0):
        return False, {"reason": "avgtx"}
    if not (br_min <= buy_ratio <= br_max):
        return False, {"reason": "buyr"}
    if mc > mc_max:
        return False, {"reason": "mc_high"}
    if mc > 0 and (liq / mc) > 1.0:
        return False, {"reason": "liq_mc"}
    if len(series) >= 2:
        cur_px = float(last.get("px") or 0.0)
        prev_px = float(series[-2].get("px") or 0.0)
        if cur_px > 0 and prev_px > 0 and cur_px <= prev_px:
            return False, {"reason": "not_up"}
    if tmeta.get("mint_revoked") == 0 or tmeta.get("freeze_revoked") == 0:
        return False, {"reason": "mf"}
    rc = tmeta.get("rc")
    if rc is not None and float(rc) > 15.0:
        return False, {"reason": "rc_high"}
    rlow = (tmeta.get("risks") or "").lower()
    if any(k in rlow for k in ("low liquidity", "copycat token", "creator history of rugged")):
        return False, {"reason": "toxic_rc"}
    return True, {"liq": liq, "avg_trade": avg_trade, "buy_ratio": buy_ratio}


def _confirm_jup_sl_pct(token: str, rem_raw: int, entry_px: float) -> float | None:
    rem_int = int(rem_raw or 0)
    if rem_int <= 0 or not entry_px or entry_px <= 0:
        return None
    q = pt.jupiter_quote(token, pt.USDC_MINT, rem_int, use_cache=False)
    if not q or int(q.get("outAmount", 0)) <= 0:
        return None
    jup_px = (int(q["outAmount"]) / 1e6) / (rem_int / 1e6)
    return ((jup_px / entry_px) - 1.0) * 100.0


def maybe_sl_breakout(w_cfg: dict, conn, lat_conn, px_map: dict, now_ts: float) -> None:
    """W1 & W2: SL -25% + BE +5% armato a +50%."""
    wk = w_cfg["key"]
    rows = conn.execute(
        "SELECT id, token, symbol, size_eur, entry_px, rem_token_raw, realized_eur "
        "FROM positions WHERE status='OPEN'"
    ).fetchall()
    open_ids = {r[0] for r in rows}
    for k in list(_PEAK_PX.keys()):
        if k[0] == wk and k[1] not in open_ids:
            _PEAK_PX.pop(k, None)

    for row in rows:
        pos_id, token, sym, sz, entry_px, rem_raw, realized_eur = row
        if (wk, pos_id) in _CLOSE_RETRY_STATE:
            continue
        cur_px = px_map.get(token)
        if not cur_px or not entry_px or entry_px <= 0:
            continue
        pk_key = (wk, pos_id)
        prev_peak = _PEAK_PX.get(pk_key, entry_px)
        chg_pct = ((cur_px / entry_px) - 1.0) * 100.0
        if cur_px > prev_peak:
            if cur_px >= entry_px * BE_ARM_MULT_BREAKOUT and prev_peak < entry_px * BE_ARM_MULT_BREAKOUT:
                jup_chg = _confirm_jup_sl_pct(token, rem_raw, entry_px)
                jup_px = entry_px * (1.0 + jup_chg / 100.0) if jup_chg is not None else None
                if jup_px is None or jup_px < entry_px * BE_ARM_MULT_BREAKOUT:
                    peak_px = prev_peak
                else:
                    peak_px = max(prev_peak, jup_px)
            else:
                peak_px = cur_px
        else:
            peak_px = prev_peak
        _PEAK_PX[pk_key] = peak_px

        if peak_px >= entry_px * BE_ARM_MULT_BREAKOUT and cur_px <= entry_px * BE_FLOOR_MULT_BREAKOUT:
            jup_chg = _confirm_jup_sl_pct(token, rem_raw, entry_px)
            jup_px = entry_px * (1.0 + jup_chg / 100.0) if jup_chg is not None else None
            if jup_px is None or jup_px > entry_px * BE_FLOOR_MULT_BREAKOUT:
                continue
            log(f"{wk} BE_50 #{pos_id} {sym} chg={chg_pct:.1f}% jup={jup_chg:.1f}%")
            _PEAK_PX.pop(pk_key, None)
            close_full_position(w_cfg, conn, lat_conn, row, now_ts, "BE_50")
            continue

        if chg_pct <= SL_PCT_BREAKOUT:
            jup_chg = _confirm_jup_sl_pct(token, rem_raw, entry_px)
            if jup_chg is None or jup_chg > SL_PCT_BREAKOUT:
                continue
            log(f"{wk} SL_25 #{pos_id} {sym} dex={chg_pct:.1f}% jup={jup_chg:.1f}%")
            _PEAK_PX.pop(pk_key, None)
            close_full_position(w_cfg, conn, lat_conn, row, now_ts, "SL_25")


def maybe_sl_frenzy(
    w_cfg: dict,
    conn,
    lat_conn,
    px_map: dict,
    now_ts: float,
    use_trail: bool = True,
    moonbag: bool = False,
    mb_trail: bool = False,
) -> None:
    """W3/W5: SL -20% + TRAIL -25%@+35% | W4: solo SL -20% | W6: come W3 ma 75% Moonbag se in profitto."""
    wk = w_cfg["key"]
    rows = conn.execute(
        "SELECT id, token, symbol, size_eur, entry_px, rem_token_raw, realized_eur, COALESCE(t1_done, 0) "
        "FROM positions WHERE status='OPEN'"
    ).fetchall()
    open_ids = {r[0] for r in rows}
    for k in list(_PEAK_PX.keys()):
        if k[0] == wk and k[1] not in open_ids:
            _PEAK_PX.pop(k, None)

    for full_row in rows:
        pos_id, token, sym, sz, entry_px, rem_raw, realized_eur, t1_done = full_row
        if moonbag and t1_done:
            if not mb_trail:
                continue  # W6: 25% residuo libero fino a 6h
            if (wk, pos_id) in _CLOSE_RETRY_STATE:
                continue
            cur_px = px_map.get(token)
            if not cur_px or not entry_px or entry_px <= 0:
                continue
            row = full_row[:7]
            pk_key = (wk, pos_id)
            prev_peak = _PEAK_PX.get(pk_key, entry_px)
            if cur_px > prev_peak:
                if cur_px >= entry_px * MOONBAG_TRAIL_ARM_MULT:
                    jup_chg = _confirm_jup_sl_pct(token, rem_raw, entry_px)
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
            if peak_px >= entry_px * MOONBAG_TRAIL_ARM_MULT:
                dd_peak = ((cur_px / peak_px) - 1.0) * 100.0
                if dd_peak <= MOONBAG_TRAIL_DD_PCT:
                    jup_chg = _confirm_jup_sl_pct(token, rem_raw, entry_px)
                    jup_px = entry_px * (1.0 + jup_chg / 100.0) if jup_chg is not None else None
                    jup_dd = ((jup_px / peak_px) - 1.0) * 100.0 if jup_px is not None else None
                    if jup_dd is not None and jup_dd <= MOONBAG_TRAIL_DD_PCT:
                        log(f"{wk} MB_TRAIL35 #{pos_id} {sym} dd_peak={dd_peak:.1f}% jup_dd={jup_dd:.1f}%")
                        _PEAK_PX.pop(pk_key, None)
                        close_full_position(w_cfg, conn, lat_conn, row, now_ts, "MB_TRAIL35")
            continue
        if (wk, pos_id) in _CLOSE_RETRY_STATE:
            continue
        cur_px = px_map.get(token)
        if not cur_px or not entry_px or entry_px <= 0:
            continue
        row = full_row[:7]
        pk_key = (wk, pos_id)
        prev_peak = _PEAK_PX.get(pk_key, entry_px)
        chg_pct = ((cur_px / entry_px) - 1.0) * 100.0
        if use_trail:
            if cur_px > prev_peak:
                if cur_px >= entry_px * TRAIL_ARM_MULT_FRENZY:
                    jup_chg = _confirm_jup_sl_pct(token, rem_raw, entry_px)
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

        if chg_pct <= SL_PCT_FRENZY:
            jup_chg = _confirm_jup_sl_pct(token, rem_raw, entry_px)
            if jup_chg is None or jup_chg > SL_PCT_FRENZY:
                continue
            log(f"{wk} SL_20 #{pos_id} {sym} dex={chg_pct:.1f}% jup={jup_chg:.1f}%")
            _PEAK_PX.pop(pk_key, None)
            close_full_position(w_cfg, conn, lat_conn, row, now_ts, "SL_20")
            continue

        if use_trail and peak_px >= entry_px * TRAIL_ARM_MULT_FRENZY:
            dd_peak = ((cur_px / peak_px) - 1.0) * 100.0
            if dd_peak <= TRAIL_DD_PCT_FRENZY:
                jup_chg = _confirm_jup_sl_pct(token, rem_raw, entry_px)
                jup_px = entry_px * (1.0 + jup_chg / 100.0) if jup_chg is not None else None
                jup_dd = ((jup_px / peak_px) - 1.0) * 100.0 if jup_px is not None else None
                if jup_dd is None or jup_dd > TRAIL_DD_PCT_FRENZY:
                    continue
                log(f"{wk} TRAIL_25 #{pos_id} {sym} chg={chg_pct:.1f}% dd_peak={dd_peak:.1f}% jup_dd={jup_dd:.1f}%")
                _PEAK_PX.pop(pk_key, None)
                if moonbag and _try_moonbag_75(w_cfg, conn, lat_conn, row, now_ts, "TRAIL_25"):
                    continue
                close_full_position(w_cfg, conn, lat_conn, row, now_ts, "TRAIL_25")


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
        with urllib.request.urlopen(req, timeout=6) as resp:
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


def close_full_position(
    wcfg: dict,
    conn: sqlite3.Connection,
    lat_conn: sqlite3.Connection,
    row: tuple,
    now_ts: float,
    reason: str,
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

    q, err_kind, err_detail = pt.jupiter_quote_ex(token, pt.USDC_MINT, rem_int, use_cache=False)
    if q and int(q.get("outAmount", 0)) > 0:
        out_usdc_raw = int(q["outAmount"])
        impact = _parse_impact(q)
        final_eur = (out_usdc_raw / 1e6) / EUR_USD
        exit_px = (out_usdc_raw / 1e6) / (rem_int / 1e6)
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
                final_eur = max(0.0, ((rem_int / 1e6) * dex_px / EUR_USD) * (1.0 - pt.FALLBACK_FRICTION))
                return _commit_position_close(wcfg, conn, pos_id, token, sym, size_eur, realized_eur, final_eur, dex_px, now_ts, f"{base_reason}_DEXFB")
            if is_dead_pool:
                return _commit_position_close(wcfg, conn, pos_id, token, sym, size_eur, realized_eur, 0.0, 0.0, now_ts, f"{base_reason}_RUG")
        if err_kind == "no_route" and dex_st == "ok" and not is_dead_pool and elapsed_fail >= CLOSE_NOROUTE_MAX_SEC:
            final_eur = max(0.0, ((rem_int / 1e6) * dex_px / EUR_USD) * (1.0 - pt.FALLBACK_FRICTION))
            return _commit_position_close(wcfg, conn, pos_id, token, sym, size_eur, realized_eur, final_eur, dex_px, now_ts, f"{base_reason}_DEXFB")

    backoff = min(CLOSE_RETRY_MAX_BACKOFF_SEC, CLOSE_RETRY_BASE_SEC * (2 ** min(rstate["attempts"] - 1, 3)))
    delay = backoff + random.uniform(0.5, 2.0)
    rstate["next_retry_ts"] = now_ts + delay
    log(f"{wk} CLOSE_DEFER #{pos_id} {sym} ({base_reason}) err={err_kind}({err_detail}) att={rstate['attempts']} retry={delay:.1f}s")
    return False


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
    q_rt = pt.jupiter_quote(addr, pt.USDC_MINT, tok_raw_10, use_cache=False)
    if not q_rt:
        log(f"SKIP {sym} round-trip sell failed")
        return
    back_usdc = int(q_rt.get("outAmount", 0))
    if back_usdc < base_usdc_raw * (1.0 - MAX_ROUNDTRIP_LOSS):
        log(f"SKIP {sym} round-trip loss={(1 - back_usdc/base_usdc_raw)*100:.1f}%")
        return

    imp_10 = _parse_impact(q_buy)
    entry_px_jup = (10.0 * EUR_USD) / (tok_raw_10 / 1e6)
    opened_entries = []
    for w in eligible:
        wk = w["key"]
        pos_id = _open_position_atomic(
            conns[wk], addr, sym, now_ts, now_ts + hold_sec, 10.0, entry_px_jup,
            tok_raw_10, sig["liq"], last["vol5"], sig["avg_trade"],
            sig["buy_ratio"], last.get("age"), imp_10, grads_1h, avg_vol5_1h,
        )
        if pos_id is None:
            continue
        schedule_latency_check(
            lat_conn, wk, pos_id, addr, "BUY", 10.0,
            pt.USDC_MINT, addr, base_usdc_raw, tok_raw_10, imp_10,
        )
        log(f"{wk} OPEN #{pos_id} {sym} sz=10e px={entry_px_jup:.8f} imp={imp_10:.2f}% age={last.get('age')}")
        opened_entries.append({"wk": wk, "id": pos_id, "sz": 10.0})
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


def send_daily_recap(conns: dict[str, sqlite3.Connection], day_label: str) -> None:
    try:
        day_start = datetime.strptime(day_label, "%Y-%m-%d").replace(tzinfo=ROME_TZ).timestamp()
    except Exception:
        day_start = datetime.now(ROME_TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    lines = [f"📊 <b>RIEPILOGO 🌊 3.0 ({html.escape(day_label)})</b>"]
    tot_n, tot_pnl, tot_wins_w, tot_rugs = 0, 0.0, 0.0, 0
    for w in WALLETS:
        c = conns.get(w["key"])
        if c is None:
            continue
        n, pnl, wr, rugs = wallet_closed_summary(c, since_ts=day_start)
        avg = (pnl / n) if n > 0 else 0.0
        tot_n += n
        tot_pnl += pnl
        tot_wins_w += (wr / 100.0) * n
        tot_rugs += rugs
        if n == 0:
            lines.append(f"{w['icon']} <b>{html.escape(w['label'])}</b>: N=0 · <i>nessun trade</i>")
        else:
            lines.append(f"{w['icon']} <b>{html.escape(w['label'])}</b>: N={n} | PnL {pnl:+.2f}€ ({avg:+.2f}/t) | WR {wr:.1f}% | Rug {rugs}")
    tot_avg = (tot_pnl / tot_n) if tot_n > 0 else 0.0
    tot_wr = (tot_wins_w / tot_n * 100.0) if tot_n > 0 else 0.0
    tot_dot = "🟢" if tot_pnl > 0 else ("🔴" if tot_pnl < 0 else "⚪")
    lines.append(_SEP)
    lines.append(f"{tot_dot} <b>TOTALE</b>: N={tot_n} | PnL <b>{tot_pnl:+.2f}€</b> ({tot_avg:+.2f}/t) | WR {tot_wr:.1f}% | Rug {tot_rugs}")
    pt.send_telegram(NL.join(lines))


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
        last_sig_ts = 0.0
        last_dex_ts = 0.0
        last_vm_ts = 0.0
        last_vm_alert = 0.0
        _recap_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".last_recap_day")
        try:
            with open(_recap_file, "r", encoding="utf-8") as _rf:
                last_recap_day = _rf.read().strip() or datetime.now(tz=ROME_TZ).strftime("%Y-%m-%d")
        except Exception:
            last_recap_day = datetime.now(tz=ROME_TZ).strftime("%Y-%m-%d")

        log("Avvio 🌊 3.0 Engine (W1-W2 Breakout Cap 30m | W3-W6 Frenzy 15m + Moonbag 6h | Latency 3s)")
        def _eq_now(wk: str) -> float:
            c = conns[wk]
            op_sz = float(c.execute("SELECT COALESCE(SUM(size_eur), 0.0) FROM positions WHERE status='OPEN'").fetchone()[0])
            return get_cash(c) + op_sz

        pt.send_telegram(NL.join([
            "🚀 <b>Paper Trader [🌊 3.0] avviato</b>",
            *[f"{w['icon']} <b>{w['label']}</b> · {_eq_now(w['key']):.2f}€" for w in WALLETS],
        ]))

        while not _STOP_EVENT.is_set():
            now_ts = time.time()
            try:
                # 1. Chiudi posizioni scadute o pendenti
                for w in WALLETS:
                    wk = w["key"]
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
                        if wk in ("W6", "W7", "W8") and not t1_done:
                            if _try_moonbag_75(w, c, lat_conn, row, now_ts, "TIME_15M"):
                                continue
                            def_reason = "TIME_15M"
                        elif wk in ("W6", "W7", "W8") and t1_done:
                            def_reason = "TIME_6H"
                        elif wk in ("W1", "W2"):
                            def_reason = "TIME_30M"
                        else:
                            def_reason = "TIME_15M"
                        close_full_position(w, c, lat_conn, row, now_ts, def_reason)

                # 2. Controllo SL / BE / Trailing ogni 2s
                if not _STOP_EVENT.is_set() and now_ts - last_dex_ts >= DEX_PRICE_INTERVAL:
                    last_dex_ts = now_ts
                    open_by_w = {
                        wk: [r[0] for r in conns[wk].execute("SELECT DISTINCT token FROM positions WHERE status='OPEN'").fetchall()]
                        for wk in conns
                    }
                    watch_toks = list({t for toks in open_by_w.values() for t in toks})
                    if watch_toks:
                        px_map = fetch_dex_prices(watch_toks)
                        for wk in ("W1", "W2"):
                            if open_by_w.get(wk):
                                maybe_sl_breakout(w_by_key[wk], conns[wk], lat_conn, px_map, now_ts)
                        if open_by_w.get("W3"):
                            maybe_sl_frenzy(w_by_key["W3"], conns["W3"], lat_conn, px_map, now_ts, use_trail=True, moonbag=False)
                        if open_by_w.get("W4"):
                            maybe_sl_frenzy(w_by_key["W4"], conns["W4"], lat_conn, px_map, now_ts, use_trail=False, moonbag=False)
                        if open_by_w.get("W5"):
                            maybe_sl_frenzy(w_by_key["W5"], conns["W5"], lat_conn, px_map, now_ts, use_trail=True, moonbag=False)
                        if open_by_w.get("W6"):
                            maybe_sl_frenzy(w_by_key["W6"], conns["W6"], lat_conn, px_map, now_ts, use_trail=True, moonbag=True, mb_trail=False)
                        if open_by_w.get("W7"):
                            maybe_sl_frenzy(w_by_key["W7"], conns["W7"], lat_conn, px_map, now_ts, use_trail=True, moonbag=True, mb_trail=True)
                        if open_by_w.get("W8"):
                            maybe_sl_frenzy(w_by_key["W8"], conns["W8"], lat_conn, px_map, now_ts, use_trail=True, moonbag=True, mb_trail=True)

                # 3. Scansione segnali ogni 2s
                if not _STOP_EVENT.is_set() and now_ts - last_sig_ts >= SIGNAL_INTERVAL:
                    last_sig_ts = now_ts
                    by_token, meta, grads_1h, avg_vol5_1h = fetch_market_data(now_ts)
                    for w in WALLETS:
                        record_circuit_breaker_shadow(conns[w["key"]], now_ts)

                    for addr, series in by_token.items():
                        if _STOP_EVENT.is_set():
                            break
                        last = series[-1]
                        tmeta = meta.get(addr, {})
                        sym = tmeta.get("symbol", addr[:6])

                        # A) Motore Breakout: W1 (Core) + W2 (Clean)
                        ok_b, sig_b = pt.check_n1_signal(series, start_ts, now_ts)
                        if ok_b and 25000.0 <= sig_b["liq"] <= 60000.0 and sig_b["avg_trade"] <= 300.0:
                            age_b = last.get("age")
                            mint_ok = tmeta.get("mint_revoked") in (1, True, "1", "true", "True")
                            freeze_ok = tmeta.get("freeze_revoked") in (1, True, "1", "true", "True")
                            if age_b is not None and age_b <= 15.0 and mint_ok and freeze_ok:
                                elig_b = []
                                for wk in ("W1", "W2"):
                                    if wk == "W2":
                                        vl_b = (last["vol5"] / sig_b["liq"]) if sig_b["liq"] > 0 else 0.0
                                        if vl_b < 1.0 or sig_b["buy_ratio"] > 0.85:
                                            continue
                                    c = conns[wk]
                                    if not c.execute("SELECT 1 FROM positions WHERE token=? LIMIT 1", (addr,)).fetchone() and get_cash(c) >= 10.0:
                                        elig_b.append(w_by_key[wk])
                                if elig_b:
                                    _execute_open_group(elig_b, conns, lat_conn, addr, sym, sig_b, last, now_ts, HOLD_SECONDS_BREAKOUT, grads_1h, avg_vol5_1h)

                        # B) Motore Frenzy DP<=3m: W3 (Trail25) + W6 (Moonbag)
                        ok_f3, sig_f3 = check_frenzy_signal(
                            series, tmeta, start_ts, now_ts,
                            req_dp=True, dp_max_sec=180.0, br_min=0.55, br_max=0.75, vl_min=0.0, mc_max=100000.0,
                        )
                        if ok_f3:
                            elig_f3 = []
                            for wk in ("W3", "W6", "W7", "W8"):
                                if wk not in conns:
                                    continue
                                if wk == "W8" and sig_f3["avg_trade"] < 30.0:
                                    continue
                                if not conns[wk].execute("SELECT 1 FROM positions WHERE token=? LIMIT 1", (addr,)).fetchone() and get_cash(conns[wk]) >= 10.0:
                                    elig_f3.append(w_by_key[wk])
                            if elig_f3:
                                _execute_open_group(elig_f3, conns, lat_conn, addr, sym, sig_f3, last, now_ts, HOLD_SECONDS_FRENZY, grads_1h, avg_vol5_1h)

                        # C) Motore Frenzy Sniper (W4): DP<=5m + BR>=60% + V/L>=2x + MC<=120k + H15
                        ok_f4, sig_f4 = check_frenzy_signal(
                            series, tmeta, start_ts, now_ts,
                            req_dp=True, dp_max_sec=300.0, br_min=0.60, br_max=1.01, vl_min=2.0, mc_max=120000.0,
                        )
                        if ok_f4:
                            c4 = conns["W4"]
                            if not c4.execute("SELECT 1 FROM positions WHERE token=? LIMIT 1", (addr,)).fetchone() and get_cash(c4) >= 10.0:
                                _execute_open_group([w_by_key["W4"]], conns, lat_conn, addr, sym, sig_f4, last, now_ts, HOLD_SECONDS_FRENZY, grads_1h, avg_vol5_1h)

                        # D) Motore Frenzy Raw (W5): NO_DP + BR>=60% + V/L>=3x + MC<=120k + TR25
                        ok_f5, sig_f5 = check_frenzy_signal(
                            series, tmeta, start_ts, now_ts,
                            req_dp=False, dp_max_sec=0.0, br_min=0.60, br_max=1.01, vl_min=3.0, mc_max=120000.0,
                        )
                        if False and ok_f5:  # W5_PAUSED
                            c5 = conns["W5"]
                            if not c5.execute("SELECT 1 FROM positions WHERE token=? LIMIT 1", (addr,)).fetchone() and get_cash(c5) >= 10.0:
                                _execute_open_group([w_by_key["W5"]], conns, lat_conn, addr, sym, sig_f5, last, now_ts, HOLD_SECONDS_FRENZY, grads_1h, avg_vol5_1h)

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
                send_alert("wave2_loop_err", f"🚨 <b>ERRORE LOOP WAVE3 TRADER</b>\n<code>{html.escape(str(e))[:300]}</code>", cooldown_sec=900)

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
        signal.signal(signal.SIGTERM, prev_sigterm)
        signal.signal(signal.SIGINT, prev_sigint)
        _release_instance_lock(lock_file)


if __name__ == "__main__":
    main()
