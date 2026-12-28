import html
import os
import sqlite3
import sys
import time

BASE_DIR = "/home/azureuser/memecoin_bot"
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
import paper_trader as pt
import http_client

from datetime import datetime, timezone
CALLS_DB = os.path.join(BASE_DIR, "alpha_calls.db")
PAPER_DB = os.path.join(BASE_DIR, "alpha_paper.db")
MEMECOINS_DB = os.path.join(BASE_DIR, "memecoins.db")
TICKS_DB = os.path.join(BASE_DIR, "wave2_ticks.db")
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
ENTRY_USDC = 21.6  # ~20 EUR (allineato a entry_tok_raw di alpha_listener)
SIZE_EUR = 10.0
TP_MULT = 5.0
BE_ARM_MULT = 2.0
BE_FLOOR_MULT = 1.05
MAX_HOLD_SEC = 24 * 3600
MAX_IMPACT_PCT = 2.0
MAX_RC_SCORE = 50.0
MIN_LIQ_USD = 10000.0
VER_META_WAIT_SEC = 60.0  # wait this long after the call for Veritas' edit with top10/dev-linked
TIME_EXIT_GRACE_SEC = 600.0
LOOP_SLEEP_SEC = 4.0  # per-position gaps (12s fast poll, 60-120s otherwise) decide when a quote is due  # time exits retry a failed quote this long before using last_mult

EXCLUDED_MEME_SOURCES = frozenset(("gecko_fallback_pumpswap", "gecko_fallback_polluted"))

WALLETS = ("W_ALPHA", "W_ALPHA_BE", "W_SNOW", "W_SNOW_BE", "W_SNOW_PTP", "W_SNOW_PRO", "W_SNOW_PRO25", "W_SNOW_T18", "W_SNOW_T18_SW", "W_SNOW_S70_20", "W_SNOW_S70_25", "W_SNOW_S70_GH25", "W_SNOW_S70_GH25_VL2", "W_SNOW_T18_GH25", "W_SNOW_T18_CONF", "W_VERITAS", "W_VERITAS_PTP", "W_VERITAS_CLEAN", "W_VERITAS_BE", "W_VERITAS_FAST", "W_VERITAS_V3")


def log(msg: str):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def notify(msg: str):
    if "W_SNOW" in msg or "W_VERITAS" in msg:
        return
    try:
        pt.send_telegram(msg)
    except Exception as exc:
        log(f"ERR notify: {exc}")


def init_paper_db() -> sqlite3.Connection:
    conn = sqlite3.connect(PAPER_DB, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS meta (
            k TEXT PRIMARY KEY,
            v TEXT
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            wallet TEXT NOT NULL DEFAULT 'W_ALPHA',
            call_id INTEGER NOT NULL,
            entry_ts REAL NOT NULL,
            caller TEXT,
            mint TEXT NOT NULL,
            symbol TEXT,
            dex TEXT,
            entry_tok_raw INTEGER NOT NULL,
            entry_impact REAL,
            rc_score REAL,
            entry_liq REAL,
            size_eur REAL NOT NULL,
            peak_mult REAL DEFAULT 1.0,
            trough_mult REAL DEFAULT 1.0,
            last_mult REAL DEFAULT 1.0,
            last_check_ts REAL DEFAULT 0,
            status TEXT DEFAULT 'OPEN',
            exit_ts REAL,
            exit_mult REAL,
            exit_reason TEXT,
            pnl_eur REAL,
            UNIQUE(wallet, call_id)
        )
    """)

    pcols = {r[1] for r in conn.execute("PRAGMA table_info(positions)").fetchall()}
    for col, col_def in [
        ("tp1_done", "INTEGER DEFAULT 0"),
        ("tp1_mult", "REAL"),
        ("realized_eur", "REAL DEFAULT 0.0"),
        ("tp2_done", "INTEGER DEFAULT 0"),
        ("tp2_mult", "REAL"),
        ("grads_1h", "INTEGER"),
        ("jup_rt_spread_pct", "REAL"),
        ("entry_vl", "REAL"),
    ]:
        if col not in pcols:
            conn.execute(f"ALTER TABLE positions ADD COLUMN {col} {col_def};")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pos_status ON positions(status);")
    conn.commit()
    return conn


def get_grads_1h(ts_sec: float):
    try:
        lo_iso = datetime.fromtimestamp(ts_sec - 3600.0, tz=timezone.utc).isoformat()
        hi_iso = datetime.fromtimestamp(ts_sec, tz=timezone.utc).isoformat()
        mc = sqlite3.connect(f"file:{MEMECOINS_DB}?mode=ro", uri=True, timeout=3)
        mc.execute("PRAGMA query_only = ON")
        cnt = mc.execute(
            "SELECT COUNT(*) FROM tokens WHERE source='pumpfun_grad' AND first_seen_utc >= ? AND first_seen_utc <= ?",
            (lo_iso, hi_iso),
        ).fetchone()[0]
        mc.close()
        return int(cnt)
    except Exception as exc:
        log(f"ERR get_grads_1h: {exc}")
        return None


def get_token_pit_curve(mint: str, call_ts: float) -> tuple[bool, float | None]:
    """Point-in-time check in memecoins.db.tokens (strictly read-only):
    True iff mint is present with source not in GeckoTerminal fallbacks and first_seen_utc <= call_ts,
    plus its curve_duration_sec (or None)."""
    if not mint or not os.path.exists(MEMECOINS_DB):
        return False, None
    mc: sqlite3.Connection | None = None
    try:
        mc = sqlite3.connect(f"file:{MEMECOINS_DB}?mode=ro", uri=True, timeout=3)
        mc.execute("PRAGMA query_only = ON")
        cols = {r[1] for r in mc.execute("PRAGMA table_info(tokens)").fetchall()}
        curve_sel = "curve_duration_sec" if "curve_duration_sec" in cols else "NULL AS curve_duration_sec"
        row = mc.execute(
            f"SELECT first_seen_utc, source, {curve_sel} FROM tokens WHERE token_address = ? LIMIT 1",
            (mint,),
        ).fetchone()
        if not row:
            return False, None
        first_seen_utc, src, curve_dur = row
        if str(src or "") in EXCLUDED_MEME_SOURCES:
            return False, None
        if not first_seen_utc:
            return False, None
        f_ts = pt.parse_ts(first_seen_utc)
        if f_ts <= 0.0 or f_ts > float(call_ts):
            return False, None
        return True, (float(curve_dur) if curve_dur is not None else None)
    except Exception as exc:
        log(f"ERR get_token_pit_curve {mint[:8]}: {exc}")
        return False, None
    finally:
        if mc is not None:
            try:
                mc.close()
            except Exception:
                pass


def calc_jup_rt_spread_pct(mint: str, tok_raw: int):
    try:
        q = pt.jupiter_quote(mint, USDC_MINT, int(tok_raw), use_cache=False)
        if q and q.get("outAmount"):
            out_usdc = int(q["outAmount"]) / 1_000_000.0
            return round((1.0 - (out_usdc / ENTRY_USDC)) * 100.0, 3)
    except Exception:
        pass
    return None


_ALPHA_NM_CONN: sqlite3.Connection | None = None
_ALPHA_NM_CONN_PATH: str | None = None


def _get_alpha_nm_conn() -> sqlite3.Connection:
    global _ALPHA_NM_CONN, _ALPHA_NM_CONN_PATH
    if _ALPHA_NM_CONN is not None and _ALPHA_NM_CONN_PATH == TICKS_DB:
        return _ALPHA_NM_CONN
    if _ALPHA_NM_CONN is not None:
        try:
            _ALPHA_NM_CONN.close()
        except Exception:
            pass
        _ALPHA_NM_CONN = None
        _ALPHA_NM_CONN_PATH = None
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
    _ALPHA_NM_CONN = tconn
    _ALPHA_NM_CONN_PATH = TICKS_DB
    return tconn


def _record_alpha_near_miss(engine: str, reason: str, r, grads_1h=None, rt_spread=None):
    global _ALPHA_NM_CONN, _ALPHA_NM_CONN_PATH
    try:
        tconn = _get_alpha_nm_conn()
        cts = float(r["call_ts"] or time.time())
        ts_utc = datetime.fromtimestamp(cts, tz=timezone.utc).isoformat()
        imp_v = float(r["entry_price_impact"]) if r["entry_price_impact"] is not None else None
        liq_v = float(r["entry_liq"] or 0.0)
        px_v = float(r["entry_px_dex"]) if ("entry_px_dex" in r.keys() and r["entry_px_dex"]) else None
        tconn.execute(
            "INSERT INTO near_miss(ts_sec,ts_utc,source,engine,block_reason,token,symbol,"
            "entry_px,liq_usd,grads_1h,jup_impact_pct,jup_rt_spread_pct) "
            "VALUES(?,?,'ALPHA',?,?,?,?,?,?,?,?,?)",
            (cts, ts_utc, engine, reason, str(r["mint"]), str(r["symbol"] or r["mint"][:8])[:24],
             px_v, liq_v, grads_1h, imp_v, rt_spread),
        )
        tconn.commit()
    except Exception as exc:
        if _ALPHA_NM_CONN is not None:
            try:
                _ALPHA_NM_CONN.close()
            except Exception:
                pass
            _ALPHA_NM_CONN = None
            _ALPHA_NM_CONN_PATH = None
        log(f"ERR near_miss {engine}/{reason}: {exc}")


def _dex_pairs(mint: str) -> list[dict] | None:
    """Solana DexScreener pairs whose base token is mint; None if DexScreener failed twice."""
    import json as _js
    import urllib.request as _ur
    url = f"https://api.dexscreener.com/latest/dex/tokens/{mint}"
    req = _ur.Request(url, headers={"User-Agent": "alpha-paper/1.0"})
    for attempt in range(2):
        try:
            with http_client.open_url(req, timeout=6) as resp:
                data = _js.loads(resp.read().decode("utf-8"))
            return [
                p for p in (data.get("pairs") or [])
                if p.get("chainId") in (None, "solana") and (p.get("baseToken") or {}).get("address") == mint
            ]
        except Exception as exc:
            if attempt == 1:
                log(f"ERR DexScreener {mint[:8]}: {exc}")
                return None
            time.sleep(1.0)
    return None


def fetch_live_vl(mint: str):
    pairs = _dex_pairs(mint)
    if pairs is None:
        return None
    try:
        best_liq = -1.0
        best_vol5 = None
        for p in pairs:
            liq = float((p.get("liquidity") or {}).get("usd") or 0.0)
            if liq > best_liq:
                best_liq = liq
                best_vol5 = float(((p.get("volume") or {}).get("m5")) or 0.0)
        if best_liq > 0.0 and best_vol5 is not None:
            return round(best_vol5 / best_liq, 4)
    except Exception as exc:
        log(f"ERR fetch_live_vl {mint[:8]}: {exc}")
    return None


def _time_exit_mult(mint: str, mult, q_err: str, last_m, overdue_sec: float):
    """Exit multiple for a time exit; None means retry at the next check.

    Without a quote: a confirmed dead pool (no route + no pair or liq < $500) exits at 0x;
    otherwise wait up to TIME_EXIT_GRACE_SEC for a quote, then fall back to last_mult.
    """
    if mult is not None:
        return mult
    if q_err == "no_route":
        pairs = _dex_pairs(mint)
        if pairs is not None:
            best_liq = max((float((p.get("liquidity") or {}).get("usd") or 0.0) for p in pairs), default=0.0)
            if best_liq < 500.0:
                return 0.0
    if overdue_sec < TIME_EXIT_GRACE_SEC:
        return None
    return last_m if last_m is not None else 0.0


def get_meta(conn: sqlite3.Connection, key: str):
    row = conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    return row[0] if row else None


def set_meta(conn: sqlite3.Connection, key: str, val: str):
    conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)", (key, str(val)))
    conn.commit()


def wallet_summary(conn: sqlite3.Connection, wallet: str) -> str:
    rows = conn.execute(
        "SELECT pnl_eur, exit_reason FROM positions WHERE wallet=? AND status='CLOSED'",
        (wallet,),
    ).fetchall()
    open_n = conn.execute(
        "SELECT COUNT(*) FROM positions WHERE wallet=? AND status='OPEN'",
        (wallet,),
    ).fetchone()[0]
    n = len(rows)
    if n == 0:
        return f"0 chiusi · {open_n} aperti | Tot 0.00€"
    pnls = [r[0] or 0.0 for r in rows]
    tot = sum(pnls)
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    wr = len(wins) / n * 100
    gross_w = sum(wins)
    gross_l = abs(sum(losses))
    pf = f"{gross_w / gross_l:.2f}" if gross_l > 0 else ("∞" if gross_w > 0 else "0.00")
    tp5 = sum(1 for _, rsn in rows if rsn == "TP_5X")
    be_n = sum(1 for _, rsn in rows if rsn == "BE_2X")
    srt = sorted(pnls, reverse=True)
    ex2 = tot - sum(srt[:2]) if n > 2 else 0.0
    avg_w = (gross_w / len(wins)) if wins else 0.0
    avg_l = (sum(losses) / len(losses)) if losses else 0.0
    be_str = f" · BE: {be_n}" if wallet == "W_ALPHA_BE" else ""
    return (
        f"Tot <b>{tot:+.2f}€</b> ({n} chiusi · {open_n} aperti)\n"
        f"📈 WR {wr:.0f}% · PF {pf} · 5x: {tp5}/{n} ({tp5/n*100:.0f}%){be_str}\n"
        f"🧪 Ex-Top2: <b>{ex2:+.2f}€</b> · Avg W +{avg_w:.2f}€ / L {avg_l:.2f}€"
    )


def poll_new_calls(pconn: sqlite3.Connection):
    cconn = sqlite3.connect(f"file:{CALLS_DB}?mode=ro", uri=True, timeout=15)
    cconn.row_factory = sqlite3.Row
    try:
        last_id_str = get_meta(pconn, "last_call_id")
        if last_id_str is None:
            max_id = cconn.execute("SELECT COALESCE(MAX(id), 0) FROM calls").fetchone()[0]
            set_meta(pconn, "last_call_id", str(max_id))
            log(f"Inizializzato last_call_id={max_id} (solo call live da ora in poi)")
            return

        last_id = int(last_id_str)
        rows = cconn.execute(
            "SELECT * FROM calls WHERE id > ? ORDER BY id ASC", (last_id,)
        ).fetchall()
    finally:
        cconn.close()

    for r in rows:
        cid = r["id"]
        if (
            r["sender_username"] == "veritas"
            and ((r["ver_top10"] if "ver_top10" in r.keys() else None) is None
                 or (r["ver_bundler"] if "ver_bundler" in r.keys() else None) is None
                 or (r["ver_dev_linked"] if "ver_dev_linked" in r.keys() else None) is None)
            and (time.time() - float(r["call_ts"])) < VER_META_WAIT_SEC
        ):
            # Veritas edits its message with top10/dev-linked after posting: judge the call once
            # they arrive (or after VER_META_WAIT_SEC). Later calls wait with it: last_call_id stays here.
            break
        set_meta(pconn, "last_call_id", str(cid))

        is_snow = (r["sender_username"] == "sn0wiper")
        is_veritas = (r["sender_username"] == "veritas")
        if r["is_top_caller"] != 1 and not is_snow and not is_veritas:
            continue
        if r["entry_jup_ok"] != 1 or (r["entry_tok_raw"] or 0) <= 0:
            continue
        imp = r["entry_price_impact"]
        rc = r["rc_score"]
        liq = float(r["entry_liq"] or 0.0)
        mc = float(r["entry_mc"] or 0.0)
        grads_1h_pre = None
        entry_vl = None

        if is_snow:
            is_bc = r["snow_is_bc"] if "snow_is_bc" in r.keys() else None
            t10 = r["snow_top10"] if "snow_top10" in r.keys() else None
            dev = r["snow_dev"] if "snow_dev" in r.keys() else None
            sc = r["snow_score"] if "snow_score" in r.keys() else None
            if is_bc == 1 or liq < 6000.0 or not (5000.0 <= mc <= 50000.0):
                continue
            if imp is None or float(imp) <= 0.0 or float(imp) > 2.5:
                if imp is not None and 2.5 < float(imp) <= 4.0:
                    _record_alpha_near_miss("SNOW", "IMP_2_5_TO_4", r, grads_1h=get_grads_1h(float(r["call_ts"])))
                continue
            if (dev is not None and float(dev) > 2.0) or (t10 is not None and float(t10) > 25.0):
                continue
            if t10 is None or not (18.0 < float(t10) <= 25.0):
                continue
            grads_1h_pre = get_grads_1h(float(r["call_ts"]))
            gh_ok = (grads_1h_pre is not None and grads_1h_pre >= 25)
            sc_ok = (sc is not None and float(sc) >= 70.0)
            entry_vl = fetch_live_vl(r["mint"])
            if not sc_ok and sc is not None and 60.0 <= float(sc) < 70.0:
                _record_alpha_near_miss("SNOW", "SCORE_60_69", r, grads_1h=grads_1h_pre)
            if grads_1h_pre is not None and grads_1h_pre < 25:
                _record_alpha_near_miss("SNOW", "GRAD_H_LT_25", r, grads_1h=grads_1h_pre)
            # W_SNOW_S70_20, W_SNOW_S70_GH25, W_SNOW_T18_GH25 archiviati;
            # Nessun filtro su snow_note o snow_call_type (telemetria passiva).
            tw = []
            if sc_ok:
                tw.append("W_SNOW_S70_25")
                if gh_ok and entry_vl is not None and entry_vl < 2.0:
                    tw.append("W_SNOW_S70_GH25_VL2")
            if gh_ok:
                if float(imp) <= 2.0:
                    if entry_vl is not None and entry_vl < 2.0:
                        tw.append("W_SNOW_T18_CONF")
                    elif entry_vl is not None:
                        _record_alpha_near_miss("SNOW", "CONF_VL_GE_2", r, grads_1h=grads_1h_pre)
                    else:
                        _record_alpha_near_miss("SNOW", "CONF_VL_NA", r, grads_1h=grads_1h_pre)
            if not tw:
                continue
            target_wallets = tuple(tw)
        elif is_veritas:
            # W_VERITAS_PTP / CLEAN / BE / FAST archiviati; unico wallet attivo: W_VERITAS_V3
            vbnd = r["ver_bundler"] if "ver_bundler" in r.keys() else None
            if imp is None or float(imp) <= 0.0 or float(imp) > 3.0:
                if imp is not None and 3.0 < float(imp) <= 5.0:
                    _record_alpha_near_miss("VERITAS", "IMP_3_TO_5", r, grads_1h=get_grads_1h(float(r["call_ts"])))
                continue
            if vbnd is None or float(vbnd) > 20.0:
                continue
            in_db, curve_sec = get_token_pit_curve(r["mint"], float(r["call_ts"]))
            if not in_db or curve_sec is None or curve_sec < 90.0:
                continue
            entry_vl = fetch_live_vl(r["mint"])
            if entry_vl is None and "entry_vol5" in r.keys() and r["entry_vol5"] is not None and liq > 0.0:
                entry_vl = round(float(r["entry_vol5"]) / liq, 4)
            if entry_vl is None or float(entry_vl) >= 4.0:
                continue
            target_wallets = ("W_VERITAS_V3",)
        else:
            if imp is None or float(imp) <= 0.0 or float(imp) > MAX_IMPACT_PCT:
                continue
            if rc is not None and float(rc) > MAX_RC_SCORE:
                continue
            if liq < MIN_LIQ_USD:
                continue
            continue  # W_ALPHA_PAUSED

        sym = r["symbol"] or r["mint"][:8]
        caller = r["sender_username"] or str(r["sender_id"])
        dex = r["dex"] or "?"
        opened = []
        now_ts = time.time()
        grads_1h = grads_1h_pre if grads_1h_pre is not None else get_grads_1h(float(r["call_ts"]))
        rt_spread = calc_jup_rt_spread_pct(r["mint"], int(r["entry_tok_raw"]))

        for wk in target_wallets:
            try:
                pconn.execute("""
                    INSERT INTO positions (
                        wallet, call_id, entry_ts, caller, mint, symbol, dex,
                        entry_tok_raw, entry_impact, rc_score, entry_liq, size_eur,
                        peak_mult, trough_mult, last_mult, last_check_ts,
                        grads_1h, jup_rt_spread_pct, entry_vl
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1.0, 1.0, 1.0, ?, ?, ?, ?)
                """, (
                    wk, cid, float(r["call_ts"]), caller, r["mint"], sym, dex,
                    int(r["entry_tok_raw"]), float(imp), (float(rc) if rc is not None else None),
                    liq, SIZE_EUR, now_ts, grads_1h, rt_spread, entry_vl,
                ))
                opened.append(wk)
            except sqlite3.IntegrityError:
                continue

        if not opened:
            continue
        pconn.commit()

        log(f"OPEN {'+'.join(opened)} | {sym} ({dex}) | caller={caller} | liq=${liq:.0f} | imp={imp:.2f}% | vl={entry_vl if entry_vl is not None else 'N/D'} | rt={rt_spread if rt_spread is not None else 'N/D'}% | gh={grads_1h} | rc={rc}")
        rc_s = f"{rc:.0f}" if rc is not None else "N/D"
        notify(
            f"🟢 <b>{' + '.join(opened)} OPEN</b> — <b>{html.escape(sym)}</b>\n"
            f"👤 {html.escape(caller)} | DEX: {html.escape(dex)} | Size: <b>{SIZE_EUR:.0f}€</b>\n"
            f"💧 Liq: <b>${liq/1000:.1f}k</b> | Imp: <b>{imp:.2f}%</b> | RC: <b>{rc_s}</b>\n"
            f"🎯 Target: <b>TP 5x / 24h</b> (BE 2x→+5% su W_ALPHA_BE)\n"
            f"🔑 <code>{r['mint']}</code>"
        )


def check_open_positions(pconn: sqlite3.Connection):
    now_ts = time.time()
    rows = pconn.execute("""
        SELECT id, wallet, entry_ts, caller, mint, symbol, entry_tok_raw,
               peak_mult, trough_mult, last_mult, last_check_ts,
               COALESCE(tp1_done, 0), tp1_mult, COALESCE(realized_eur, 0.0),
               COALESCE(tp2_done, 0), tp2_mult
        FROM positions WHERE status='OPEN'
    """).fetchall()

    quote_cache: dict[tuple[str, int], tuple[float | None, str]] = {}
    due_keys: set[tuple[str, int]] = set()
    for _r in rows:
        _w, _ets, _mint, _traw, _pk, _lm, _lchk, _tp1d, _tp2d = _r[1], _r[2], _r[4], _r[6], _r[7], _r[9], _r[10], _r[11], _r[14]
        _age = now_ts - _ets
        _be_armed = (_w in ("W_ALPHA_BE", "W_SNOW_BE") and (_pk or 1.0) >= BE_ARM_MULT)
        if _w in ("W_SNOW", "W_SNOW_BE", "W_VERITAS"):
            _tp_t, _hlim = 2.5, 7200
        elif _w == "W_SNOW_PTP":
            _tp_t, _hlim = (3.5 if _tp1d else 2.0), 7200
        elif _w == "W_SNOW_PRO":
            _tp_t, _hlim = (3.5 if _tp2d else (2.0 if _tp1d else 1.5)), 7200
        elif _w in ("W_SNOW_PRO25", "W_SNOW_T18", "W_SNOW_T18_SW", "W_SNOW_S70_20", "W_SNOW_S70_25", "W_SNOW_S70_GH25", "W_SNOW_S70_GH25_VL2", "W_SNOW_T18_GH25", "W_SNOW_T18_CONF"):
            _tp_t, _hlim = (2.5 if _tp2d else (2.0 if _tp1d else 1.5)), 7200
        elif _w in ("W_VERITAS_PTP", "W_VERITAS_CLEAN", "W_VERITAS_BE", "W_VERITAS_FAST"):
            _tp_t, _hlim = (4.0 if _tp1d else 2.0), 14400
        elif _w == "W_VERITAS_V3":
            _tp_t, _hlim = 2.0, (21600 if _tp1d else 1800)
        else:
            _tp_t, _hlim = TP_MULT, MAX_HOLD_SEC
        _near = ((_lm or 0.0) >= (_tp_t * 0.8))
        if _w == "W_VERITAS_V3":
            _gap = 12.0 if (_near or _tp1d) else 30.0
        else:
            _gap = 12.0 if (_be_armed or _near or _tp1d or _tp2d) else (60.0 if _age < 10800 else 120.0)
        if _age >= _hlim or (now_ts - (_lchk or 0.0)) >= _gap:
            due_keys.add((_mint, int(_traw)))

    for pid, wallet, entry_ts, caller, mint, sym, tok_raw, peak_m, trough_m, last_m, last_chk, tp1_done, tp1_mult, realized_eur, tp2_done, tp2_mult in rows:
        age_sec = now_ts - entry_ts
        is_snow_w = wallet in ("W_SNOW", "W_SNOW_BE")
        is_snow_ptp = (wallet == "W_SNOW_PTP")
        is_snow_pro = (wallet == "W_SNOW_PRO")
        is_snow_pro25 = (wallet in ("W_SNOW_PRO25", "W_SNOW_T18", "W_SNOW_T18_SW", "W_SNOW_S70_20", "W_SNOW_S70_25", "W_SNOW_S70_GH25", "W_SNOW_S70_GH25_VL2", "W_SNOW_T18_GH25", "W_SNOW_T18_CONF"))
        is_ver_base = (wallet == "W_VERITAS")
        is_ver_ptp = (wallet in ("W_VERITAS_PTP", "W_VERITAS_CLEAN", "W_VERITAS_BE", "W_VERITAS_FAST"))
        is_ver_v3 = (wallet == "W_VERITAS_V3")
        be_armed = (wallet in ("W_ALPHA_BE", "W_SNOW_BE") and (peak_m or 1.0) >= BE_ARM_MULT)
        if is_snow_w or is_ver_base:
            tp_target = 2.5
            hold_limit = 7200
        elif is_snow_ptp:
            tp_target = 3.5 if tp1_done else 2.0
            hold_limit = 7200
        elif is_snow_pro:
            tp_target = 3.5 if tp2_done else (2.0 if tp1_done else 1.5)
            hold_limit = 7200
        elif is_snow_pro25:
            tp_target = 2.5 if tp2_done else (2.0 if tp1_done else 1.5)
            hold_limit = 7200
        elif is_ver_ptp:
            tp_target = 4.0 if tp1_done else 2.0
            hold_limit = 14400
        elif is_ver_v3:
            tp_target = 2.0
            hold_limit = 21600 if tp1_done else 1800
        else:
            tp_target = TP_MULT
            hold_limit = MAX_HOLD_SEC
        near_tp = ((last_m or 0.0) >= (tp_target * 0.8))
        min_gap = 12.0 if (be_armed or near_tp or tp1_done or tp2_done) else (60.0 if age_sec < 10800 else 120.0)
        if (mint, int(tok_raw)) not in due_keys:
            continue

        q_key = (mint, int(tok_raw))
        if q_key not in quote_cache:
            mult_val = None
            err_kind = "transient"
            try:
                q, err_kind, _ = pt.jupiter_quote_ex(mint, USDC_MINT, int(tok_raw), use_cache=False)
                if q and q.get("outAmount"):
                    mult_val = (int(q["outAmount"]) / 1_000_000.0) / ENTRY_USDC
            except Exception as exc:
                log(f"ERR jup quote {sym}: {exc}")
            quote_cache[q_key] = (mult_val, err_kind)

        mult, q_err = quote_cache[q_key]
        peak_m = peak_m if peak_m is not None else 1.0
        trough_m = trough_m if trough_m is not None else 1.0
        if mult is not None:
            peak_m = max(peak_m, mult)
            trough_m = min(trough_m, mult)
            last_m = mult

        exit_reason = None
        exit_mult = None
        if wallet in ("W_SNOW", "W_SNOW_BE", "W_VERITAS"):
            if mult is not None and mult >= 2.5:
                exit_reason = "TP_2_5X"
                exit_mult = mult
            elif wallet == "W_SNOW_BE" and mult is not None and peak_m >= BE_ARM_MULT and mult <= BE_FLOOR_MULT:
                exit_reason = "BE_2X"
                exit_mult = mult
            elif mult is not None and mult <= 0.75:
                exit_reason = "SL_25"
                exit_mult = mult
            elif age_sec >= 7200:
                exit_reason = "TIME_2H"
                exit_mult = _time_exit_mult(mint, mult, q_err, last_m, age_sec - hold_limit)
        elif wallet == "W_SNOW_PTP":
            if not tp1_done and mult is not None and mult >= 3.5:
                exit_reason = "TP_3_5X"
                exit_mult = mult
            elif not tp1_done and mult is not None and mult >= 2.0:
                tp1_done = 1
                tp1_mult = round(mult, 4)
                realized_eur = round((mult - 1.0) * (SIZE_EUR * 0.5), 2)
                pconn.execute(
                    "UPDATE positions SET tp1_done=1, tp1_mult=?, realized_eur=?, peak_mult=?, trough_mult=?, last_mult=?, last_check_ts=? WHERE id=?",
                    (tp1_mult, realized_eur, round(peak_m, 4), round(trough_m, 4), round(mult, 4), now_ts, pid),
                )
                pconn.commit()
                log(f"PARTIAL TP1 W_SNOW_PTP | {sym} | 50% @ {mult:.2f}x (realized {realized_eur:+.2f}€)")
                continue
            elif tp1_done and mult is not None and mult >= 3.5:
                exit_reason = "TP1_TP3_5X"
                exit_mult = mult
            elif mult is not None and mult <= 0.75:
                exit_reason = "TP1_SL25" if tp1_done else "SL_25"
                exit_mult = mult
            elif age_sec >= 7200:
                exit_reason = "TP1_TIME2H" if tp1_done else "TIME_2H"
                exit_mult = _time_exit_mult(mint, mult, q_err, last_m, age_sec - hold_limit)
        elif wallet in ("W_SNOW_PRO", "W_SNOW_PRO25", "W_SNOW_T18", "W_SNOW_T18_SW", "W_SNOW_S70_20", "W_SNOW_S70_25", "W_SNOW_S70_GH25", "W_SNOW_S70_GH25_VL2", "W_SNOW_T18_GH25", "W_SNOW_T18_CONF"):
            _ftp = 2.5 if wallet in ("W_SNOW_PRO25", "W_SNOW_T18", "W_SNOW_T18_SW", "W_SNOW_S70_20", "W_SNOW_S70_25", "W_SNOW_S70_GH25", "W_SNOW_S70_GH25_VL2", "W_SNOW_T18_GH25", "W_SNOW_T18_CONF") else 3.5
            _ftag = "TP2_5X" if wallet in ("W_SNOW_PRO25", "W_SNOW_T18", "W_SNOW_T18_SW", "W_SNOW_S70_20", "W_SNOW_S70_25", "W_SNOW_S70_GH25", "W_SNOW_S70_GH25_VL2", "W_SNOW_T18_GH25", "W_SNOW_T18_CONF") else "TP3_5X"
            _rtag = "TP_2_5X" if wallet in ("W_SNOW_PRO25", "W_SNOW_T18", "W_SNOW_T18_SW", "W_SNOW_S70_20", "W_SNOW_S70_25", "W_SNOW_S70_GH25", "W_SNOW_S70_GH25_VL2", "W_SNOW_T18_GH25", "W_SNOW_T18_CONF") else "TP_3_5X"
            if not tp1_done and mult is not None and mult >= _ftp:
                exit_reason = _rtag
                exit_mult = mult
            elif not tp1_done and mult is not None and mult >= 2.0:
                tp1_done = 1
                tp2_done = 1
                m_r = round(mult, 4)
                realized_eur = round((mult - 1.0) * (SIZE_EUR * 0.7), 2)
                pconn.execute(
                    "UPDATE positions SET tp1_done=1, tp1_mult=?, tp2_done=1, tp2_mult=?, realized_eur=?, peak_mult=?, trough_mult=?, last_mult=?, last_check_ts=? WHERE id=?",
                    (m_r, m_r, realized_eur, round(peak_m, 4), round(trough_m, 4), m_r, now_ts, pid),
                )
                pconn.commit()
                log(f"PARTIAL TP1+TP2 {wallet} | {sym} | 70% @ {mult:.2f}x (realized {realized_eur:+.2f}€)")
                continue
            elif not tp1_done and mult is not None and mult >= 1.5:
                tp1_done = 1
                m_r = round(mult, 4)
                realized_eur = round((mult - 1.0) * (SIZE_EUR * 0.4), 2)
                pconn.execute(
                    "UPDATE positions SET tp1_done=1, tp1_mult=?, realized_eur=?, peak_mult=?, trough_mult=?, last_mult=?, last_check_ts=? WHERE id=?",
                    (m_r, realized_eur, round(peak_m, 4), round(trough_m, 4), m_r, now_ts, pid),
                )
                pconn.commit()
                log(f"PARTIAL TP1 {wallet} | {sym} | 40% @ {mult:.2f}x (realized {realized_eur:+.2f}€)")
                continue
            elif tp1_done and not tp2_done and mult is not None and mult >= _ftp:
                exit_reason = "TP1_" + _ftag
                exit_mult = mult
            elif tp1_done and not tp2_done and mult is not None and mult >= 2.0:
                tp2_done = 1
                m_r = round(mult, 4)
                realized_eur = round(realized_eur + (mult - 1.0) * (SIZE_EUR * 0.3), 2)
                pconn.execute(
                    "UPDATE positions SET tp2_done=1, tp2_mult=?, realized_eur=?, peak_mult=?, trough_mult=?, last_mult=?, last_check_ts=? WHERE id=?",
                    (m_r, realized_eur, round(peak_m, 4), round(trough_m, 4), m_r, now_ts, pid),
                )
                pconn.commit()
                log(f"PARTIAL TP2 {wallet} | {sym} | +30% @ {mult:.2f}x (realized {realized_eur:+.2f}€)")
                continue
            elif tp2_done and mult is not None and mult >= _ftp:
                exit_reason = "TP2_" + _ftag
                exit_mult = mult
            elif mult is not None and mult <= 0.75:
                exit_reason = "TP2_SL25" if tp2_done else ("TP1_SL25" if tp1_done else "SL_25")
                exit_mult = mult
            elif age_sec >= 7200:
                exit_reason = "TP2_TIME2H" if tp2_done else ("TP1_TIME2H" if tp1_done else "TIME_2H")
                exit_mult = _time_exit_mult(mint, mult, q_err, last_m, age_sec - hold_limit)
        elif wallet in ("W_VERITAS_PTP", "W_VERITAS_CLEAN", "W_VERITAS_BE", "W_VERITAS_FAST"):
            has_be = wallet in ("W_VERITAS_BE", "W_VERITAS_FAST")
            is_fast = (wallet == "W_VERITAS_FAST")
            sl_thr = 0.82 if is_fast else 0.75
            sl_tag = "SL_18" if is_fast else "SL_25"
            if not tp1_done and mult is not None and mult >= 4.0:
                exit_reason = "TP_4X"
                exit_mult = mult
            elif not tp1_done and mult is not None and mult >= 2.0:
                tp1_done = 1
                tp1_mult = round(mult, 4)
                realized_eur = round((mult - 1.0) * (SIZE_EUR * 0.5), 2)
                pconn.execute(
                    "UPDATE positions SET tp1_done=1, tp1_mult=?, realized_eur=?, peak_mult=?, trough_mult=?, last_mult=?, last_check_ts=? WHERE id=?",
                    (tp1_mult, realized_eur, round(peak_m, 4), round(trough_m, 4), round(mult, 4), now_ts, pid),
                )
                pconn.commit()
                log(f"PARTIAL TP1 {wallet} | {sym} | 50% @ {mult:.2f}x (realized {realized_eur:+.2f}€)")
                continue
            elif tp1_done and mult is not None and mult >= 4.0:
                exit_reason = "TP1_TP4X"
                exit_mult = mult
            elif tp1_done and has_be and mult is not None and mult <= 1.05:
                exit_reason = "TP1_BE"
                exit_mult = mult
            elif not tp1_done and mult is not None and mult <= sl_thr:
                exit_reason = sl_tag
                exit_mult = mult
            elif tp1_done and not has_be and mult is not None and mult <= 0.75:
                exit_reason = "TP1_SL25"
                exit_mult = mult
            elif is_fast and not tp1_done and age_sec >= 900 and mult is not None and mult < 1.00:
                exit_reason = "DEAD_15M"
                exit_mult = mult
            elif age_sec >= 14400:
                exit_reason = "TP1_TIME4H" if tp1_done else "TIME_4H"
                exit_mult = _time_exit_mult(mint, mult, q_err, last_m, age_sec - hold_limit)
        elif wallet == "W_VERITAS_V3":
            # NO SL_25: 100% TIME_30M se non tocca >=2.0x entro 30m;
            # se tocca >=2.0x entro 30m: vendi 55% (TP1_HM_2X) e porta 45% in TRAIL_30 (-30% dal picco) fino a TIME_6H.
            if not tp1_done and mult is not None and mult >= 2.0 and age_sec <= 1800:
                tp1_done = 1
                tp1_mult = round(mult, 4)
                realized_eur = round((mult - 1.0) * (SIZE_EUR * 0.55), 2)
                pconn.execute(
                    "UPDATE positions SET tp1_done=1, tp1_mult=?, realized_eur=?, peak_mult=?, trough_mult=?, last_mult=?, last_check_ts=? WHERE id=?",
                    (tp1_mult, realized_eur, round(peak_m, 4), round(trough_m, 4), round(mult, 4), now_ts, pid),
                )
                pconn.commit()
                log(f"PARTIAL TP1_HM_2X W_VERITAS_V3 | {sym} | 55% @ {mult:.2f}x (realized {realized_eur:+.2f}€)")
                continue
            elif not tp1_done and age_sec >= 1800:
                exit_reason = "TIME_30M"
                exit_mult = _time_exit_mult(mint, mult, q_err, last_m, age_sec - 1800)
            elif tp1_done and mult is not None and peak_m > 0 and mult <= peak_m * 0.70:
                exit_reason = "TP1_HM_TRAIL_30"
                exit_mult = mult
            elif tp1_done and age_sec >= 21600:
                exit_reason = "TP1_HM_TIME_6H"
                exit_mult = _time_exit_mult(mint, mult, q_err, last_m, age_sec - 21600)
        else:
            if mult is not None and mult >= TP_MULT:
                exit_reason = "TP_5X"
                exit_mult = mult
            elif wallet == "W_ALPHA_BE" and mult is not None and peak_m >= BE_ARM_MULT and mult <= BE_FLOOR_MULT:
                exit_reason = "BE_2X"
                exit_mult = mult
            elif age_sec >= MAX_HOLD_SEC:
                exit_reason = "TIME_24H"
                exit_mult = _time_exit_mult(mint, mult, q_err, last_m, age_sec - hold_limit)

        if exit_reason and exit_mult is None:
            exit_reason = None  # time exit without a usable quote yet: retry at the next check

        if exit_reason:
            if wallet == "W_VERITAS_V3" and tp1_done:
                pnl = realized_eur + (exit_mult - 1.0) * (SIZE_EUR * 0.45)
            elif wallet in ("W_VERITAS_PTP", "W_VERITAS_CLEAN", "W_VERITAS_BE", "W_VERITAS_FAST", "W_SNOW_PTP") and tp1_done:
                pnl = realized_eur + (exit_mult - 1.0) * (SIZE_EUR * 0.5)
            elif wallet in ("W_SNOW_PRO", "W_SNOW_PRO25", "W_SNOW_T18", "W_SNOW_T18_SW", "W_SNOW_S70_20", "W_SNOW_S70_25", "W_SNOW_S70_GH25", "W_SNOW_S70_GH25_VL2", "W_SNOW_T18_GH25", "W_SNOW_T18_CONF"):
                rem_frac = 0.3 if tp2_done else (0.6 if tp1_done else 1.0)
                pnl = realized_eur + (exit_mult - 1.0) * (SIZE_EUR * rem_frac)
            else:
                pnl = (exit_mult - 1.0) * SIZE_EUR
            pconn.execute("""
                UPDATE positions
                SET status='CLOSED', exit_ts=?, exit_mult=?, exit_reason=?, pnl_eur=?,
                    peak_mult=?, trough_mult=?, last_mult=?, last_check_ts=?
                WHERE id=?
            """, (
                now_ts, round(exit_mult, 4), exit_reason, round(pnl, 2),
                round(peak_m, 4), round(trough_m, 4), round(exit_mult, 4), now_ts, pid,
            ))
            pconn.commit()

            icon = "🚀" if pnl > 0 else ("🛡️" if exit_reason == "BE_2X" else "🔴")
            log(f"CLOSE {wallet} [{exit_reason}] | {sym} | {exit_mult:.2f}x (pk {peak_m:.2f}x / min {trough_m:.2f}x) | PnL={pnl:+.2f}€")
            notify(
                f"{icon} <b>{wallet} CLOSE [{exit_reason}]</b> — <b>{html.escape(sym)}</b>\n"
                f"💰 Exit: <b>{exit_mult:.2f}x</b> (Picco {peak_m:.2f}x · Min {trough_m:.2f}x) | PnL: <b>{pnl:+.2f}€</b>\n"
                f"👤 {html.escape(caller or '?')}\n"
                f"📊 {wallet_summary(pconn, wallet)}"
            )
        else:
            # A failed quote keeps last_check_ts, so the position is retried at the next loop
            # instead of waiting its 60-120s gap without any SL/TP check.
            pconn.execute(
                "UPDATE positions SET peak_mult=?, trough_mult=?, last_mult=?, last_check_ts=? WHERE id=?",
                (round(peak_m, 4), round(trough_m, 4), round(last_m, 4) if last_m is not None else None,
                 now_ts if mult is not None else last_chk, pid),
            )
            pconn.commit()


def main():
    pconn = init_paper_db()
    log("Alpha Paper Wallets avviati: W_SNOW (S70_25, S70_GH25_VL2, T18_CONF) + W_VERITAS_V3 (V3_TIME30 + Curve>=90s) | 10€")
    while True:
        for step in (poll_new_calls, check_open_positions):
            try:
                step(pconn)
            except Exception as exc:
                log(f"ERR {step.__name__}: {exc}")
                if pconn.in_transaction:
                    pconn.rollback()
        time.sleep(LOOP_SLEEP_SEC)


if __name__ == "__main__":
    main()
