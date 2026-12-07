from __future__ import annotations

import html
import json
import os
import sqlite3
import time
import urllib.request
from datetime import datetime, timedelta, timezone

BASE_DIR = "/home/azureuser/memecoin_bot"
EUR_USD = float(os.environ.get("EUR_USD", "1.08"))
START_CAPITAL = 1000.0
ROME_TZ = timezone(timedelta(hours=1))
NL = chr(10)
SEP = "──────────"

from wallets_config import WALLETS


def _fmt_px(px: float) -> str:
    if px <= 0:
        return "$0"
    if px < 0.001:
        return f"${px:.3e}"
    if px < 1.0:
        return f"${px:.6f}"
    return f"${px:.4f}"


def _fmt_dur(sec: float) -> str:
    sec = max(0, int(sec))
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m, _ = divmod(rem, 60)
    if d > 0:
        return f"{d}g {h}h"
    if h > 0:
        return f"{h}h {m}m"
    return f"{m}m"


def _pf_str(pnls: list[float]) -> str:
    wins = sum(p for p in pnls if p > 0)
    losses = abs(sum(p for p in pnls if p < 0))
    if losses == 0:
        return "∞" if wins > 0 else "0.00"
    return f"{wins / losses:.2f}"


def _load_wallet_data(db_path: str) -> dict:
    out = {
        "exists": False, "cash": START_CAPITAL, "closed": [], "open": [],
        "first_ts": None,
    }
    if not os.path.exists(db_path):
        return out
    out["exists"] = True
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        r_cash = conn.execute("SELECT value FROM state WHERE key='cash_eur'").fetchone()
        if r_cash:
            out["cash"] = float(r_cash["value"])
        out["closed"] = [dict(r) for r in conn.execute(
            "SELECT * FROM positions WHERE status='CLOSED' AND pnl_eur IS NOT NULL ORDER BY id ASC"
        ).fetchall()]
        out["open"] = [dict(r) for r in conn.execute(
            "SELECT * FROM positions WHERE status='OPEN' ORDER BY id ASC"
        ).fetchall()]
        r_first = conn.execute("SELECT MIN(entry_ts) AS m FROM positions").fetchone()
        if r_first and r_first["m"]:
            out["first_ts"] = float(r_first["m"])
        else:
            out["first_ts"] = os.path.getctime(db_path)
    finally:
        conn.close()
    return out


def _fetch_dex_live(tokens: list[str]) -> dict[str, dict]:
    res: dict[str, dict] = {}
    if not tokens:
        return res
    for i in range(0, len(tokens), 25):
        batch = ",".join(tokens[i:i + 25])
        url = f"https://api.dexscreener.com/latest/dex/tokens/{batch}"
        req = urllib.request.Request(url, headers={"User-Agent": "wave2-ui/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            for p in data.get("pairs") or []:
                addr = (p.get("baseToken") or {}).get("address")
                px = float(p.get("priceUsd") or 0.0)
                liq = float((p.get("liquidity") or {}).get("usd") or 0.0)
                if addr and px > 0 and (addr not in res or liq > res[addr]["liq"]):
                    res[addr] = {"px": px, "liq": liq}
        except Exception:
            continue
    return res


def _today_bounds(now_ts: float) -> tuple[float, float, str]:
    dt = datetime.fromtimestamp(now_ts, tz=ROME_TZ)
    start = dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    return start, start + 86400.0, dt.strftime("%Y-%m-%d")


def _day_bounds(day_str: str) -> tuple[float, float]:
    dt = datetime.strptime(day_str, "%Y-%m-%d").replace(tzinfo=ROME_TZ)
    start = dt.timestamp()
    return start, start + 86400.0


def _wallet_footer_lines(wdata: dict, now_ts: float) -> list[str]:
    t_start, t_end, _ = _today_bounds(now_ts)
    all_pos = wdata["closed"] + wdata["open"]
    op_today = sum(1 for p in all_pos if t_start <= (p.get("entry_ts") or 0) < t_end)
    cl_today = [p for p in wdata["closed"] if t_start <= (p.get("exit_ts") or 0) < t_end]
    n_ct = len(cl_today)
    wr_ct = (100.0 * sum(1 for p in cl_today if p["pnl_eur"] > 0) / n_ct) if n_ct > 0 else 0.0
    pnl_ct = sum(p["pnl_eur"] for p in cl_today)

    open_cnt = len(wdata["open"])
    open_sz = sum(p["size_eur"] for p in wdata["open"])
    cash = wdata["cash"]
    tot_pnl = sum(p["pnl_eur"] for p in wdata["closed"])
    equity = cash + open_sz
    return [
        f"📈 Oggi: {op_today} aperti | {n_ct} chiusi ({wr_ct:.0f}% WR) | PnL: {pnl_ct:+.2f}€",
        f"💰 Liquidità: {cash:.2f}€ liberi | {open_cnt} open ({open_sz:.0f}€)",
        f"🏦 Equity: {equity:.2f}€ ({tot_pnl:+.2f}€ tot)",
    ]


def _short_label(label: str) -> str:
    if "[" in label and "]" in label:
        return label.split("[", 1)[1].split("]", 1)[0].split()[0]
    return label.split()[0]


def build_w2_wallet_message() -> str:
    now_ts = time.time()
    t_start, t_end, _ = _today_bounds(now_ts)
    rows = []
    tot_open = 0
    tot_today = 0.0
    today_parts = []

    for w in WALLETS:
        d = _load_wallet_data(w["db"])
        if not d["exists"]:
            rows.append((-1e9, f"{w['icon']} <b>{w['key']}</b> · DB non inizializzato"))
            continue
        cl = d["closed"]
        n = len(cl)
        pnls = [p["pnl_eur"] for p in cl]
        tot_pnl = sum(pnls)
        wr = (100.0 * sum(1 for x in pnls if x > 0) / n) if n > 0 else 0.0
        pf = _pf_str(pnls)
        op_cnt = len(d["open"])
        tot_open += op_cnt
        open_sz = sum(p["size_eur"] for p in d["open"])
        equity = d["cash"] + open_sz

        cl_today = [p for p in cl if t_start <= (p.get("exit_ts") or 0) < t_end]
        if cl_today:
            pnl_t = sum(p["pnl_eur"] for p in cl_today)
            tot_today += pnl_t
            today_parts.append(f"{w['key']} {pnl_t:+.2f}€")

        op_tag = f" | {op_cnt} open" if op_cnt > 0 else ""
        line = (
            f"{w['icon']} <b>{w['key']}</b> · {equity:.2f}€ (<b>{tot_pnl:+.2f}€</b>) | "
            f"{n}t · WR {wr:.0f}% · PF {pf}{op_tag}"
        )
        rows.append((tot_pnl, line))

    lines = ["💼 <b>PORTAFOGLI [🌊 2.3]</b>", ""]
    lines.extend(r[1] for r in rows)
    lines.append("")
    t_det = f" ({', '.join(today_parts)})" if today_parts else ""
    lines.append(f"📌 Open: {tot_open} | Oggi: <b>{tot_today:+.2f}€</b>{t_det}")
    return NL.join(lines)


def build_w2_open_message() -> tuple[str, dict]:
    now_ts = time.time()
    wdata_map = {w["key"]: _load_wallet_data(w["db"]) for w in WALLETS}

    by_tok: dict[str, list[tuple[dict, dict]]] = {}
    for w in WALLETS:
        for p in wdata_map[w["key"]]["open"]:
            by_tok.setdefault(p["token"], []).append((w, p))

    now_hms = datetime.fromtimestamp(now_ts, tz=ROME_TZ).strftime("%H:%M:%S")
    if not by_tok:
        lines = ["⏳ <b>Nessuna posizione aperta [🌊 2.3]</b>", f"🕒 <i>{now_hms}</i>"]
        kb = [[{"text": "🔄 Aggiorna", "callback_data": "refresh_open_all"}]]
        return NL.join(lines), {"inline_keyboard": kb}

    live_map = _fetch_dex_live(list(by_tok.keys()))
    tot_unr = 0.0
    tok_blocks = []

    for tok, items in by_tok.items():
        first_p = items[0][1]
        sym = html.escape(str(first_p.get("symbol") or tok[:8]))
        lv = live_map.get(tok)
        cur_px = lv["px"] if lv else 0.0
        cur_liq = lv["liq"] if lv else (first_p.get("liq_usd") or 0.0)

        pcts = []
        tok_pnl = 0.0
        w_lines = []
        ent_hm = datetime.fromtimestamp(first_p["entry_ts"], tz=ROME_TZ).strftime("%H:%M")
        rem_s = max(0, int(first_p["exit_due_ts"] - now_ts))
        rm, rs = divmod(rem_s, 60)

        for w, p in items:
            sz = float(p.get("size_eur") or 10.0)
            rem_raw = int(p.get("rem_token_raw") or 0)
            real_eur = float(p.get("realized_eur") or 0.0)
            rem_val_eur = ((rem_raw / 1e6) * cur_px) / EUR_USD if (cur_px > 0 and rem_raw > 0) else sz
            live_pnl = (real_eur + rem_val_eur) - sz
            live_pct = (live_pnl / sz * 100.0) if sz > 0 else 0.0
            tok_pnl += live_pnl
            tot_unr += live_pnl
            pcts.append(live_pct)

            extra = ""
            if w["key"] == "W2":
                tags = []
                if p.get("t1_done"):
                    tags.append("T1✓")
                if p.get("t2_done"):
                    tags.append("T2✓")
                if real_eur > 0:
                    tags.append(f"inc {real_eur:.2f}€")
                if tags:
                    extra = " [" + " ".join(tags) + "]"
            elif w["key"] == "W6":
                extra = " (SL -20%)"

            p_ent_hm = datetime.fromtimestamp(p["entry_ts"], tz=ROME_TZ).strftime("%H:%M")
            p_rem_s = max(0, int(p["exit_due_ts"] - now_ts))
            if abs(p["exit_due_ts"] - first_p["exit_due_ts"]) >= 30 or p_ent_hm != ent_hm:
                p_rm, p_rs = divmod(p_rem_s, 60)
                extra += f" | ⏱ {p_rm}m {p_rs:02d}s (In {p_ent_hm})"

            w_lines.append(
                f"{w['icon']} <b>{w['key']}</b> #{p['id']} ({sz:.0f}€): <b>{live_pnl:+.2f}€</b>{extra}"
            )

        avg_pct = sum(pcts) / len(pcts) if pcts else 0.0
        em_tok = "🟢" if avg_pct >= 0 else "🔴"
        blk = [
            "",
            f"{em_tok} <b>{sym}</b> · <b>{avg_pct:+.1f}%</b> (<b>{tok_pnl:+.2f}€</b>) | ⏱ <b>{rm}m {rs:02d}s</b>",
            f"Now: {_fmt_px(cur_px)} | Liq: ${cur_liq:,.0f} | In: {ent_hm}",
            *w_lines,
            f'🔗 <a href="https://dexscreener.com/solana/{tok}">DexScreener</a> | <code>{tok}</code>',
        ]
        tok_blocks.append(blk)

    lines = [f"⏳ <b>APERTE [🌊 2.3]</b> · {len(by_tok)} coin · <b>{tot_unr:+.2f}€</b>"]
    for blk in tok_blocks:
        lines.extend(blk)
    lines.append("")
    lines.append(f"🕒 <i>{now_hms}</i>")

    kb = []
    coin_btns = [
        {"text": f"🔍 {str(items[0][1].get('symbol') or tok[:8])}", "callback_data": f"coin:{tok}"}
        for tok, items in by_tok.items()
    ]
    for i in range(0, len(coin_btns), 2):
        kb.append(coin_btns[i:i + 2])
    kb.append([{"text": "🔄 Aggiorna", "callback_data": "refresh_open_all"}])
    return NL.join(lines), {"inline_keyboard": kb}


def build_w2_stats_message(day_filter: str | None = None) -> tuple[str, dict]:
    now_ts = time.time()
    wdata_map = {w["key"]: _load_wallet_data(w["db"]) for w in WALLETS}
    _, _, today_str = _today_bounds(now_ts)

    if day_filter == "today":
        day_filter = today_str

    now_str = datetime.fromtimestamp(now_ts, tz=ROME_TZ).strftime("%d/%m %H:%M")
    if day_filter:
        d_start, d_end = _day_bounds(day_filter)
        d_lbl = datetime.strptime(day_filter, "%Y-%m-%d").strftime("%d/%m")
        now_hm = datetime.fromtimestamp(now_ts, tz=ROME_TZ).strftime("%H:%M")
        title = f"📊 <b>OGGI {d_lbl} [🌊 2.3]</b> · {now_hm}"
    else:
        d_start = d_end = None
        title = f"📊 <b>STATISTICHE [🌊 2.3]</b> · {now_str}"

    blocks = []
    inactive = []

    for w in WALLETS:
        d = wdata_map[w["key"]]
        if not d["exists"]:
            continue
        cl = d["closed"]
        if d_start is not None:
            cl = [p for p in cl if d_start <= (p.get("exit_ts") or 0) < d_end]
        op_cnt = len(d["open"])
        n = len(cl)

        if d_start is not None and n == 0 and op_cnt == 0:
            inactive.append(w["key"])
            continue

        wins = [p for p in cl if p["pnl_eur"] > 0]
        losses = [p for p in cl if p["pnl_eur"] <= 0]
        pnls = [p["pnl_eur"] for p in cl]
        tot_pnl = sum(pnls)
        wr = (100.0 * len(wins) / n) if n > 0 else 0.0
        pf = _pf_str(pnls)
        avg_t = (tot_pnl / n) if n > 0 else 0.0
        avg_w = (sum(p["pnl_eur"] for p in wins) / len(wins)) if wins else 0.0
        avg_l = (sum(p["pnl_eur"] for p in losses) / len(losses)) if losses else 0.0

        runners = [p for p in cl if (p.get("pnl_pct") or 0.0) >= 50.0]
        rugs = [p for p in cl if (p.get("pnl_pct") or 0.0) <= -95.0]
        run_pnl = sum(p["pnl_eur"] for p in runners)
        rug_pnl = sum(p["pnl_eur"] for p in rugs)

        s_lbl = html.escape(_short_label(w["label"]))
        l1 = f"{w['icon']} <b>{w['key']}</b> [{s_lbl}] · <b>{tot_pnl:+.2f}€</b> (PF {pf} | WR {wr:.0f}%)"
        extra = ""
        if w["key"] == "W2" and cl:
            t1_n = sum(1 for p in cl if p.get("t1_done"))
            t2_n = sum(1 for p in cl if p.get("t2_done"))
            extra += f" · T1:{t1_n} T2:{t2_n}"
        elif w["key"] == "W3" and cl:
            s5 = sum(1 for p in cl if abs(p["size_eur"] - 5.0) < 0.5)
            s10 = sum(1 for p in cl if abs(p["size_eur"] - 10.0) < 0.5)
            s15 = sum(1 for p in cl if abs(p["size_eur"] - 15.0) < 0.5)
            extra += f" · {s5}/{s10}/{s15}"
        if op_cnt > 0:
            extra += f" · Open {op_cnt}"

        l2 = (
            f"{n}t ({len(wins)}🟢/{len(losses)}🔴) · Avg {avg_t:+.2f}€ · "
            f"W/L {avg_w:+.2f}/{avg_l:+.2f}€ · "
            f"Run {len(runners)} ({run_pnl:+.2f}€) / Rug {len(rugs)} ({rug_pnl:+.2f}€){extra}"
        )
        blocks.append((tot_pnl, [l1, l2]))

    lines = [title]
    for _, b in blocks:
        lines.append("")
        lines.extend(b)
    if inactive:
        lines.append("")
        lines.append("💤 Inattivi: " + ", ".join(inactive))

    cur_cb = f"w2_stats_day:{day_filter}" if day_filter else "refresh_stats"
    kb = [[
        {"text": "🔄 Aggiorna", "callback_data": cur_cb},
        {"text": "📊 Tutte" if day_filter else "✅ Tutte", "callback_data": "refresh_stats"},
        {"text": "✅ Oggi" if day_filter == today_str else "📅 Oggi", "callback_data": "refresh_stats_today"},
    ]]
    return NL.join(lines), {"inline_keyboard": kb}


def build_w2_history_page(wallet_key: str = "W1", page: int = 0, per_page: int = 10) -> tuple[str, dict]:
    wmap = {w["key"]: w for w in WALLETS}
    wk = wallet_key.upper() if wallet_key and wallet_key.upper() in wmap else "W1"
    w = wmap[wk]
    d = _load_wallet_data(w["db"])
    cl = list(reversed(d["closed"]))  # piu recenti prima
    total = len(cl)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    chunk = cl[page * per_page : (page + 1) * per_page]

    tot_pnl = sum(p["pnl_eur"] for p in cl)
    wr = (100.0 * sum(1 for p in cl if p["pnl_eur"] > 0) / total) if total > 0 else 0.0
    now_str = datetime.fromtimestamp(time.time(), tz=ROME_TZ).strftime("%d/%m %H:%M")

    lines = [
        f"📜 <b>STORICO {w['icon']} {html.escape(w['label'])}</b>",
        f"📊 Totale: {total} chiusi | WR {wr:.1f}% | PnL {tot_pnl:+.2f}€ | Pag. {page + 1}/{total_pages}",
        f"🕒 Aggiornato: {now_str}",
        SEP,
    ]

    if not chunk:
        lines.append("Nessun trade chiuso finora su questo wallet.")
    else:
        for p in chunk:
            pnl = float(p.get("pnl_eur") or 0.0)
            pct = float(p.get("pnl_pct") or 0.0)
            sz = float(p.get("size_eur") or 10.0)
            sym = html.escape(str(p.get("symbol") or p["token"][:6]))
            ts_exit = p.get("exit_ts") or p.get("entry_ts") or 0.0
            dt_s = datetime.fromtimestamp(ts_exit, tz=ROME_TZ).strftime("%d/%m %H:%M")
            em = "🟢" if pnl > 0 else "🔴"
            reason = str(p.get("exit_reason") or "25m")
            extra = ""
            if wk == "W2":
                tags = []
                if p.get("t1_done"):
                    tags.append("T1")
                if p.get("t2_done"):
                    tags.append("T2")
                if tags:
                    extra = f" [{'+'.join(tags)}]"
            lines.append(
                f"{em} #{p['id']} <b>{sym}</b> ({sz:.0f}€) | {pnl:+.2f}€ ({pct:+.1f}%) | {dt_s} | {html.escape(reason)}{extra}"
            )

    # Switch wallet in alto
    row_w = []
    for item in WALLETS:
        k = item["key"]
        lbl = f"✅ {k}" if k == wk else f"{item['icon']} {k}"
        row_w.append({"text": lbl, "callback_data": f"w2_hist:{k}:0"})

    # Navigazione + aggiorna
    row_nav = []
    if page > 0:
        row_nav.append({"text": "◀️ Prec", "callback_data": f"w2_hist:{wk}:{page - 1}"})
    row_nav.append({"text": "🔄 Aggiorna", "callback_data": f"w2_hist:{wk}:{page}"})
    if page + 1 < total_pages:
        row_nav.append({"text": "Succ ▶️", "callback_data": f"w2_hist:{wk}:{page + 1}"})

    return NL.join(lines), {"inline_keyboard": [row_w, row_nav]}


def build_w2_compare_message(last_n: int = 10) -> tuple[str, dict]:
    wdata = {w["key"]: _load_wallet_data(w["db"]) for w in WALLETS}

    used_w2: set[int] = set()
    used_w3: set[int] = set()
    common: list[tuple[dict, dict, dict]] = []

    for p1 in wdata["W1"]["closed"]:
        tok = p1["token"]
        t1 = float(p1.get("entry_ts") or 0.0)
        m2 = next(
            (p for p in wdata["W2"]["closed"]
             if p["id"] not in used_w2 and p["token"] == tok and abs(float(p.get("entry_ts") or 0.0) - t1) <= 120.0),
            None,
        )
        m3 = next(
            (p for p in wdata["W3"]["closed"]
             if p["id"] not in used_w3 and p["token"] == tok and abs(float(p.get("entry_ts") or 0.0) - t1) <= 120.0),
            None,
        )
        if m2 and m3:
            used_w2.add(m2["id"])
            used_w3.add(m3["id"])
            common.append((p1, m2, m3))

    n = len(common)
    open_tokens = set()
    for wk in ("W1", "W2", "W3", "W4", "W5", "W6"):
        for p in wdata[wk]["open"]:
            open_tokens.add(p["token"])

    lines = [f"⚖️ <b>CONFRONTO A/B/C [W1 vs W2 vs W3] ({n} trade in comune)</b>"]

    if n == 0:
        lines.append("Nessun trade chiuso in comune tra W1, W2 e W3 finora.")
        lines.append(f"• ⏳ Ancora aperti (almeno 1 lato): {len(open_tokens)}")
    else:
        p1_list = [x[0]["pnl_eur"] for x in common]
        p2_list = [x[1]["pnl_eur"] for x in common]
        p3_list = [x[2]["pnl_eur"] for x in common]

        def _row_stat(icon: str, label: str, pnls: list[float]) -> str:
            tot = sum(pnls)
            wr = 100.0 * sum(1 for x in pnls if x > 0) / len(pnls)
            return f"• {icon} {label}: {tot:+.2f}€ | WR {wr:.1f}% | PF {_pf_str(pnls)}"

        lines.append(_row_stat("🤖", "W1 [Base 25m 10€]", p1_list))
        lines.append(_row_stat("🧪", "W2 [Scale3T 25m 10€]", p2_list))
        lines.append(_row_stat("⚖️", "W3 [Tier 5/10/15€]", p3_list))
        lines.append(f"• Delta (W2 - W1): {sum(p2_list) - sum(p1_list):+.2f}€")
        lines.append(f"• Delta (W3 - W1): {sum(p3_list) - sum(p1_list):+.2f}€")

        t1_n = sum(1 for _, m2, _ in common if m2.get("t1_done"))
        t2_n = sum(1 for _, m2, _ in common if m2.get("t2_done"))
        lines.append(f"• Uscite W2: T1 (+80%) {t1_n} | T2 (+150%) {t2_n} | Time25m {n}")

        s5 = sum(1 for _, _, m3 in common if abs(float(m3.get("size_eur") or 10.0) - 5.0) < 0.5)
        s10 = sum(1 for _, _, m3 in common if abs(float(m3.get("size_eur") or 10.0) - 10.0) < 0.5)
        s15 = sum(1 for _, _, m3 in common if abs(float(m3.get("size_eur") or 10.0) - 15.0) < 0.5)
        lines.append(f"• Tier W3: 5€ ({s5}) | 10€ ({s10}) | 15€ ({s15})")
        lines.append(f"• ⏳ Ancora aperti (almeno 1 lato): {len(open_tokens)}")
        lines.append(SEP)
        lines.append("Ultimi trade in comune:")

        for m1, m2, m3 in reversed(common[-last_n:]):
            sym = html.escape(str(m1.get("symbol") or m1["token"][:6]))
            t_tags = []
            if m2.get("t1_done"):
                t_tags.append("T1")
            if m2.get("t2_done"):
                t_tags.append("T2")
            w2_tag = f" [{'+'.join(t_tags)}]" if t_tags else ""
            w3_sz = int(round(float(m3.get("size_eur") or 10.0)))
            lines.append(
                f"• <b>{sym}</b> | W1 {m1['pnl_eur']:+.2f}€ | W2 {m2['pnl_eur']:+.2f}€{w2_tag} | W3 {m3['pnl_eur']:+.2f}€ ({w3_sz}€)"
            )

    w4_cl = wdata["W4"]["closed"]
    w4_op = wdata["W4"]["open"]
    lines.append(SEP)
    lines.append(f"🎯 <b>W4 [Preset B: Liq ≥ $25k, AvgTx ≥ $100]</b> ({len(w4_cl)} chiusi, {len(w4_op)} open)")
    if w4_cl:
        p4_list = [p["pnl_eur"] for p in w4_cl]
        tot4 = sum(p4_list)
        wr4 = 100.0 * sum(1 for x in p4_list if x > 0) / len(p4_list)
        lines.append(f"• 🎯 W4 [Preset B 10€]: {tot4:+.2f}€ | WR {wr4:.1f}% | PF {_pf_str(p4_list)}")
    else:
        lines.append("• Nessun trade chiuso su W4 finora.")
    w5_cl = wdata["W5"]["closed"]
    w5_op = wdata["W5"]["open"]
    lines.append("")
    lines.append(f"⚡ <b>W5 [Retail+DexPaid: Liq ≥ $12k, AvgTx $35–$80, 15m]</b> ({len(w5_cl)} chiusi, {len(w5_op)} open)")
    if w5_cl:
        p5_list = [float(p.get("pnl_eur") or 0.0) for p in w5_cl]
        tot5 = sum(p5_list)
        wr5 = 100.0 * sum(1 for x in p5_list if x > 0) / len(p5_list)
        lines.append(f"• ⚡ W5 [Retail+DP 10€]: {tot5:+.2f}€ | WR {wr5:.1f}% | PF {_pf_str(p5_list)}")
    else:
        lines.append("• Nessun trade chiuso su W5 finora.")
    if "W6" in wdata:
        w6_cl = wdata["W6"]["closed"]
        w6_op = wdata["W6"]["open"]
        lines.append("")
        lines.append(f"🔥 <b>W6 [RetailFrenzy+N1: Liq ≥ $15k, Vol5 ≥ $40k, TX ≥ 250, 15m SL-20%]</b> ({len(w6_cl)} chiusi, {len(w6_op)} open)")
        if w6_cl:
            p6_list = [float(p.get("pnl_eur") or 0.0) for p in w6_cl]
            tot6 = sum(p6_list)
            wr6 = 100.0 * sum(1 for x in p6_list if x > 0) / len(p6_list)
            lines.append(f"• 🔥 W6 [RetailFrenzy 10€]: {tot6:+.2f}€ | WR {wr6:.1f}% | PF {_pf_str(p6_list)}")
        else:
            lines.append("• Nessun trade chiuso su W6 finora.")


    now_hms = datetime.fromtimestamp(time.time(), tz=ROME_TZ).strftime("%H:%M:%S")
    lines.append(f"🕒 Aggiornato: {now_hms}")
    markup = {"inline_keyboard": [[{"text": "🔄 Aggiorna", "callback_data": "refresh_compare"}]]}
    return NL.join(lines), markup
