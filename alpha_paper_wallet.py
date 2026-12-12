import html
import os
import sqlite3
import sys
import time

BASE_DIR = "/home/azureuser/memecoin_bot"
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
import paper_trader as pt

CALLS_DB = os.path.join(BASE_DIR, "alpha_calls.db")
PAPER_DB = os.path.join(BASE_DIR, "alpha_paper.db")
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

WALLETS = ("W_ALPHA", "W_ALPHA_BE")


def log(msg: str):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def notify(msg: str):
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

    tbl = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='positions'"
    ).fetchone()

    if tbl is None:
        conn.execute("""
            CREATE TABLE positions (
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
    else:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(positions)").fetchall()}
        if "wallet" not in cols or "trough_mult" not in cols:
            log("Migrazione tabella positions -> aggiunta wallet, trough_mult e UNIQUE(wallet, call_id)")
            conn.execute("ALTER TABLE positions RENAME TO positions_old;")
            conn.execute("""
                CREATE TABLE positions (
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
            liq_expr = "entry_liq" if "entry_liq" in cols else "NULL"
            conn.execute(f"""
                INSERT INTO positions (
                    wallet, call_id, entry_ts, caller, mint, symbol, dex,
                    entry_tok_raw, entry_impact, rc_score, entry_liq, size_eur,
                    peak_mult, trough_mult, last_mult, last_check_ts,
                    status, exit_ts, exit_mult, exit_reason, pnl_eur
                )
                SELECT
                    'W_ALPHA', call_id, entry_ts, caller, mint, symbol, dex,
                    entry_tok_raw, entry_impact, rc_score, {liq_expr}, size_eur,
                    peak_mult, MIN(1.0, COALESCE(last_mult, 1.0)), last_mult, last_check_ts,
                    status, exit_ts, exit_mult, exit_reason, pnl_eur
                FROM positions_old
            """)
            conn.execute("DROP TABLE positions_old;")

    conn.commit()
    return conn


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
        set_meta(pconn, "last_call_id", str(cid))

        if r["is_top_caller"] != 1:
            continue
        if r["entry_jup_ok"] != 1 or (r["entry_tok_raw"] or 0) <= 0:
            continue
        imp = r["entry_price_impact"]
        if imp is None or float(imp) > MAX_IMPACT_PCT:
            continue
        rc = r["rc_score"]
        if rc is not None and float(rc) > MAX_RC_SCORE:
            continue
        liq = float(r["entry_liq"] or 0.0)
        if liq < MIN_LIQ_USD:
            continue

        sym = r["symbol"] or r["mint"][:8]
        caller = r["sender_username"] or str(r["sender_id"])
        dex = r["dex"] or "?"
        opened = []
        now_ts = time.time()

        for wk in WALLETS:
            try:
                pconn.execute("""
                    INSERT INTO positions (
                        wallet, call_id, entry_ts, caller, mint, symbol, dex,
                        entry_tok_raw, entry_impact, rc_score, entry_liq, size_eur,
                        peak_mult, trough_mult, last_mult, last_check_ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1.0, 1.0, 1.0, ?)
                """, (
                    wk, cid, float(r["call_ts"]), caller, r["mint"], sym, dex,
                    int(r["entry_tok_raw"]), float(imp), (float(rc) if rc is not None else None),
                    liq, SIZE_EUR, now_ts,
                ))
                opened.append(wk)
            except sqlite3.IntegrityError:
                continue

        if not opened:
            continue
        pconn.commit()

        log(f"OPEN {'+'.join(opened)} | {sym} ({dex}) | caller={caller} | liq=${liq:.0f} | imp={imp:.2f}% | rc={rc}")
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
               peak_mult, trough_mult, last_mult, last_check_ts
        FROM positions WHERE status='OPEN'
    """).fetchall()

    quote_cache: dict[tuple[str, int], float | None] = {}

    for pid, wallet, entry_ts, caller, mint, sym, tok_raw, peak_m, trough_m, last_m, last_chk in rows:
        age_sec = now_ts - entry_ts
        be_armed = (wallet == "W_ALPHA_BE" and (peak_m or 1.0) >= BE_ARM_MULT)
        near_tp = ((last_m or 0.0) >= (TP_MULT * 0.8))
        min_gap = 12.0 if (be_armed or near_tp) else (60.0 if age_sec < 10800 else 120.0)
        if age_sec < MAX_HOLD_SEC and (now_ts - (last_chk or 0.0)) < min_gap:
            continue

        q_key = (mint, int(tok_raw))
        if q_key not in quote_cache:
            mult_val = None
            try:
                q = pt.jupiter_quote(mint, USDC_MINT, int(tok_raw))
                if q and q.get("outAmount"):
                    mult_val = (int(q["outAmount"]) / 1_000_000.0) / ENTRY_USDC
            except Exception as exc:
                log(f"ERR jup quote {sym}: {exc}")
            quote_cache[q_key] = mult_val

        mult = quote_cache[q_key]
        peak_m = peak_m if peak_m is not None else 1.0
        trough_m = trough_m if trough_m is not None else 1.0
        if mult is not None:
            peak_m = max(peak_m, mult)
            trough_m = min(trough_m, mult)
            last_m = mult

        exit_reason = None
        exit_mult = None
        if mult is not None and mult >= TP_MULT:
            exit_reason = "TP_5X"
            exit_mult = mult
        elif wallet == "W_ALPHA_BE" and mult is not None and peak_m >= BE_ARM_MULT and mult <= BE_FLOOR_MULT:
            exit_reason = "BE_2X"
            exit_mult = mult
        elif age_sec >= MAX_HOLD_SEC:
            exit_reason = "TIME_24H"
            exit_mult = mult if mult is not None else (last_m if last_m is not None else 0.0)

        if exit_reason:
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
            pconn.execute(
                "UPDATE positions SET peak_mult=?, trough_mult=?, last_mult=?, last_check_ts=? WHERE id=?",
                (round(peak_m, 4), round(trough_m, 4), round(last_m, 4), now_ts, pid),
            )
            pconn.commit()


def main():
    pconn = init_paper_db()
    log("Alpha Paper Wallets avviati: W_ALPHA (TP 5x/24h) + W_ALPHA_BE (BE 2x->1.05x + TP 5x/24h) | Liq>=$10k | 10€")
    while True:
        try:
            poll_new_calls(pconn)
            check_open_positions(pconn)
        except Exception as exc:
            log(f"ERR main loop: {exc}")
        time.sleep(15)


if __name__ == "__main__":
    main()
