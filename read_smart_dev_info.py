import sqlite3
from typing import Dict, Any

DB_URI = "file:/home/azureuser/memecoin_bot/memecoins.db?mode=ro"


def get_token_smart_dev_summary(token_address: str) -> Dict[str, Any]:
    """Restituisce in sola lettura segnali smart e storico deployer per un token."""
    out = {
        "smart_count": 0,
        "smart_wallets": [],
        "deployer": None,
        "dev_tokens": 0,
        "dev_rugs": 0,
        "dev_runners": 0,
    }
    if not token_address:
        return out

    try:
        conn = sqlite3.connect(DB_URI, uri=True, timeout=3.0)
        cur = conn.cursor()

        tables = {
            r[0]
            for r in cur.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }

        deployer = None
        if "smart_signals" in tables:
            rows = cur.execute(
                """
                SELECT wallet, notes
                FROM smart_signals
                WHERE token_address = ?
                ORDER BY id DESC
                """,
                (token_address,),
            ).fetchall()
            wallets = []
            for w, notes in rows:
                if w and w not in wallets:
                    wallets.append(w)
                if not deployer and notes and notes.startswith("dev_mapped:"):
                    deployer = notes.split("dev_mapped:", 1)[1].strip() or None

            out["smart_count"] = len(wallets)
            out["smart_wallets"] = wallets[:5]
            out["deployer"] = deployer

        if deployer and "dev_profiles" in tables:
            drow = cur.execute(
                """
                SELECT tokens_seen, rugs_seen, runners_seen
                FROM dev_profiles
                WHERE deployer_wallet = ?
                """,
                (deployer,),
            ).fetchone()
            if drow:
                out["dev_tokens"] = int(drow[0] or 0)
                out["dev_rugs"] = int(drow[1] or 0)
                out["dev_runners"] = int(drow[2] or 0)

        conn.close()
    except Exception:
        # In sola osservazione: mai far fallire /coin o il bot per un errore di lettura
        pass

    return out


def format_smart_dev_line(token_address: str) -> str:
    """Formatta una riga compatta e leggibile per /coin o log."""
    info = get_token_smart_dev_summary(token_address)
    parts = []

    if info["smart_count"] > 0:
        short_w = ", ".join(w[:6] for w in info["smart_wallets"][:3])
        parts.append(f"Smart: {info['smart_count']} ({short_w})")
    else:
        parts.append("Smart: 0")

    if info["deployer"]:
        dev_short = info["deployer"][:6]
        parts.append(
            f"Dev {dev_short}: {info['dev_runners']} run / {info['dev_rugs']} rug su {info['dev_tokens']}"
        )
    else:
        parts.append("Dev: n/d")

    return " | ".join(parts)


if __name__ == "__main__":
    import sys
    addr = sys.argv[1] if len(sys.argv) > 1 else ""
    print(format_smart_dev_line(addr))


def build_smart_status_message() -> str:
    """Riepilogo in sola lettura di smart_wallets, stima performance token e dev_profiles."""
    import html

    lines = ["🕵️ <b>SMART MONEY &amp; DEV (SOLA OSSERVAZIONE)</b>"]
    try:
        conn = sqlite3.connect(DB_URI, uri=True, timeout=3.0)
        cur = conn.cursor()
        tables = {
            r[0]
            for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }

        if "smart_wallets" not in tables:
            conn.close()
            return "\n".join(lines + ["• Tabella <code>smart_wallets</code> non ancora presente."])

        tot_sig = cur.execute("SELECT COUNT(*) FROM smart_signals").fetchone()[0] if "smart_signals" in tables else 0
        last_upd = cur.execute("SELECT MAX(ts_utc) FROM smart_signals").fetchone()[0] if "smart_signals" in tables else None
        tot_dev = cur.execute("SELECT COUNT(*) FROM dev_profiles").fetchone()[0] if "dev_profiles" in tables else 0
        upd_txt = f" ({html.escape(str(last_upd))} UTC)" if last_upd else ""
        lines.append(f"⚠️ <i>Modulo in pausa — dati fermi all'ultimo aggiornamento{upd_txt}</i>")

        perf_sql = """
        WITH sig_tokens AS (
            SELECT DISTINCT
                wallet,
                token_address
            FROM smart_signals
            WHERE token_address IS NOT NULL
              AND token_address != ''
        ),
        snap_bounds AS (
            SELECT
                s.token_address,
                MIN(s.id) AS first_id,
                MAX(s.id) AS last_id
            FROM snapshots s
            JOIN (SELECT DISTINCT token_address FROM sig_tokens) st
              ON st.token_address = s.token_address
            WHERE s.price_usd > 0
            GROUP BY s.token_address
        ),
        token_perf AS (
            SELECT
                sb.token_address,
                CASE
                    WHEN f.price_usd > 0 AND l.price_usd > 0
                    THEN ((l.price_usd - f.price_usd) / f.price_usd) * 100.0
                    ELSE NULL
                END AS pct_move
            FROM snap_bounds sb
            JOIN snapshots f ON f.id = sb.first_id
            JOIN snapshots l ON l.id = sb.last_id
        ),
        wallet_stats AS (
            SELECT
                w.wallet,
                w.tx_per_hour,
                w.swap_pct,
                w.runner_hits,
                w.status,
                COUNT(st.token_address) AS tok_cnt,
                COUNT(tp.pct_move) AS prz_cnt,
                SUM(CASE WHEN tp.pct_move > 0 THEN 1 ELSE 0 END) AS green_cnt,
                AVG(tp.pct_move) AS avg_pct,
                MAX(tp.pct_move) AS best_pct,
                MIN(tp.pct_move) AS worst_pct
            FROM smart_wallets w
            LEFT JOIN sig_tokens st ON st.wallet = w.wallet
            LEFT JOIN token_perf tp ON tp.token_address = st.token_address
            GROUP BY w.wallet
        ),
        last_sigs AS (
            SELECT wallet, MAX(ts_utc) AS last_ts, COUNT(*) AS sig_cnt
            FROM smart_signals
            GROUP BY wallet
        )
        SELECT
            ws.wallet,
            ws.tx_per_hour,
            ws.swap_pct,
            ws.runner_hits,
            ws.status,
            COALESCE(ls.sig_cnt, 0) AS sig_cnt,
            ls.last_ts,
            ws.tok_cnt,
            ws.prz_cnt,
            ws.green_cnt,
            ws.avg_pct,
            ws.best_pct,
            ws.worst_pct
        FROM wallet_stats ws
        LEFT JOIN last_sigs ls ON ls.wallet = ws.wallet
        ORDER BY (ws.avg_pct IS NULL), ws.avg_pct DESC, ws.prz_cnt DESC, sig_cnt DESC
        """

        w_rows = cur.execute(perf_sql).fetchall()
        active_cnt = sum(1 for r in w_rows if (r[4] or "").upper() == "ACTIVE")

        lines.append(
            f"• Wallet attivi: <b>{active_cnt}/{len(w_rows)}</b> | Segnali: <b>{tot_sig}</b> | Dev: <b>{tot_dev}</b>"
        )
        lines.append("<i>Stima indicativa su token osservati (no PnL realizzato $/€).</i>")

        if w_rows:
            with_green = []
            zero_green = []
            for r in w_rows:
                w, txh, sp, rh, _st, scnt, last_ts, tok_c, prz_c, grn_c, avg_p, best_p, worst_p = r
                prz = int(prz_c or 0)
                grn = int(grn_c or 0)
                wr = (100.0 * grn / prz) if prz > 0 else 0.0
                if grn > 0:
                    with_green.append((wr, prz, r))
                else:
                    zero_green.append((prz, int(tok_c or 0), w))

            with_green.sort(key=lambda x: (x[0], x[1]), reverse=True)
            zero_green.sort(key=lambda x: (x[0], x[1]), reverse=True)

            lines.append("")
            lines.append("🏆 <b>Wallet monitorati (ordinati per WR%):</b>")
            for wr, prz, r in with_green:
                w, txh, sp, rh, _st, scnt, last_ts, tok_c, prz_c, grn_c, avg_p, best_p, worst_p = r
                short_w = html.escape((w or "")[:8])
                grn = int(grn_c or 0)
                avg_s = f"{avg_p:+.0f}%" if avg_p is not None else "N/D"
                best_s = f"{best_p:+.0f}%" if best_p is not None else "N/D"
                lines.append(
                    f"• <code>{short_w}</code> · WR <b>{wr:.0f}%</b> ({grn}/{prz}) | Avg {html.escape(avg_s)} | Best {html.escape(best_s)}"
                )

            if zero_green:
                z_items = [
                    f"<code>{html.escape((w or '')[:8])}</code>({prz})"
                    for prz, _tok, w in zero_green
                ]
                lines.append("")
                lines.append(f"🗑️ <b>0 verdi ({len(zero_green)}):</b> " + ", ".join(z_items))

        if "dev_profiles" in tables:
            d_rows = cur.execute("""
                SELECT deployer_wallet, tokens_seen, rugs_seen, runners_seen
                FROM dev_profiles
                ORDER BY rugs_seen DESC, runners_seen DESC, tokens_seen DESC
                LIMIT 5
            """).fetchall()
            if d_rows:
                lines.append("")
                lines.append("<b>Dev più ricorrenti:</b>")
                for dw, t_seen, r_seen, run_seen in d_rows:
                    lines.append(
                        f"• <code>{html.escape((dw or '')[:8])}</code>: "
                        f"<b>{int(run_seen or 0)}</b> run / <b>{int(r_seen or 0)}</b> rug su {int(t_seen or 0)} tok"
                    )

        conn.close()
    except Exception as exc:
        lines.append(f"• Lettura in sola osservazione non disponibile al momento: {html.escape(str(exc)[:80])}")

    return "\n".join(lines)
