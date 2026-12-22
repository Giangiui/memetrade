import html
import os
import sqlite3
import statistics
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    TZ_IT = ZoneInfo("Europe/Rome")
except Exception:
    TZ_IT = timezone(timedelta(hours=1))

MEME_DB = "/home/azureuser/memecoin_bot/memecoins.db"
from wallets_config import WALLETS
GRAD_SOURCES = ("pumpfun_grad", "pumpswap")
NL = chr(10)


def _fmt_k(val) -> str:
    if val is None:
        return "N/D"
    try:
        v = float(val)
    except Exception:
        return "N/D"
    if v >= 1_000_000:
        return f"${v / 1_000_000:.1f}M"
    if v >= 1_000:
        return f"${v / 1_000:.0f}k"
    return f"${v:.0f}"


def _parse_arg(arg: str):
    raw = (arg or "").strip().lower().replace(":", " ")
    tokens = [t for t in raw.split() if t]
    mode = "all"
    date_tokens = []
    for t in tokens:
        if t in ("grad", "pump", "pumpfun", "pumpfun_grad"):
            mode = "grad"
        elif t in ("all", "tutte", "tutti"):
            mode = "all"
        else:
            date_tokens.append(t)
    date_arg = " ".join(date_tokens)
    target_date, label = _parse_target_date(date_arg)
    return target_date, label, mode


def _parse_target_date(arg: str):
    now_it = datetime.now(TZ_IT)
    today = now_it.date()
    a = (arg or "").strip().lower()
    if not a or a in ("oggi", "today"):
        return today, "oggi"
    if a in ("ieri", "yesterday"):
        return today - timedelta(days=1), "ieri"
    if a.startswith("-") and a[1:].isdigit():
        d = int(a[1:])
        return today - timedelta(days=d), f"-{d}g"
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            dt = datetime.strptime(a, fmt).date()
            if dt == today:
                return dt, "oggi"
            if dt == today - timedelta(days=1):
                return dt, "ieri"
            return dt, ""
        except Exception:
            pass
    for fmt in ("%d/%m", "%d-%m"):
        try:
            dt = datetime.strptime(a, fmt).date().replace(year=today.year)
            return dt, ""
        except Exception:
            pass
    return None, ""


def _load_traded_mints() -> set:
    traded = set()
    for w in WALLETS:
        db_path = w["db"]
        if not os.path.exists(db_path):
            continue
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3)
            try:
                rows = con.execute("SELECT DISTINCT token FROM positions").fetchall()
            finally:
                con.close()
            for (tok,) in rows:
                if tok:
                    traded.add(tok)
        except Exception as exc:
            print(f"[DAILY] {w['key']} non letto ({db_path}): {exc}", flush=True)
    return traded


def _nav_markup(target_date, mode: str, top5, flop5) -> dict:
    today = datetime.now(TZ_IT).date()
    prev_d = target_date - timedelta(days=1)
    next_d = target_date + timedelta(days=1)
    d_str = target_date.strftime("%Y-%m-%d")

    nav_row = [
        {"text": f"⬅️ {prev_d.strftime('%d/%m')}", "callback_data": f"daily:{prev_d.strftime('%Y-%m-%d')}:{mode}"},
        {"text": "🔄 Aggiorna", "callback_data": f"daily:{d_str}:{mode}"},
    ]
    if next_d <= today:
        nav_row.append(
            {"text": f"{next_d.strftime('%d/%m')} ➡️", "callback_data": f"daily:{next_d.strftime('%Y-%m-%d')}:{mode}"}
        )

    if mode == "grad":
        filter_row = [{"text": "🌐 Mostra tutte le source", "callback_data": f"daily:{d_str}:all"}]
    else:
        filter_row = [{"text": "🎯 Solo pumpfun_grad", "callback_data": f"daily:{d_str}:grad"}]

    rows = [nav_row, filter_row]

    if top5:
        rows.append([
            {"text": f"🚀 {m['sym'][:7]}", "callback_data": f"daily_coin:{m['addr'][:12]}"}
            for m in top5
        ])
    if flop5:
        rows.append([
            {"text": f"💀 {m['sym'][:7]}", "callback_data": f"daily_coin:{m['addr'][:12]}"}
            for m in flop5
        ])

    return {"inline_keyboard": rows}


def build_daily_view(arg: str = ""):
    target_date, label, mode = _parse_arg(arg)
    if target_date is None:
        msg = (
            "Formato data non valido. Usa:" + NL
            + "• <code>/daily</code> (oggi)" + NL
            + "• <code>/daily ieri</code> oppure <code>/daily grad</code>" + NL
            + "• <code>/daily YYYY-MM-DD</code> oppure <code>/daily DD/MM</code>"
        )
        return msg, None

    now_it = datetime.now(TZ_IT)
    start_it = datetime(target_date.year, target_date.month, target_date.day, 0, 0, 0, tzinfo=TZ_IT)
    end_it = start_it + timedelta(days=1)
    # first_seen_utc is ISO-8601 UTC (isoformat(): "YYYY-MM-DDTHH:MM:SS[.ffffff]+00:00"):
    # a plain range on the column compares correctly and uses idx_tokens_first_seen.
    start_utc = start_it.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    end_utc = end_it.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")

    if not os.path.exists(MEME_DB):
        return "Database <code>memecoins.db</code> non trovato.", None

    con = sqlite3.connect(f"file:{MEME_DB}?mode=ro", uri=True, timeout=5)
    cur = con.cursor()

    tok_rows = cur.execute(
        "SELECT token_address, symbol, source "
        "FROM tokens "
        "WHERE first_seen_utc >= ? AND first_seen_utc < ?",
        (start_utc, end_utc),
    ).fetchall()

    if mode == "grad":
        tok_rows = [r for r in tok_rows if (r[2] or "").lower() in GRAD_SOURCES]

    date_str = target_date.strftime("%d/%m/%Y")
    tag = f" ({label})" if label else ""
    mode_tag = " · 🎯 pumpfun_grad" if mode == "grad" else ""

    if not tok_rows:
        con.close()
        msg = (
            f"📅 <b>DAILY DB — {date_str}{tag}{mode_tag}</b>" + NL
            + "Nessuna coin registrata per questo filtro." + NL
            + f"🕒 {now_it.strftime('%H:%M:%S')}"
        )
        return msg, _nav_markup(target_date, mode, [], [])

    tok_info = {}
    src_counts = {}
    for addr, sym, src in tok_rows:
        tok_info[addr] = (sym or "", src or "N/D")
        src_key = src or "N/D"
        src_counts[src_key] = src_counts.get(src_key, 0) + 1

    addrs = list(tok_info.keys())
    snaps_by_tok = {}
    CHUNK = 400
    for i in range(0, len(addrs), CHUNK):
        batch = addrs[i:i + CHUNK]
        ph = ",".join("?" for _ in batch)
        q = (
            "SELECT token_address, collected_at_utc, price_usd, liquidity_usd "
            f"FROM snapshots WHERE token_address IN ({ph}) AND price_usd > 0 "
            "ORDER BY token_address, collected_at_utc"
        )
        for addr, ts_s, px, liq in cur.execute(q, batch).fetchall():
            snaps_by_tok.setdefault(addr, []).append((px, liq))
    con.close()

    traded_mints = _load_traded_mints()

    metrics = []
    for addr, (sym, src) in tok_info.items():
        sn = snaps_by_tok.get(addr)
        if not sn:
            continue
        # Usa come base il primo snapshot con liquidita reale (>= $3k) per evitare falsi spike da bonding curve (Liq=0)
        start_idx = next((i for i, x in enumerate(sn) if x[1] is not None and float(x[1]) >= 3000.0), None)
        if start_idx is not None:
            sn_eval = sn[start_idx:]
            has_real_liq = True
        else:
            sn_eval = sn
            has_real_liq = False

        p0 = float(sn_eval[0][0])
        if p0 <= 0:
            continue
        peak_row = max(sn_eval, key=lambda x: float(x[0]))
        p_max = float(peak_row[0])
        liq_peak_px = float(peak_row[1]) if peak_row[1] is not None else 0.0
        p_last = float(sn_eval[-1][0])
        liq_last = float(sn_eval[-1][1]) if sn_eval[-1][1] is not None else 0.0
        liqs = [float(x[1]) for x in sn_eval if x[1] is not None]
        liq_max = max(liqs) if liqs else 0.0

        peak_pct = (p_max / p0 - 1.0) * 100.0
        last_pct = (p_last / p0 - 1.0) * 100.0
        is_rug = (last_pct <= -85.0) or (liq_last < 3000.0)
        metrics.append({
            "addr": addr,
            "sym": sym or addr[:6],
            "src": src,
            "n_snaps": len(sn_eval),
            "has_real_liq": has_real_liq,
            "peak_pct": peak_pct,
            "last_pct": last_pct,
            "liq_last": liq_last,
            "liq_max": liq_max,
            "liq_peak_px": liq_peak_px,
            "is_rug": is_rug,
            "traded": addr in traded_mints,
        })

    tot_in = len(tok_rows)
    multi = [m for m in metrics if m["has_real_liq"] and m["n_snaps"] >= 2]
    pool = multi if len(multi) >= 5 else metrics
    n_eval = len(pool)

    ge50 = sum(1 for m in pool if m["peak_pct"] >= 50.0)
    ge100 = sum(1 for m in pool if m["peak_pct"] >= 100.0)
    rugs = sum(1 for m in pool if m["is_rug"])
    traded_n = sum(1 for m in metrics if m["traded"])

    med_peak = statistics.median([m["peak_pct"] for m in pool]) if pool else 0.0
    med_last = statistics.median([m["last_pct"] for m in pool]) if pool else 0.0

    src_top = sorted(src_counts.items(), key=lambda x: x[1], reverse=True)[:4]
    src_line = " · ".join(f"{html.escape(k)}: <b>{v}</b>" for k, v in src_top)

    def _pct(c: int) -> str:
        return f"{(100.0 * c / n_eval):.0f}%" if n_eval > 0 else "0%"

    lines = [
        f"📅 <b>DAILY DB — {date_str}{tag}{mode_tag}</b>",
        f"🆕 Entrate: <b>{tot_in}</b> (≥2 snap: <b>{len(multi)}</b>) | 🌊 Tradate: <b>{traded_n}</b>",
        f"🏷️ {src_line}",
        f"📊 Picco ≥+50%: <b>{ge50}</b> ({_pct(ge50)}) | ≥+100%: <b>{ge100}</b> ({_pct(ge100)}) | 💀 Rug: <b>{rugs}</b> ({_pct(rugs)})",
        f"📉 Mediana picco: <b>{med_peak:+.1f}%</b> | Mediana ora: <b>{med_last:+.1f}%</b>",
    ]

    # Top 5 anti-glitch: Liq al picco >= $5k
    top_clean = [m for m in pool if m["liq_peak_px"] >= 5000.0]
    top_pool = top_clean if len(top_clean) >= 5 else pool
    top5 = sorted(top_pool, key=lambda m: m["peak_pct"], reverse=True)[:5]

    lines.append("")
    lines.append("🚀 <b>TOP 5 (picco post-Liq ≥$3k · Liq ≥$5k)</b>")
    for idx, m in enumerate(top5, 1):
        sym_h = html.escape(m["sym"][:12])
        w_tag = " 🌊" if m["traded"] else ""
        lines.append(
            f"{idx}. <b>{sym_h}</b> <b>{m['peak_pct']:+.0f}%</b> "
            f"(ora {m['last_pct']:+.0f}%) · {_fmt_k(m['liq_last'])}{w_tag} · <code>{m['addr'][:6]}</code>"
        )

    # Flop 5 Big Rug: coin con Liq max >= $15k (fallback >= $5k) in calo, ordinate per fascia calo + Liq bruciata
    flop_big = [m for m in pool if m["last_pct"] <= -50.0 and m["liq_max"] >= 15000.0]
    if len(flop_big) < 5:
        flop_big = [m for m in pool if m["last_pct"] < 0 and m["liq_max"] >= 5000.0]
    if len(flop_big) < 5:
        flop_big = [m for m in pool if m["last_pct"] < 0] or pool

    flop5 = sorted(
        flop_big,
        key=lambda m: (int(m["last_pct"] // 5), -(m["liq_max"] - m["liq_last"])),
    )[:5]

    lines.append("")
    lines.append("💀 <b>FLOP 5 (Big Rug · Liq max→ora)</b>")
    for idx, m in enumerate(flop5, 1):
        sym_h = html.escape(m["sym"][:12])
        w_tag = " 🌊" if m["traded"] else ""
        lines.append(
            f"{idx}. <b>{sym_h}</b> <b>{m['last_pct']:+.0f}%</b> "
            f"({_fmt_k(m['liq_max'])}→{_fmt_k(m['liq_last'])} · picco {m['peak_pct']:+.0f}%){w_tag} · <code>{m['addr'][:6]}</code>"
        )

    lines.append("")
    lines.append(f"🕒 {now_it.strftime('%H:%M:%S')} · Tocca un ticker per aprire TRACK COIN")
    return NL.join(lines), _nav_markup(target_date, mode, top5, flop5)


