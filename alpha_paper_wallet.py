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
MAX_HOLD_SEC = 24 * 3600
MAX_IMPACT_PCT = 2.0
MAX_RC_SCORE = 50.0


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
    conn.execute("""
        CREATE TABLE IF NOT EXISTS positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            call_id INTEGER UNIQUE NOT NULL,
            entry_ts REAL NOT NULL,
            caller TEXT,
            mint TEXT NOT NULL,
            symbol TEXT,
            dex TEXT,
            entry_tok_raw INTEGER NOT NULL,
            entry_impact REAL,
            rc_score REAL,
            size_eur REAL NOT NULL,
            peak_mult REAL DEFAULT 1.0,
            last_mult REAL DEFAULT 1.0,
            last_check_ts REAL DEFAULT 0,
            status TEXT DEFAULT 'OPEN',
            exit_ts REAL,
            exit_mult REAL,
            exit_reason TEXT,
            pnl_eur REAL
        )
    """)
    conn.commit()
    return conn


def get_meta(conn: sqlite3.Connection, key: str):
    row = conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    return row[0] if row else None


def set_meta(conn: sqlite3.Connection, key: str, val: str):
    conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)", (key, str(val)))
    conn.commit()


def wallet_summary(conn: sqlite3.Connection) -> str:
    rows = conn.execute("SELECT pnl_eur, exit_reason FROM positions WHERE status='CLOSED'").fetchall()
    open_n = conn.execute("SELECT COUNT(*) FROM positions WHERE status='OPEN'").fetchone()[0]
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
    srt = sorted(pnls, reverse=True)
    ex2 = tot - sum(srt[:2]) if n > 2 else 0.0
    avg_w = (gross_w / len(wins)) if wins else 0.0
    avg_l = (sum(losses) / len(losses)) if losses else 0.0
    return (
        f"Tot <b>{tot:+.2f}€</b> ({n} chiusi · {open_n} aperti)\n"
        f"📈 WR {wr:.0f}% · PF {pf} · 5x: {tp5}/{n} ({tp5/n*100:.0f}%)\n"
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

        sym = r["symbol"] or r["mint"][:8]
        caller = r["sender_username"] or str(r["sender_id"])
        dex = r["dex"] or "?"
        try:
            pconn.execute("""
                INSERT INTO positions (
                    call_id, entry_ts, caller, mint, symbol, dex,
                    entry_tok_raw, entry_impact, rc_score, size_eur, last_check_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                cid, float(r["call_ts"]), caller, r["mint"], sym, dex,
                int(r["entry_tok_raw"]), float(imp), (float(rc) if rc is not None else None),
                SIZE_EUR, time.time(),
            ))
            pconn.commit()
        except sqlite3.IntegrityError:
            continue

        log(f"OPEN W_ALPHA | {sym} ({dex}) | caller={caller} | imp={imp:.2f}% | rc={rc}")
        rc_s = f"{rc:.0f}" if rc is not None else "N/D"
        notify(
            f"🟢 <b>W_ALPHA OPEN</b> — <b>{html.escape(sym)}</b>\n"
            f"👤 {html.escape(caller)} | DEX: {html.escape(dex)} | Size: <b>{SIZE_EUR:.0f}€</b>\n"
            f"📊 Imp: <b>{imp:.2f}%</b> | RC: <b>{rc_s}</b> | Target: <b>TP {TP_MULT:.0f}x / 24h</b>\n"
            f"🔑 <code>{r['mint']}</code>"
        )


def check_open_positions(pconn: sqlite3.Connection):
    now_ts = time.time()
    rows = pconn.execute("""
        SELECT id, entry_ts, caller, mint, symbol, entry_tok_raw, peak_mult, last_mult, last_check_ts
        FROM positions WHERE status='OPEN'
    """).fetchall()

    for pid, entry_ts, caller, mint, sym, tok_raw, peak_m, last_m, last_chk in rows:
        age_sec = now_ts - entry_ts
        min_gap = 60.0 if age_sec < 3600 else 300.0
        if age_sec < MAX_HOLD_SEC and (now_ts - (last_chk or 0.0)) < min_gap:
            continue

        mult = None
        try:
            q = pt.jupiter_quote(mint, USDC_MINT, int(tok_raw))
            if q and q.get("outAmount"):
                mult = (int(q["outAmount"]) / 1_000_000.0) / ENTRY_USDC
        except Exception as exc:
            log(f"ERR jup quote {sym}: {exc}")

        if mult is not None:
            peak_m = max(peak_m or 1.0, mult)
            last_m = mult

        exit_reason = None
        exit_mult = None
        if mult is not None and mult >= TP_MULT:
            exit_reason = "TP_5X"
            exit_mult = mult
        elif age_sec >= MAX_HOLD_SEC:
            exit_reason = "TIME_24H"
            exit_mult = mult if mult is not None else (last_m if last_m is not None else 0.0)

        if exit_reason:
            pnl = (exit_mult - 1.0) * SIZE_EUR
            pconn.execute("""
                UPDATE positions
                SET status='CLOSED', exit_ts=?, exit_mult=?, exit_reason=?, pnl_eur=?,
                    peak_mult=?, last_mult=?, last_check_ts=?
                WHERE id=?
            """, (now_ts, round(exit_mult, 4), exit_reason, round(pnl, 2), round(peak_m, 4), round(exit_mult, 4), now_ts, pid))
            pconn.commit()

            icon = "🚀" if pnl > 0 else "🔴"
            log(f"CLOSE W_ALPHA [{exit_reason}] | {sym} | {exit_mult:.2f}x | PnL={pnl:+.2f}€")
            notify(
                f"{icon} <b>W_ALPHA CLOSE [{exit_reason}]</b> — <b>{html.escape(sym)}</b>\n"
                f"💰 Exit: <b>{exit_mult:.2f}x</b> (Picco {peak_m:.2f}x) | PnL: <b>{pnl:+.2f}€</b>\n"
                f"👤 {html.escape(caller or '?')}\n📊 {wallet_summary(pconn)}"
            )
        else:
            pconn.execute(
                "UPDATE positions SET peak_mult=?, last_mult=?, last_check_ts=? WHERE id=?",
                (round(peak_m, 4), round(last_m, 4), now_ts, pid),
            )
            pconn.commit()


def main():
    pconn = init_paper_db()
    log("W_ALPHA Paper Wallet avviato (TOP + Imp<=2% + RC<=50 | TP 5x / 24h | 10€)")
    while True:
        try:
            poll_new_calls(pconn)
            check_open_positions(pconn)
        except Exception as exc:
            log(f"ERR main loop: {exc}")
        time.sleep(15)


if __name__ == "__main__":
    main()
