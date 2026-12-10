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
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import paper_trader as pt

NL = chr(10)
BASE_DIR = "/home/azureuser/memecoin_bot"
SRC_DB = os.path.join(BASE_DIR, "memecoins.db")
LAT_DB = os.path.join(BASE_DIR, "wave2_latency.db")
LOCK_PATH = os.environ.get("WAVE2_LOCK_PATH", os.path.join(BASE_DIR, "wave2_trader.lock"))
EUR_USD = float(os.environ.get("EUR_USD", str(pt.EUR_USD)))
START_CAPITAL = 1000.0
HOLD_SECONDS = 25 * 60
HOLD_SECONDS_W5 = 15 * 60
HOLD_SECONDS_W7 = 30 * 60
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

from wallets_config import WALLETS




_PENDING_CLOSES: list[dict] = []
_CLOSE_RETRY_STATE: dict[tuple[str, int], dict] = {}
_DEX_STATUS_CACHE: dict[str, tuple[float, tuple[str, float, float]]] = {}
_STOP_EVENT = threading.Event()
_W_ICONS = {"W1": "🤖", "W2": "🧪", "W3": "⚖️", "W4": "🎯", "W5": "⚡", "W6": "🔥", "W7": "💎"}
_SEP = "──────────"


def _send_unified_open(addr: str, sym: str, sig: dict, last: dict, opened: list[dict]) -> None:
    if not opened:
        return
    tok_lbl = html.escape(str(sym or addr[:8]))
    w_parts = [f"{_W_ICONS.get(x['wk'], '')} {x['wk']} #{x['id']}: {x['sz']:.0f}€" for x in opened]
    lines = [
        "🚀 <b>INGRESSO [🌊 2.4]</b>",
        f"Token: <b>{tok_lbl}</b> (JUPITER)",
        f"<code>{addr}</code>",
        *w_parts,
        f"Uscita: tra {int((HOLD_SECONDS_W7 if all(x['wk'] == 'W7' for x in opened) else (HOLD_SECONDS_W6 if all(x['wk'] == 'W6' for x in opened) else (HOLD_SECONDS_W5 if all(x['wk'] == 'W5' for x in opened) else HOLD_SECONDS))) // 60)}m | Liq: ${sig['liq']:,.0f} | AvgTrd: ${sig['avg_trade']:,.0f} | Buy: {sig['buy_ratio']*100:.0f}%",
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
            f"{em_hdr} <b>USCITA {reason} [🌊 2.4]</b>",
            f"Token: <b>{sym}</b> (JUPITER)",
            f"<code>{addr}</code>",
        ]
        import os as _os
        _ticks_path = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "wave2_ticks.db")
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
            if x["wk"] == "W2":
                r_sc = conns["W2"].execute(
                    "SELECT t1_done, t2_done FROM positions WHERE id=?", (x["id"],)
                ).fetchone()
                if r_sc:
                    ts = []
                    if r_sc[0]:
                        ts.append("T1")
                    if r_sc[1]:
                        ts.append("T2")
                    if ts:
                        tag = f" [{'+'.join(ts)}]"
            lines.append(
                f"{ico} <b>{x['wk']}</b> #{x['id']} ({x['sz']:.0f}€): "
                f"<b>{x['pnl_eur']:+.2f}€</b> ({x['pnl_pct']:+.1f}%) | Incasso: {x['out']:.2f}€{tag}"
            )
            if _sline and not _single_shared_stat:
                lines.append(_sline)
        if _single_shared_stat:
            lines.append(_valid_stats[0])
        lines.append(f'🔗 <a href="https://dexscreener.com/solana/{addr}">Grafico DexScreener</a>')
        pt.send_telegram(NL.join(lines))

def tg_send(msg: str) -> None:
    pt.send_telegram(html.escape(msg))

def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[WAVE2 {ts}] {msg}", flush=True)


def init_wallet_db(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=15)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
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
            slip = None
            if q0_out_raw > 0 and q3_out > 0:
                if side == "BUY":
                    slip = ((q0_out_raw - q3_out) / q0_out_raw) * 100.0
                else:
                    slip = ((q0_out_raw - q3_out) / q0_out_raw) * 100.0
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
    """Esegue un'operazione wallet in una singola transazione SQLite BEGIN IMMEDIATE."""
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
    """Acquisisce un lock esclusivo non bloccante per impedire istanze concorrenti."""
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
    """Inserisce posizione OPEN e scala cash_eur atomicamente nella stessa transazione."""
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


def _apply_scale_tranche(
    conn: sqlite3.Connection,
    pos_id: int,
    tranche_col: str,
    sell_raw: int,
    got_eur: float,
) -> bool:
    """Applica uno scaling parziale W2 su posizione OPEN e aggiorna cash_eur atomicamente."""
    if tranche_col not in ("t1_done", "t2_done") or sell_raw <= 0 or got_eur < 0:
        return False
    with _wallet_tx(conn):
        cur = conn.execute(
            f"UPDATE positions SET rem_token_raw = rem_token_raw - ?, "
            f"realized_eur = COALESCE(realized_eur, 0.0) + ?, {tranche_col} = 1 "
            f"WHERE id = ? AND status = 'OPEN' AND COALESCE({tranche_col}, 0) = 0 AND rem_token_raw >= ?",
            (sell_raw, got_eur, pos_id, sell_raw),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return False
        set_cash(conn, get_cash(conn) + got_eur, commit=False)
    return True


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
        req = urllib.request.Request(url, headers={"User-Agent": "wave2-trader/1.0"})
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


def passes_wave2_filters(series: list[dict], sig: dict, tmeta: dict) -> tuple[bool, str]:
    last = series[-1]
    if tmeta.get("source") != "pumpfun_grad":
        return False, "src"
    if last.get("dex") != "pumpswap":
        return False, "dex"
    age = last.get("age")
    if age is None or age > 30.0:
        return False, "age"
    if sig["buy_ratio"] > 0.95:
        return False, "buyr"
    if last["mc"] > 0 and (last["liq"] / last["mc"]) > 1.0:
        return False, "liq_mc"
    max_vol = max((x["vol5"] for x in series), default=0.0)
    if max_vol > 0 and (last["vol5"] / max_vol) <= 0.30:
        return False, "exit_pump"
    if tmeta.get("mint_revoked") == 0 or tmeta.get("freeze_revoked") == 0:
        return False, "mf"
    if sig["liq"] < 35000.0:
        return False, "liq_35k"
    if sig["avg_trade"] < 80.0:
        return False, "avgtx_80"
    rlow = (tmeta.get("risks") or "").lower()
    if any(k in rlow for k in ("low liquidity", "copycat token", "creator history of rugged")):
        return False, "toxic_rc"
    return True, "ok"

def check_w5_retail_dexpaid(
    series: list[dict],
    tmeta: dict,
    start_ts: float = 0.0,
    now_ts: float | None = None,
) -> tuple[bool, dict]:
    if not series:
        return False, {"reason": "empty"}
    if tmeta.get("source") not in ("pumpfun_grad", "pumpswap"):
        return False, {"reason": "src"}
    last = series[-1]
    ts = float(last.get("ts") or 0.0)
    if ts < start_ts:
        return False, {"reason": "pre_start"}
    if now_ts is not None and (now_ts - ts) > 120.0:
        return False, {"reason": "stale"}
    if not tmeta.get("dex_paid"):
        return False, {"reason": "no_dp"}
    dp_utc = tmeta.get("first_dex_paid_utc")
    dp_ts = pt.parse_ts(dp_utc) if dp_utc else 0.0
    if dp_ts <= 0.0 or ts < dp_ts or (ts - dp_ts) > 300.0:
        return False, {"reason": "dp_stale"}
    age = last.get("age")
    if age is None or age > 30.0:
        return False, {"reason": "age"}
    liq = float(last.get("liq") or 0.0)
    vol5 = float(last.get("vol5") or 0.0)
    txns = int(last.get("txns5") or 0)
    buys = int(last.get("buys5") or 0)
    mc = float(last.get("mc") or 0.0)
    if liq < 12000.0:
        return False, {"reason": "liq"}
    if vol5 < 10000.0:
        return False, {"reason": "vol5"}
    if txns < 10:
        return False, {"reason": "txns"}
    avg_trade = vol5 / txns
    buy_ratio = buys / txns
    if not (35.0 <= avg_trade <= 80.0):
        return False, {"reason": "avgtx"}
    if not (0.56 <= buy_ratio <= 0.65):
        return False, {"reason": "buyr"}
    if mc > 100000.0:
        return False, {"reason": "mc_high"}
    if mc > 0 and (liq / mc) > 1.0:
        return False, {"reason": "liq_mc"}
    if len(series) >= 2:
        cur_px = float(last.get("px") or last.get("price") or 0.0)
        prev_px = float(series[-2].get("px") or series[-2].get("price") or 0.0)
        if cur_px > 0 and prev_px > 0 and cur_px <= prev_px:
            return False, {"reason": "not_up"}
    if tmeta.get("mint_revoked") == 0 or tmeta.get("freeze_revoked") == 0:
        return False, {"reason": "mf"}
    rc = tmeta.get("rc")
    if rc is None:
        rc = tmeta.get("rugcheck_score")
    if rc is not None and float(rc) > 15.0:
        return False, {"reason": "rc_high"}
    rlow = (tmeta.get("risks") or "").lower()
    if any(k in rlow for k in ("low liquidity", "copycat token", "creator history of rugged")):
        return False, {"reason": "toxic_rc"}
    return True, {"liq": liq, "avg_trade": avg_trade, "buy_ratio": buy_ratio}


HOLD_SECONDS_W6 = 900.0
SL_PCT_W6 = -20.0


_W6_PEAK_PX: dict[tuple[str, int], float] = {}


def check_w6_retail_frenzy(
    series: list[dict],
    tmeta: dict,
    start_ts: float = 0.0,
    now_ts: float | None = None,
) -> tuple[bool, dict]:
    if not series:
        return False, {"reason": "empty"}
    if tmeta.get("source") not in ("pumpfun_grad", "pumpswap"):
        return False, {"reason": "src"}
    last = series[-1]
    ts = float(last.get("ts") or 0.0)
    if ts < start_ts:
        return False, {"reason": "pre_start"}
    if now_ts is not None and (now_ts - ts) > 120.0:
        return False, {"reason": "stale"}
    if not tmeta.get("dex_paid"):
        return False, {"reason": "no_dp"}
    dp_utc = tmeta.get("first_dex_paid_utc")
    dp_ts = pt.parse_ts(dp_utc) if dp_utc else 0.0
    if dp_ts <= 0.0 or ts < dp_ts or (ts - dp_ts) > 180.0:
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
    avg_trade = vol5 / txns
    buy_ratio = buys / txns
    if not (20.0 <= avg_trade <= 120.0):
        return False, {"reason": "avgtx"}
    if not (0.55 <= buy_ratio <= 0.75):
        return False, {"reason": "buyr"}
    if mc > 100000.0:
        return False, {"reason": "mc_high"}
    if mc > 0 and (liq / mc) > 1.0:
        return False, {"reason": "liq_mc"}
    if len(series) >= 2:
        cur_px = float(last.get("px") or last.get("price") or 0.0)
        prev_px = float(series[-2].get("px") or series[-2].get("price") or 0.0)
        if cur_px > 0 and prev_px > 0 and cur_px <= prev_px:
            return False, {"reason": "not_up"}
    if tmeta.get("mint_revoked") == 0 or tmeta.get("freeze_revoked") == 0:
        return False, {"reason": "mf"}
    rc = tmeta.get("rc")
    if rc is None:
        rc = tmeta.get("rugcheck_score")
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


def maybe_sl_w6(w_cfg: dict, conn, lat_conn, px_map: dict, now_ts: float) -> None:
    wk = w_cfg["key"]
    rows = conn.execute(
        "SELECT id, token, symbol, size_eur, entry_px, rem_token_raw, realized_eur "
        "FROM positions WHERE status='OPEN'"
    ).fetchall()
    open_ids = {r[0] for r in rows}
    for k in list(_W6_PEAK_PX.keys()):
        if k[0] == wk and k[1] not in open_ids:
            _W6_PEAK_PX.pop(k, None)

    for row in rows:
        pos_id, token, sym, sz, entry_px, rem_raw, realized_eur = row
        if (wk, pos_id) in _CLOSE_RETRY_STATE:
            continue
        cur_px = px_map.get(token)
        if not cur_px or not entry_px or entry_px <= 0:
            continue
        pk_key = (wk, pos_id)
        prev_peak = _W6_PEAK_PX.get(pk_key, entry_px)
        chg_pct = ((cur_px / entry_px) - 1.0) * 100.0
        if cur_px > prev_peak:
            if cur_px >= entry_px * 1.25:
                jup_chg = _confirm_jup_sl_pct(token, rem_raw, entry_px)
                jup_px = entry_px * (1.0 + jup_chg / 100.0) if jup_chg is not None else None
                if jup_px is None or jup_px < entry_px * 1.25:
                    j_str = f"{jup_chg:.1f}%" if jup_chg is not None else "err"
                    log(f"{wk} TRAIL_20 PEAK_SKIP_JUP #{pos_id} {sym} dex={chg_pct:.1f}% jup={j_str}")
                    peak_px = prev_peak
                else:
                    peak_px = max(prev_peak, jup_px)
            else:
                peak_px = cur_px
        else:
            peak_px = prev_peak
        _W6_PEAK_PX[pk_key] = peak_px
        if chg_pct <= SL_PCT_W6:
            jup_chg = _confirm_jup_sl_pct(token, rem_raw, entry_px)
            if jup_chg is None or jup_chg > SL_PCT_W6:
                j_str = f"{jup_chg:.1f}%" if jup_chg is not None else "err"
                log(f"{wk} SL_20 SKIP_JUP #{pos_id} {sym} dex={chg_pct:.1f}% jup={j_str}")
                continue
            log(f"{wk} SL_20 #{pos_id} {sym} dex={chg_pct:.1f}% jup={jup_chg:.1f}% px={cur_px:.8f} entry={entry_px:.8f}")
            _W6_PEAK_PX.pop(pk_key, None)
            close_full_position(w_cfg, conn, lat_conn, row, now_ts, "SL_20")
            continue
        if peak_px >= entry_px * 1.25:
            dd_peak = ((cur_px / peak_px) - 1.0) * 100.0
            if dd_peak <= -20.0:
                jup_chg = _confirm_jup_sl_pct(token, rem_raw, entry_px)
                jup_px = entry_px * (1.0 + jup_chg / 100.0) if jup_chg is not None else None
                jup_dd = ((jup_px / peak_px) - 1.0) * 100.0 if jup_px is not None else None
                if jup_dd is None or jup_dd > -20.0:
                    j_str = f"{jup_dd:.1f}%" if jup_dd is not None else "err"
                    log(f"{wk} TRAIL_20 SKIP_JUP #{pos_id} {sym} dex_dd={dd_peak:.1f}% jup_dd={j_str}")
                    continue
                log(f"{wk} TRAIL_20 #{pos_id} {sym} chg={chg_pct:.1f}% dd_peak={dd_peak:.1f}% jup_dd={jup_dd:.1f}% peak={peak_px:.8f} px={cur_px:.8f}")
                _W6_PEAK_PX.pop(pk_key, None)
                close_full_position(w_cfg, conn, lat_conn, row, now_ts, "TRAIL_20")


SL_PCT_W7 = -25.0
BE_ARM_MULT_W7 = 1.50
BE_FLOOR_MULT_W7 = 1.05
_W7_PEAK_PX: dict[tuple[str, int], float] = {}


def maybe_sl_w7(w_cfg: dict, conn, lat_conn, px_map: dict, now_ts: float) -> None:
    wk = w_cfg["key"]
    rows = conn.execute(
        "SELECT id, token, symbol, size_eur, entry_px, rem_token_raw, realized_eur "
        "FROM positions WHERE status='OPEN'"
    ).fetchall()
    open_ids = {r[0] for r in rows}
    for k in list(_W7_PEAK_PX.keys()):
        if k[0] == wk and k[1] not in open_ids:
            _W7_PEAK_PX.pop(k, None)

    for row in rows:
        pos_id, token, sym, sz, entry_px, rem_raw, realized_eur = row
        if (wk, pos_id) in _CLOSE_RETRY_STATE:
            continue
        cur_px = px_map.get(token)
        if not cur_px or not entry_px or entry_px <= 0:
            continue
        pk_key = (wk, pos_id)
        prev_peak = _W7_PEAK_PX.get(pk_key, entry_px)
        chg_pct = ((cur_px / entry_px) - 1.0) * 100.0
        if cur_px > prev_peak:
            if cur_px >= entry_px * BE_ARM_MULT_W7 and prev_peak < entry_px * BE_ARM_MULT_W7:
                jup_chg = _confirm_jup_sl_pct(token, rem_raw, entry_px)
                jup_px = entry_px * (1.0 + jup_chg / 100.0) if jup_chg is not None else None
                if jup_px is None or jup_px < entry_px * BE_ARM_MULT_W7:
                    j_str = f"{jup_chg:.1f}%" if jup_chg is not None else "err"
                    log(f"{wk} BE_50 ARM_SKIP_JUP #{pos_id} {sym} dex={chg_pct:.1f}% jup={j_str}")
                    peak_px = prev_peak
                else:
                    peak_px = max(prev_peak, jup_px)
            else:
                peak_px = cur_px
        else:
            peak_px = prev_peak
        _W7_PEAK_PX[pk_key] = peak_px
        if peak_px >= entry_px * BE_ARM_MULT_W7 and cur_px <= entry_px * BE_FLOOR_MULT_W7:
            jup_chg = _confirm_jup_sl_pct(token, rem_raw, entry_px)
            jup_px = entry_px * (1.0 + jup_chg / 100.0) if jup_chg is not None else None
            if jup_px is None or jup_px > entry_px * BE_FLOOR_MULT_W7:
                j_str = f"{jup_chg:.1f}%" if jup_chg is not None else "err"
                log(f"{wk} BE_50 SKIP_JUP #{pos_id} {sym} dex={chg_pct:.1f}% jup={j_str}")
                continue
            pk_pct = ((peak_px / entry_px) - 1.0) * 100.0
            log(f"{wk} BE_50 #{pos_id} {sym} chg={chg_pct:.1f}% jup={jup_chg:.1f}% peak={pk_pct:.1f}% px={cur_px:.8f} entry={entry_px:.8f}")
            _W7_PEAK_PX.pop(pk_key, None)
            close_full_position(w_cfg, conn, lat_conn, row, now_ts, "BE_50")
            continue
        if chg_pct <= SL_PCT_W7:
            jup_chg = _confirm_jup_sl_pct(token, rem_raw, entry_px)
            if jup_chg is None or jup_chg > SL_PCT_W7:
                j_str = f"{jup_chg:.1f}%" if jup_chg is not None else "err"
                log(f"{wk} SL_25 SKIP_JUP #{pos_id} {sym} dex={chg_pct:.1f}% jup={j_str}")
                continue
            log(f"{wk} SL_25 #{pos_id} {sym} dex={chg_pct:.1f}% jup={jup_chg:.1f}% px={cur_px:.8f} entry={entry_px:.8f}")
            _W7_PEAK_PX.pop(pk_key, None)
            close_full_position(w_cfg, conn, lat_conn, row, now_ts, "SL_25")


def tier_size_w3(liq: float, vol5: float = 0.0) -> float:
    if liq < 38000.0:
        return 5.0
    if liq >= 50000.0:
        return 15.0
    return 10.0


def _fetch_dex_token_status(token: str, now_ts: float | None = None) -> tuple[str, float, float]:
    """Interroga DexScreener per distinguere pool viva ('ok'), assente ('empty') o errore ('err')."""
    now_v = now_ts if now_ts is not None else time.time()
    cached = _DEX_STATUS_CACHE.get(token)
    if cached:
        c_ts, c_res = cached
        ttl = 2.0 if c_res[0] == "err" else 3.0
        if (now_v - c_ts) <= ttl:
            return c_res
    if len(_DEX_STATUS_CACHE) > 200:
        _DEX_STATUS_CACHE.clear()

    url = f"https://api.dexscreener.com/latest/dex/tokens/{token}"
    req = urllib.request.Request(url, headers={"User-Agent": "wave2-trader/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        best_liq = -1.0
        best_px = 0.0
        found = False
        for p in data.get("pairs") or []:
            if p.get("chainId") not in (None, "solana"):
                continue
            addr = (p.get("baseToken") or {}).get("address")
            if addr != token:
                continue
            found = True
            px = float(p.get("priceUsd") or 0.0)
            liq = float((p.get("liquidity") or {}).get("usd") or 0.0)
            if liq > best_liq:
                best_liq = liq
                best_px = px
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
            log(f"{wk} CLOSE_SKIP #{pos_id} {sym} non piu OPEN")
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
        return _commit_position_close(
            wcfg, conn, pos_id, token, sym, size_eur,
            realized_eur, 0.0, 0.0, now_ts, base_reason,
        )

    q, err_kind, err_detail = pt.jupiter_quote_ex(
        token, pt.USDC_MINT, rem_int, use_cache=False
    )
    if q and int(q.get("outAmount", 0)) > 0:
        out_usdc_raw = int(q["outAmount"])
        impact = _parse_impact(q)
        final_eur = (out_usdc_raw / 1e6) / EUR_USD
        exit_px = (out_usdc_raw / 1e6) / (rem_int / 1e6)
        if _commit_position_close(
            wcfg, conn, pos_id, token, sym, size_eur,
            realized_eur, final_eur, exit_px, now_ts, base_reason,
        ):
            schedule_latency_check(
                lat_conn, wk, pos_id, token, "SELL", size_eur,
                token, pt.USDC_MINT, rem_int, out_usdc_raw, impact,
            )
            return True
        return False

    if rstate is None:
        rstate = {
            "first_fail_ts": now_ts,
            "attempts": 0,
            "next_retry_ts": 0.0,
            "reason": base_reason,
            "alerted": False,
        }
        _CLOSE_RETRY_STATE[rkey] = rstate
    rstate["attempts"] += 1
    elapsed_fail = now_ts - rstate["first_fail_ts"]

    if err_kind == "no_route" or elapsed_fail >= CLOSE_TRANSIENT_MAX_SEC:
        dex_st, dex_px, dex_liq = _fetch_dex_token_status(token, now_ts)
        is_dead_pool = (
            dex_st == "empty"
            or (
                dex_st == "ok"
                and (
                    dex_liq < 500.0
                    or dex_px <= 0.0
                    or (err_kind == "no_route" and entry_px > 0 and dex_px <= entry_px * 0.05)
                )
            )
        )
        if err_kind == "no_route" and is_dead_pool and rstate["attempts"] >= CLOSE_NOROUTE_CONFIRM_ATTEMPTS:
            return _commit_position_close(
                wcfg, conn, pos_id, token, sym, size_eur,
                realized_eur, 0.0, 0.0, now_ts, f"{base_reason}_RUG",
            )
        if err_kind == "transient" and elapsed_fail >= CLOSE_TRANSIENT_MAX_SEC:
            if dex_st == "ok" and dex_px > 0.0 and dex_liq >= 500.0:
                final_eur = max(0.0, ((rem_int / 1e6) * dex_px / EUR_USD) * (1.0 - pt.FALLBACK_FRICTION))
                return _commit_position_close(
                    wcfg, conn, pos_id, token, sym, size_eur,
                    realized_eur, final_eur, dex_px, now_ts, f"{base_reason}_DEXFB",
                )
            if is_dead_pool:
                return _commit_position_close(
                    wcfg, conn, pos_id, token, sym, size_eur,
                    realized_eur, 0.0, 0.0, now_ts, f"{base_reason}_RUG",
                )
        if err_kind == "no_route" and dex_st == "ok" and not is_dead_pool and elapsed_fail >= CLOSE_NOROUTE_MAX_SEC:
            final_eur = max(0.0, ((rem_int / 1e6) * dex_px / EUR_USD) * (1.0 - pt.FALLBACK_FRICTION))
            return _commit_position_close(
                wcfg, conn, pos_id, token, sym, size_eur,
                realized_eur, final_eur, dex_px, now_ts, f"{base_reason}_DEXFB",
            )

    backoff = min(
        CLOSE_RETRY_MAX_BACKOFF_SEC,
        CLOSE_RETRY_BASE_SEC * (2 ** min(rstate["attempts"] - 1, 3)),
    )
    delay = backoff + random.uniform(0.5, 2.0)
    rstate["next_retry_ts"] = now_ts + delay
    log(
        f"{wk} CLOSE_DEFER #{pos_id} {sym} ({base_reason}) "
        f"err={err_kind}({err_detail}) att={rstate['attempts']} retry={delay:.1f}s"
    )
    if not rstate["alerted"] and elapsed_fail >= 60.0:
        rstate["alerted"] = True
        try:
            from tg_alerts import send_alert
            send_alert(
                f"wave2_close_defer_{token[:8]}",
                f"⚠️ <b>CHIUSURA RINVIATA ({html.escape(wk)})</b>\n"
                f"Token: <b>{html.escape(str(sym or token[:8]))}</b> #{pos_id}\n"
                f"Motivo: <code>{html.escape(err_kind)}</code> ({int(elapsed_fail)}s, att={rstate['attempts']})",
                cooldown_sec=900,
            )
        except Exception:
            pass
    return False


def maybe_scale_w2(
    wcfg: dict,
    conn: sqlite3.Connection,
    lat_conn: sqlite3.Connection,
    dex_prices: dict[str, float],
) -> None:
    now_s = time.time()
    rows = conn.execute(
        "SELECT id, token, symbol, size_eur, entry_px, token_amount_raw, rem_token_raw, realized_eur, t1_done, t2_done, exit_due_ts "
        "FROM positions WHERE status='OPEN'"
    ).fetchall()
    for pos_id, token, sym, size_eur, entry_px, init_raw, rem_raw, realized_eur, t1, t2, exit_due_ts in rows:
        if _STOP_EVENT.is_set():
            break
        if exit_due_ts <= now_s or (wcfg["key"], pos_id) in _CLOSE_RETRY_STATE:
            continue
        cur_px = dex_prices.get(token, 0.0)
        if cur_px <= 0 or entry_px <= 0 or rem_raw <= 0:
            continue
        mult = cur_px / entry_px
        if not t1 and mult >= 1.80:
            sell_raw = min(int(init_raw * 0.40), int(rem_raw))
            q = pt.jupiter_quote(token, pt.USDC_MINT, sell_raw, use_cache=False) if sell_raw > 0 else None
            if q and int(q.get("outAmount", 0)) > 0:
                out_raw = int(q["outAmount"])
                jup_mult = ((out_raw / 1e6) / (sell_raw / 1e6)) / entry_px
                if jup_mult < 1.80:
                    log(f"W2 SCALE1 SKIP_JUP #{pos_id} {sym} dex={mult:.2f}x jup={jup_mult:.2f}x")
                    continue
                got_eur = (out_raw / 1e6) / EUR_USD
                if _apply_scale_tranche(conn, pos_id, "t1_done", sell_raw, got_eur):
                    rem_raw -= sell_raw
                    realized_eur = float(realized_eur or 0.0) + got_eur
                    t1 = 1
                    schedule_latency_check(
                        lat_conn, "W2", pos_id, token, "SCALE1", size_eur * 0.40,
                        token, pt.USDC_MINT, sell_raw, out_raw, _parse_impact(q),
                    )
                    log(f"W2 SCALE1 (40%@+80%) #{pos_id} {sym} +{got_eur:.2f}e")
        if not t2 and mult >= 2.50 and rem_raw > 0:
            sell_raw = min(int(init_raw * 0.30), int(rem_raw))
            q = pt.jupiter_quote(token, pt.USDC_MINT, sell_raw, use_cache=False) if sell_raw > 0 else None
            if q and int(q.get("outAmount", 0)) > 0:
                out_raw = int(q["outAmount"])
                jup_mult = ((out_raw / 1e6) / (sell_raw / 1e6)) / entry_px
                if jup_mult < 2.50:
                    log(f"W2 SCALE2 SKIP_JUP #{pos_id} {sym} dex={mult:.2f}x jup={jup_mult:.2f}x")
                    continue
                got_eur = (out_raw / 1e6) / EUR_USD
                if _apply_scale_tranche(conn, pos_id, "t2_done", sell_raw, got_eur):
                    rem_raw -= sell_raw
                    realized_eur = float(realized_eur or 0.0) + got_eur
                    schedule_latency_check(
                        lat_conn, "W2", pos_id, token, "SCALE2", size_eur * 0.30,
                        token, pt.USDC_MINT, sell_raw, out_raw, _parse_impact(q),
                    )
                    log(f"W2 SCALE2 (30%@+150%) #{pos_id} {sym} +{got_eur:.2f}e")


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
            msg = NL.join([
                "⚠️ ALERT RISORSE VM AZURE (>85%)",
                f"Disco (/): {disk_pct:.1f}% | RAM: {ram_pct:.1f}%",
            ])
            tg_send(msg)
            log(f"VM ALERT sent: disk={disk_pct:.1f}% ram={ram_pct:.1f}%")
            return now_ts
    except Exception as e:
        log(f"vm_check err: {e}")
    return last_alert_ts


def send_daily_recap(conns: dict[str, sqlite3.Connection], day_label: str) -> None:
    try:
        day_start = datetime.strptime(day_label, "%Y-%m-%d").replace(tzinfo=ROME_TZ).timestamp()
    except Exception:
        now_rome = datetime.now(ROME_TZ)
        day_start = now_rome.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    lines = [f"📊 <b>RIEPILOGO 🌊 2.4 ({html.escape(day_label)})</b>"]
    tot_n = 0
    tot_pnl = 0.0
    tot_wins_w = 0.0
    tot_rugs = 0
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
            lines.append(
                f"{w['icon']} <b>{html.escape(w['label'])}</b>: N={n} | PnL {pnl:+.2f}€ ({avg:+.2f}/t) | WR {wr:.1f}% | Rug {rugs}"
            )
    tot_avg = (tot_pnl / tot_n) if tot_n > 0 else 0.0
    tot_wr = (tot_wins_w / tot_n * 100.0) if tot_n > 0 else 0.0
    tot_dot = "🟢" if tot_pnl > 0 else ("🔴" if tot_pnl < 0 else "⚪")
    lines.append(_SEP)
    lines.append(
        f"{tot_dot} <b>TOTALE</b>: N={tot_n} | PnL <b>{tot_pnl:+.2f}€</b> ({tot_avg:+.2f}/t) | WR {tot_wr:.1f}% | Rug {tot_rugs}"
    )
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
        conns = {w["key"]: init_wallet_db(w["db"]) for w in WALLETS}
        lat_conn = init_latency_db(LAT_DB)
        cb_notified: dict[str, str] = {}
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

        log("Avvio 🌊 2.4 Engine (W1-W3 PresetA + W4 PresetB 25m + W5 Retail+DP 15m | Latency 3s)")
        import wave2_ui
        w_body = NL.join(wave2_ui.build_w2_wallet_message().splitlines()[1:])
        pt.send_telegram(NL.join([
            "🚀 <b>Paper Trader [🌊 2.4] avviato</b>",
            *[
                f"{w['icon']} <b>{w['key']}</b> {_ui._short_label(w['label'])} · <b>{sum(p['pnl_eur'] for p in d['closed']):+.2f}€</b>"
                if d["exists"] else f"{w['icon']} <b>{w['key']}</b> · init"
                for _ui in [__import__("wave2_ui")]
                for w in _ui.WALLETS
                for d in [_ui._load_wallet_data(w["db"])]
            ],
        ]))

        last_summary_ts = 0.0
        _n1_scan_cnt = 0
        _w2_scan_cnt = 0
        _rej_scan_cnt = {}
        _seen_n1_keys = set()
        _w5_pass_cnt = 0
        _w5_rej_cnt = {}
        _seen_w5_keys = set()
        _w6_pass_cnt = 0
        _w6_rej_cnt = {}
        _seen_w6_keys = set()
        def _log_scan_summary(
            now_ts_v: float,
            by_tok_v: dict,
            grads_v: int,
            n1_v: int,
            w2_v: int,
            rej_v: dict,
            op_v: dict,
            w5_p: int = 0,
            w5_r: dict | None = None,
            w6_p: int = 0,
            w6_r: dict | None = None,
        ) -> None:
            stamp = datetime.fromtimestamp(now_ts_v, tz=ROME_TZ).strftime("%Y-%m-%d %H:%M:%S")
            rej_str = ", ".join(f"{k}:{v}" for k, v in sorted(rej_v.items())) or "none"
            w5_r_str = ", ".join(f"{k}:{v}" for k, v in sorted((w5_r or {}).items())) or "none"
            w6_r_str = ", ".join(f"{k}:{v}" for k, v in sorted((w6_r or {}).items())) or "none"
            op_str = ", ".join(f"{k}:{v}" for k, v in sorted(op_v.items()))
            line = (
                f"[WAVE2_SCAN {stamp}] tokens={len(by_tok_v)} grads_1h={grads_v} "
                f"n1={n1_v} w2_pass={w2_v} w5_pass={w5_p} w6_pass={w6_p} "
                f"open=[{op_str}] rej=[{rej_str}] w5_rej=[{w5_r_str}] w6_rej=[{w6_r_str}]"
            )
            print(line, flush=True)
            try:
                with open("/home/azureuser/memecoin_bot/wave2_trader.log", "a", encoding="utf-8") as lf:
                    lf.write(line + NL)
            except Exception:
                pass

        last_summary_ts = 0.0
        while not _STOP_EVENT.is_set():
            now_ts = time.time()
            try:
                # 1. Chiudi posizioni scadute o con chiusura pendente su tutti i wallet
                for w in WALLETS:
                    wk = w["key"]
                    c = conns[wk]
                    pending_ids = [pid for (pwk, pid) in _CLOSE_RETRY_STATE if pwk == wk]
                    if pending_ids:
                        ph = ",".join("?" for _ in pending_ids)
                        due = c.execute(
                            "SELECT id, token, symbol, size_eur, entry_px, rem_token_raw, realized_eur "
                            f"FROM positions WHERE status='OPEN' AND (exit_due_ts <= ? OR id IN ({ph}))",
                            (now_ts, *pending_ids),
                        ).fetchall()
                        due_ids = {r[0] for r in due}
                        for pid in pending_ids:
                            if pid not in due_ids:
                                _CLOSE_RETRY_STATE.pop((wk, pid), None)
                    else:
                        due = c.execute(
                            "SELECT id, token, symbol, size_eur, entry_px, rem_token_raw, realized_eur "
                            "FROM positions WHERE status='OPEN' AND exit_due_ts <= ?",
                            (now_ts,),
                        ).fetchall()
                    def_reason = "TIME_15M" if wk in ("W5", "W6") else ("TIME_30M" if wk == "W7" else "TIME_25M")
                    for row in due:
                        pos_id = row[0]
                        rstate = _CLOSE_RETRY_STATE.get((wk, pos_id))
                        if rstate and now_ts < rstate["next_retry_ts"]:
                            continue
                        close_full_position(w, c, lat_conn, row, now_ts, def_reason)

                # 2. Scaling out live su W2 ogni 10s
                if not _STOP_EVENT.is_set() and now_ts - last_dex_ts >= DEX_PRICE_INTERVAL:
                    last_dex_ts = now_ts
                    w2_open = [r[0] for r in conns["W2"].execute("SELECT DISTINCT token FROM positions WHERE status='OPEN'").fetchall()]
                    w6_open = [r[0] for r in conns["W6"].execute("SELECT DISTINCT token FROM positions WHERE status='OPEN'").fetchall()] if "W6" in conns else []
                    w5_open = [r[0] for r in conns["W5"].execute("SELECT token FROM positions WHERE status='OPEN'").fetchall()] if "W5" in conns else []
                    w7_open = [r[0] for r in conns["W7"].execute("SELECT DISTINCT token FROM positions WHERE status='OPEN'").fetchall()] if "W7" in conns else []
                    watch_toks = list(set(w2_open + w5_open + w6_open + w7_open))
                    if watch_toks:
                        px_map = fetch_dex_prices(watch_toks)
                        if w2_open:
                            maybe_scale_w2(WALLETS[1], conns["W2"], lat_conn, px_map)
                        if w6_open:
                            w6_cfg_sl = next((w for w in WALLETS if w["key"] == "W6"), None)
                            if w6_cfg_sl:
                                maybe_sl_w6(w6_cfg_sl, conns["W6"], lat_conn, px_map, now_ts)
                        if w5_open:
                            w5_cfg_sl = next((w for w in WALLETS if w["key"] == "W5"), None)
                            if w5_cfg_sl:
                                maybe_sl_w6(w5_cfg_sl, conns["W5"], lat_conn, px_map, now_ts)
                        if w7_open:
                            w7_cfg_sl = next((w for w in WALLETS if w["key"] == "W7"), None)
                            if w7_cfg_sl:
                                maybe_sl_w7(w7_cfg_sl, conns["W7"], lat_conn, px_map, now_ts)

                # 3. Scansione nuovi segnali sincronizzati ogni 5s
                if not _STOP_EVENT.is_set() and now_ts - last_sig_ts >= SIGNAL_INTERVAL:
                    last_sig_ts = now_ts
                    by_token, meta, grads_1h, avg_vol5_1h = fetch_market_data(now_ts)

                    # Stato circuit breaker per wallet
                    cb_state = {}
                    for w in WALLETS:
                        wk = w["key"]
                        _trig_cb, cb_shadow_reason = record_circuit_breaker_shadow(conns[wk], now_ts)
                        cb_state[wk] = (False, cb_shadow_reason)

                    for addr, series in by_token.items():
                        if _STOP_EVENT.is_set():
                            break
                        ok, sig = pt.check_n1_signal(series, start_ts, now_ts)
                        if not ok:
                            continue
                        tmeta = meta.get(addr, {})
                        f_ok, f_rsn = passes_wave2_filters(series, sig, tmeta)
                        _ev_key = (addr, series[-1]["ts"])
                        if _ev_key not in _seen_n1_keys:
                            _seen_n1_keys.add(_ev_key)
                            _n1_scan_cnt += 1
                            if f_ok:
                                _w2_scan_cnt += 1
                            else:
                                _rk = f_rsn or "other"
                                _rej_scan_cnt[_rk] = _rej_scan_cnt.get(_rk, 0) + 1
                        if not f_ok:
                            continue

                        # Verifica se almeno un wallet puo entrare
                        eligible = []
                        for w in WALLETS:
                            wk = w["key"]
                            if wk in ("W5", "W6", "W7"):
                                continue
                            if cb_state[wk][0]:
                                continue
                            if wk == "W4" and (sig["liq"] < 38000.0 or sig["avg_trade"] < 200.0 or sig["buy_ratio"] > 0.85):
                                continue
                            c = conns[wk]
                            already = c.execute("SELECT 1 FROM positions WHERE token=? LIMIT 1", (addr,)).fetchone()
                            if already:
                                continue
                            sz = tier_size_w3(sig["liq"], series[-1]["vol5"]) if wk == "W3" else 10.0
                            if get_cash(c) >= sz:
                                eligible.append((w, sz))
                        if not eligible or _STOP_EVENT.is_set():
                            continue

                        # Quote base 10e + Round-Trip anti-honeypot Jupiter
                        base_usdc_raw = int(round(10.0 * EUR_USD * 1e6))
                        q_buy = pt.jupiter_quote(pt.USDC_MINT, addr, base_usdc_raw, use_cache=False)
                        if not q_buy:
                            continue
                        tok_raw_10 = int(q_buy.get("outAmount", 0))
                        if tok_raw_10 <= 0:
                            continue
                        q_rt = pt.jupiter_quote(addr, pt.USDC_MINT, tok_raw_10, use_cache=False)
                        if not q_rt:
                            log(f"SKIP {tmeta.get('symbol')} round-trip sell failed")
                            continue
                        back_usdc = int(q_rt.get("outAmount", 0))
                        if back_usdc < base_usdc_raw * (1.0 - MAX_ROUNDTRIP_LOSS):
                            log(f"SKIP {tmeta.get('symbol')} round-trip loss={(1 - back_usdc/base_usdc_raw)*100:.1f}%")
                            continue

                        imp_10 = _parse_impact(q_buy)
                        last = series[-1]
                        sym = tmeta.get("symbol", addr[:6])

                        opened_entries = []
                        for w, sz in eligible:
                            wk = w["key"]
                            c = conns[wk]
                            if abs(sz - 10.0) < 0.01:
                                t_raw = tok_raw_10
                                imp = imp_10
                                in_usdc_raw = base_usdc_raw
                            else:
                                in_usdc_raw = int(round(sz * EUR_USD * 1e6))
                                q_sz = pt.jupiter_quote(pt.USDC_MINT, addr, in_usdc_raw, use_cache=False)
                                if not q_sz or int(q_sz.get("outAmount", 0)) <= 0:
                                    continue
                                t_raw = int(q_sz["outAmount"])
                                imp = _parse_impact(q_sz)

                            entry_px_jup = (sz * EUR_USD) / (t_raw / 1e6)
                            pos_id = _open_position_atomic(
                                c, addr, sym, now_ts, now_ts + HOLD_SECONDS, sz, entry_px_jup,
                                t_raw, sig["liq"], last["vol5"], sig["avg_trade"],
                                sig["buy_ratio"], last.get("age"), imp, grads_1h, avg_vol5_1h,
                            )
                            if pos_id is None:
                                continue
                            schedule_latency_check(
                                lat_conn, wk, pos_id, addr, "BUY", sz,
                                pt.USDC_MINT, addr, in_usdc_raw, t_raw, imp,
                            )
                            log(f"{wk} OPEN #{pos_id} {sym} sz={sz:.0f}e px={entry_px_jup:.8f} imp={imp:.2f}% age={last.get('age')}")
                            opened_entries.append({"wk": wk, "id": pos_id, "sz": sz})
                        _send_unified_open(addr, sym, sig, last, opened_entries)


                    # 4. Motore indipendente W5 [Retail + DexPaid | Hold 15m]
                    w5_cfg = next((w for w in WALLETS if w["key"] == "W5"), None)
                    if w5_cfg and not cb_state.get("W5", (False, ""))[0] and not _STOP_EVENT.is_set():
                        c5 = conns["W5"]
                        for addr, series in by_token.items():
                            if _STOP_EVENT.is_set():
                                break
                            tmeta = meta.get(addr, {})
                            ok5, sig5 = check_w5_retail_dexpaid(series, tmeta, start_ts=start_ts, now_ts=now_ts)
                            _w5_rsn = sig5.get("reason", "") if not ok5 else "ok"
                            if series and _w5_rsn not in ("empty", "src", "pre_start", "stale"):
                                _w5_ev = (addr, series[-1]["ts"])
                                if _w5_ev not in _seen_w5_keys:
                                    _seen_w5_keys.add(_w5_ev)
                                    if ok5:
                                        _w5_pass_cnt += 1
                                    else:
                                        _w5_rej_cnt[_w5_rsn] = _w5_rej_cnt.get(_w5_rsn, 0) + 1
                            if not ok5:
                                continue
                            if c5.execute("SELECT 1 FROM positions WHERE token=? LIMIT 1", (addr,)).fetchone():
                                continue
                            if get_cash(c5) < 10.0:
                                continue
                            base_usdc_raw = int(round(10.0 * EUR_USD * 1e6))
                            q_buy = pt.jupiter_quote(pt.USDC_MINT, addr, base_usdc_raw, use_cache=False)
                            if not q_buy:
                                continue
                            tok_raw_10 = int(q_buy.get("outAmount", 0))
                            if tok_raw_10 <= 0:
                                continue
                            q_rt = pt.jupiter_quote(addr, pt.USDC_MINT, tok_raw_10, use_cache=False)
                            if not q_rt:
                                log(f"W5 SKIP {tmeta.get('symbol')} round-trip sell failed")
                                continue
                            back_usdc = int(q_rt.get("outAmount", 0))
                            if back_usdc < base_usdc_raw * (1.0 - MAX_ROUNDTRIP_LOSS):
                                log(f"W5 SKIP {tmeta.get('symbol')} round-trip loss={(1 - back_usdc/base_usdc_raw)*100:.1f}%")
                                continue
                            imp_10 = _parse_impact(q_buy)
                            last = series[-1]
                            sym = tmeta.get("symbol", addr[:6])
                            entry_px_jup = (10.0 * EUR_USD) / (tok_raw_10 / 1e6)
                            pos_id = _open_position_atomic(
                                c5, addr, sym, now_ts, now_ts + HOLD_SECONDS_W5, 10.0, entry_px_jup,
                                tok_raw_10, sig5["liq"], last["vol5"], sig5["avg_trade"],
                                sig5["buy_ratio"], last.get("age"), imp_10, grads_1h, avg_vol5_1h,
                            )
                            if pos_id is None:
                                continue
                            schedule_latency_check(
                                lat_conn, "W5", pos_id, addr, "BUY", 10.0,
                                pt.USDC_MINT, addr, base_usdc_raw, tok_raw_10, imp_10,
                            )
                            log(f"W5 OPEN #{pos_id} {sym} sz=10e px={entry_px_jup:.8f} imp={imp_10:.2f}% age={last.get('age')}")
                            _send_unified_open(addr, sym, sig5, last, [{"wk": "W5", "id": pos_id, "sz": 10.0}])

                    # 5. Motore indipendente W6 [Retail Frenzy + N1 | Hold 15m | SL -20%]
                    w6_cfg = next((w for w in WALLETS if w["key"] == "W6"), None)
                    if w6_cfg and not cb_state.get("W6", (False, ""))[0] and not _STOP_EVENT.is_set():
                        c6 = conns["W6"]
                        for addr, series in by_token.items():
                            if _STOP_EVENT.is_set():
                                break
                            tmeta = meta.get(addr, {})
                            ok6, sig6 = check_w6_retail_frenzy(series, tmeta, start_ts=start_ts, now_ts=now_ts)
                            if not ok6:
                                if isinstance(sig6, dict):
                                    r6_key = str(sig6.get("reason") or "no_w6").strip()
                                else:
                                    r6_key = str(sig6 or "no_w6").strip()
                                _w6_rej_cnt[r6_key] = _w6_rej_cnt.get(r6_key, 0) + 1
                                continue
                            w6_k = (addr, int(now_ts // 900))
                            if w6_k not in _seen_w6_keys:
                                _seen_w6_keys.add(w6_k)
                                _w6_pass_cnt += 1
                            if c6.execute("SELECT 1 FROM positions WHERE token=? LIMIT 1", (addr,)).fetchone():
                                continue
                            if get_cash(c6) < 10.0:
                                continue
                            base_usdc_raw = int(round(10.0 * EUR_USD * 1e6))
                            q_buy = pt.jupiter_quote(pt.USDC_MINT, addr, base_usdc_raw, use_cache=False)
                            if not q_buy:
                                continue
                            tok_raw_10 = int(q_buy.get("outAmount", 0))
                            if tok_raw_10 <= 0:
                                continue
                            q_rt = pt.jupiter_quote(addr, pt.USDC_MINT, tok_raw_10, use_cache=False)
                            if not q_rt:
                                log(f"W6 SKIP {tmeta.get('symbol')} round-trip sell failed")
                                continue
                            back_usdc = int(q_rt.get("outAmount", 0))
                            if back_usdc < base_usdc_raw * (1.0 - MAX_ROUNDTRIP_LOSS):
                                log(f"W6 SKIP {tmeta.get('symbol')} round-trip loss={(1 - back_usdc/base_usdc_raw)*100:.1f}%")
                                continue
                            imp_10 = _parse_impact(q_buy)
                            last = series[-1]
                            sym = tmeta.get("symbol", addr[:6])
                            entry_px_jup = (10.0 * EUR_USD) / (tok_raw_10 / 1e6)
                            pos_id = _open_position_atomic(
                                c6, addr, sym, now_ts, now_ts + HOLD_SECONDS_W6, 10.0, entry_px_jup,
                                tok_raw_10, sig6["liq"], last["vol5"], sig6["avg_trade"],
                                sig6["buy_ratio"], last.get("age"), imp_10, grads_1h, avg_vol5_1h,
                            )
                            if pos_id is None:
                                continue
                            schedule_latency_check(
                                lat_conn, "W6", pos_id, addr, "BUY", 10.0,
                                pt.USDC_MINT, addr, base_usdc_raw, tok_raw_10, imp_10,
                            )
                            log(f"W6 OPEN #{pos_id} {sym} sz=10e px={entry_px_jup:.8f} imp={imp_10:.2f}% age={last.get('age')}")
                            _send_unified_open(addr, sym, sig6, last, [{"wk": "W6", "id": pos_id, "sz": 10.0}])

                    # 6. Motore indipendente W7 [Breakout25k + SecOK + Age<=15m | Hold 30m | SL -25%]
                    w7_cfg = next((w for w in WALLETS if w["key"] == "W7"), None)
                    if w7_cfg and not cb_state.get("W7", (False, ""))[0] and not _STOP_EVENT.is_set():
                        c7 = conns["W7"]
                        for addr, series in by_token.items():
                            if _STOP_EVENT.is_set():
                                break
                            ok7, sig7 = pt.check_n1_signal(series, start_ts, now_ts)
                            if not ok7 or sig7["liq"] < 25000.0:
                                continue
                            last = series[-1]
                            age7 = last.get("age")
                            if age7 is None or age7 > 15.0:
                                continue
                            tmeta = meta.get(addr, {})
                            mint_ok = tmeta.get("mint_revoked") in (1, True, "1", "true", "True")
                            freeze_ok = tmeta.get("freeze_revoked") in (1, True, "1", "true", "True")
                            if not (mint_ok and freeze_ok):
                                continue
                            if c7.execute("SELECT 1 FROM positions WHERE token=? LIMIT 1", (addr,)).fetchone():
                                continue
                            if get_cash(c7) < 10.0:
                                continue
                            base_usdc_raw = int(round(10.0 * EUR_USD * 1e6))
                            q_buy = pt.jupiter_quote(pt.USDC_MINT, addr, base_usdc_raw, use_cache=False)
                            if not q_buy:
                                continue
                            tok_raw_10 = int(q_buy.get("outAmount", 0))
                            if tok_raw_10 <= 0:
                                continue
                            q_rt = pt.jupiter_quote(addr, pt.USDC_MINT, tok_raw_10, use_cache=False)
                            if not q_rt:
                                log(f"W7 SKIP {tmeta.get('symbol')} round-trip sell failed")
                                continue
                            back_usdc = int(q_rt.get("outAmount", 0))
                            if back_usdc < base_usdc_raw * (1.0 - MAX_ROUNDTRIP_LOSS):
                                log(f"W7 SKIP {tmeta.get('symbol')} round-trip loss={(1 - back_usdc/base_usdc_raw)*100:.1f}%")
                                continue
                            imp_10 = _parse_impact(q_buy)
                            sym = tmeta.get("symbol", addr[:6])
                            entry_px_jup = (10.0 * EUR_USD) / (tok_raw_10 / 1e6)
                            pos_id = _open_position_atomic(
                                c7, addr, sym, now_ts, now_ts + HOLD_SECONDS_W7, 10.0, entry_px_jup,
                                tok_raw_10, sig7["liq"], last["vol5"], sig7["avg_trade"],
                                sig7["buy_ratio"], age7, imp_10, grads_1h, avg_vol5_1h,
                            )
                            if pos_id is None:
                                continue
                            schedule_latency_check(
                                lat_conn, "W7", pos_id, addr, "BUY", 10.0,
                                pt.USDC_MINT, addr, base_usdc_raw, tok_raw_10, imp_10,
                            )
                            log(f"W7 OPEN #{pos_id} {sym} sz=10e px={entry_px_jup:.8f} imp={imp_10:.2f}% age={age7}")
                            _send_unified_open(addr, sym, sig7, last, [{"wk": "W7", "id": pos_id, "sz": 10.0}])

                    if now_ts - last_summary_ts >= 900.0:
                        last_summary_ts = now_ts
                        _op_map = {
                            wk: int(conns[wk].execute("SELECT COUNT(*) FROM positions WHERE status='OPEN'").fetchone()[0])
                            for wk in ("W1", "W2", "W3", "W4", "W5", "W6", "W7")
                        }
                        _log_scan_summary(
                            now_ts, by_token, grads_1h, _n1_scan_cnt, _w2_scan_cnt, _rej_scan_cnt, _op_map,
                            w5_p=_w5_pass_cnt, w5_r=_w5_rej_cnt, w6_p=_w6_pass_cnt, w6_r=_w6_rej_cnt,
                        )
                        _n1_scan_cnt = 0
                        _w2_scan_cnt = 0
                        _rej_scan_cnt = {}
                        _seen_n1_keys.clear()
                        _w5_pass_cnt = 0
                        _w5_rej_cnt = {}
                        _seen_w5_keys.clear()
                        _w6_pass_cnt = 0
                        _w6_rej_cnt = {}
                        _seen_w6_keys.clear()

                _flush_unified_closes(conns, now_ts)

                # 4. Controllo risorse VM ogni 5m + riepilogo giornaliero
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
                import html
                from tg_alerts import send_alert
                send_alert("wave2_loop_err", f"🚨 <b>ERRORE LOOP WAVE2 TRADER</b>\n<code>{html.escape(str(e))[:300]}</code>", cooldown_sec=900)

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
