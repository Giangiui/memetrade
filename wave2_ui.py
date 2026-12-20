from __future__ import annotations

import html
import json
import os
import sqlite3
import time
import urllib.request
from datetime import datetime, timedelta, timezone

from wallets_config import WALLETS

BASE_DIR = "/home/azureuser/memecoin_bot"
EUR_USD = float(os.environ.get("EUR_USD", "1.08"))
START_CAPITAL = 1000.0
ROME_TZ = timezone(timedelta(hours=1))
NL = chr(10)
SEP = "──────────"


def _fmt_px(px: float) -> str:
    if px <= 0:
        return "$0"
    if px < 0.001:
        return f"${px:.3e}"
    if px < 1.0:
        return f"${px:.6f}"
    return f"${px:.4f}"


def _fmt_rem(sec: float) -> str:
    sec = max(0, int(sec))
    if sec >= 3600:
        h, rem = divmod(sec, 3600)
        m, _ = divmod(rem, 60)
        return f"{h}h {m:02d}m"
    m, s = divmod(sec, 60)
    return f"{m}m {s:02d}s"


def _pf_str(pnls: list[float]) -> str:
    wins = sum(p for p in pnls if p > 0)
    losses = abs(sum(p for p in pnls if p < 0))
    if losses == 0:
        return "∞" if wins > 0 else "0.00"
    return f"{wins / losses:.2f}"


def _load_wallet_data(db_path: str) -> dict:
    out = {"exists": False, "cash": START_CAPITAL, "closed": [], "open": [], "first_ts": None}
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
        out["first_ts"] = float(r_first["m"]) if (r_first and r_first["m"]) else os.path.getctime(db_path)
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
        req = urllib.request.Request(url, headers={"User-Agent": "wave3-ui/1.0"})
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


def _short_label(label: str) -> str:
    if "[" in label and "]" in label:
        parts = label.split("[", 1)[1].split("]", 1)[0].split()
        return " ".join(parts[:2]) if len(parts) >= 2 else (parts[0] if parts else label)
    return label.split()[0]


def build_w2_wallet_message() -> str:
    now_ts = time.time()
    t_start, t_end, _ = _today_bounds(now_ts)
    tot_open = 0
    tot_today = 0.0
    tot_active = 0.0

    def _fmt_group(grp):
        nonlocal tot_open, tot_today, tot_active
        out = []
        g_pnl = 0.0
        for w in grp:
            d = _load_wallet_data(w["db"])
            if not d["exists"]:
                out.append(f"{w['icon']} <b>{w['key']}</b> · 0t · 0.00€")
                continue
            cl = d["closed"]
            n = len(cl)
            pnls = [p["pnl_eur"] for p in cl]
            tp = sum(pnls)
            g_pnl += tp
            if w.get("active", True):
                tot_active += tp
            wr = (100.0 * sum(1 for x in pnls if x > 0) / n) if n > 0 else 0.0
            pf = _pf_str(pnls)
            op_cnt = len(d["open"])
            tot_open += op_cnt
            cl_today = [p for p in cl if t_start <= (p.get("exit_ts") or 0) < t_end]
            if cl_today:
                tot_today += sum(p["pnl_eur"] for p in cl_today)
            op_tag = f" · {op_cnt}⏳" if op_cnt > 0 else ""
            out.append(f"{w['icon']} <b>{w['key']}</b> · <b>{tp:+.2f}€</b> | {n}t · WR {wr:.0f}% · PF {pf}{op_tag}")
        return out, g_pnl

    brk_w = [w for w in WALLETS if w.get("category") == "BREAKOUT" and w.get("active", True)]
    frz_w = [w for w in WALLETS if w.get("category") == "FRENZY" and w.get("active", True)]
    arc_w = [w for w in WALLETS if not w.get("active", True)]
    r_brk, p_brk = _fmt_group(brk_w)
    r_frz, p_frz = _fmt_group(frz_w)
    r_arc, p_arc = _fmt_group(arc_w)

    lines = [
        "💼 <b>PORTAFOGLI [🌊 3.2]</b>",
        "",
        f"💎 <b>BREAKOUT (30m · age≤8.5m)</b> · <b>{p_brk:+.2f}€</b>",
        *r_brk,
        "",
        f"🔥 <b>FRENZY (15m / 6h)</b> · <b>{p_frz:+.2f}€</b>",
        *r_frz,
    ]
    if r_arc:
        lines.extend(["", f"📦 <b>ARCHIVIO (in pausa)</b> · <i>{p_arc:+.2f}€</i>", *r_arc])
    lines.extend(["", f"📌 Open: {tot_open} | Oggi: <b>{tot_today:+.2f}€</b> | Attivi: <b>{tot_active:+.2f}€</b>"])
    return NL.join(lines)


def build_w2_open_message(only_moonbag: bool = False) -> tuple[str, dict]:
    now_ts = time.time()
    wdata_map = {w["key"]: _load_wallet_data(w["db"]) for w in WALLETS}

    mb_keys = {w["key"] for w in WALLETS if w.get("moonbag")}
    mb_count = sum(1 for wk in mb_keys for p in wdata_map.get(wk, {}).get("open", []) if p.get("t1_done"))
    by_tok: dict[str, list[tuple[dict, dict]]] = {}
    for w in WALLETS:
        for p in wdata_map[w["key"]]["open"]:
            is_mb = (w["key"] in mb_keys and bool(p.get("t1_done")))
            if only_moonbag and not is_mb:
                continue
            if not only_moonbag and is_mb:
                continue
            by_tok.setdefault(p["token"], []).append((w, p))

    now_hms = datetime.fromtimestamp(now_ts, tz=ROME_TZ).strftime("%H:%M:%S")
    if not by_tok:
        if only_moonbag:
            lines = ["🌙 <b>Nessuna Moonbag aperta [🌊 3.2]</b>", f"🕒 <i>{now_hms}</i>"]
            kb = [[{"text": "⏳ Tutte", "callback_data": "refresh_open"}, {"text": "🔄 Aggiorna", "callback_data": "open_moonbag"}]]
        else:
            lines = ["⏳ <b>Nessuna posizione aperta [🌊 3.2]</b>", f"🕒 <i>{now_hms}</i>"]
            mb_lbl = f"🌙 Moonbag ({mb_count})" if mb_count > 0 else "🌙 Moonbag"
            kb = [[{"text": mb_lbl, "callback_data": "open_moonbag"}, {"text": "🔄 Aggiorna", "callback_data": "refresh_open_all"}]]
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
        rem_str = _fmt_rem(first_p["exit_due_ts"] - now_ts)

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

            wk = w["key"]
            if w.get("category") == "BREAKOUT":
                extra = f" (SL-25% {w.get('be_tag', 'BE_50')})"
            elif w.get("moonbag"):
                mb_s = "TR35@200% 6h" if w.get("mb_trail") else "6h"
                extra = f" [MB75✓ inc {real_eur:.2f}€] ({mb_s})" if p.get("t1_done") else " (SL-20% TR25 MB+)"
            elif w.get("use_trail"):
                extra = " (SL-20% TR25)"
            else:
                extra = " (SL-20% H15)"

            p_ent_hm = datetime.fromtimestamp(p["entry_ts"], tz=ROME_TZ).strftime("%H:%M")
            if abs(p["exit_due_ts"] - first_p["exit_due_ts"]) >= 30 or p_ent_hm != ent_hm:
                extra += f" | ⏱ {_fmt_rem(p['exit_due_ts'] - now_ts)} (In {p_ent_hm})"

            w_lines.append(
                f"{w['icon']} <b>{wk}</b> #{p['id']} ({sz:.0f}€): <b>{live_pnl:+.2f}€</b>{extra}"
            )

        avg_pct = sum(pcts) / len(pcts) if pcts else 0.0
        em_tok = "🟢" if avg_pct >= 0 else "🔴"
        blk = [
            "",
            f"{em_tok} <b>{sym}</b> · <b>{avg_pct:+.1f}%</b> (<b>{tok_pnl:+.2f}€</b>) | ⏱ <b>{rem_str}</b>",
            f"Now: {_fmt_px(cur_px)} | Liq: ${cur_liq:,.0f} | In: {ent_hm}",
            *w_lines,
            f'🔗 <a href="https://dexscreener.com/solana/{tok}">DexScreener</a> | <code>{tok}</code>',
        ]
        tok_blocks.append(blk)

    hdr_lbl = "🌙 <b>MOONBAG APERTE [🌊 3.2]</b>" if only_moonbag else "⏳ <b>APERTE [🌊 3.2]</b>"
    lines = [f"{hdr_lbl} · {len(by_tok)} coin · <b>{tot_unr:+.2f}€</b>"]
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
    if only_moonbag:
        kb.append([
            {"text": "⏳ Tutte", "callback_data": "refresh_open"},
            {"text": "🔄 Aggiorna", "callback_data": "open_moonbag"},
        ])
    else:
        mb_lbl = f"🌙 Moonbag ({mb_count})" if mb_count > 0 else "🌙 Moonbag"
        kb.append([
            {"text": mb_lbl, "callback_data": "open_moonbag"},
            {"text": "🔄 Aggiorna", "callback_data": "refresh_open_all"},
        ])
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
        title = f"📊 <b>OGGI {d_lbl} [🌊 3.2]</b> · {now_hm}"
    else:
        d_start = d_end = None
        title = f"📊 <b>STATISTICHE [🌊 3.2]</b> · {now_str}"

    blocks = []
    inactive = []
    grand_pnl = 0.0
    grand_trades = 0
    grand_wins = 0
    grand_losses = 0

    for w in WALLETS:
        d = wdata_map[w["key"]]
        if not d["exists"]:
            continue
        cl = d["closed"]
        if d_start is not None:
            cl = [p for p in cl if d_start <= (p.get("exit_ts") or 0) < d_end]
        op_cnt = len(d["open"])
        n = len(cl)

        if n == 0 and op_cnt == 0:
            inactive.append(w["key"])
            continue

        wins = [p for p in cl if p["pnl_eur"] > 0]
        losses = [p for p in cl if p["pnl_eur"] <= 0]
        pnls = [p["pnl_eur"] for p in cl]
        tot_pnl = sum(pnls)
        grand_pnl += tot_pnl
        grand_trades += n
        grand_wins += len(wins)
        grand_losses += len(losses)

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
        if not w.get("active", True):
            s_lbl = s_lbl + " · IN PAUSA"
        l1 = f"{w['icon']} <b>{w['key']}</b> [{s_lbl}] · <b>{tot_pnl:+.2f}€</b>"
        l2 = f"- {n} trade ({len(wins)}🟢 / {len(losses)}🔴) · WR {wr:.0f}% · PF {pf}"

        wl_parts = []
        if wins:
            wl_parts.append(f"Win {avg_w:+.2f}€")
        if losses:
            wl_parts.append(f"Loss {avg_l:+.2f}€")
        wl_txt = (" · " + " / ".join(wl_parts)) if wl_parts else ""
        l3 = f"- Avg {avg_t:+.2f}€{wl_txt}"

        extras = []
        if runners:
            extras.append(f"Run: {len(runners)} ({run_pnl:+.2f}€)")
        if rugs:
            extras.append(f"Rug: {len(rugs)} ({rug_pnl:+.2f}€)")
        if w.get("moonbag") and cl:
            mb_n = sum(1 for p in cl if p.get("t1_done"))
            if mb_n:
                extras.append(f"MB75:{mb_n}")
        if op_cnt > 0:
            extras.append(f"Open: {op_cnt}")

        card = [l1, l2, l3]
        if extras:
            card.append("- " + " · ".join(extras))
        blocks.append((tot_pnl, card))

    grand_wr = (100.0 * grand_wins / grand_trades) if grand_trades > 0 else 0.0
    summary = f"Totale: <b>{grand_pnl:+.2f}€</b> · {grand_trades} trade ({grand_wins}🟢 / {grand_losses}🔴 · WR {grand_wr:.0f}%)"
    lines = [title, summary]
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


def build_w2_history_page(wallet_key: str = "B1", page: int = 0, per_page: int = 10) -> tuple[str, dict]:
    wmap = {w["key"]: w for w in WALLETS}
    wk = wallet_key.upper() if wallet_key and wallet_key.upper() in wmap else WALLETS[0]["key"]
    w = wmap[wk]
    d = _load_wallet_data(w["db"])
    cl = list(reversed(d["closed"]))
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
            reason = str(p.get("exit_reason") or "TIME")
            extra = " [MB75]" if (w.get("moonbag") and p.get("t1_done")) else ""
            lines.append(
                f"{em} #{p['id']} <b>{sym}</b> ({sz:.0f}€) | {pnl:+.2f}€ ({pct:+.1f}%) | {dt_s} | {html.escape(reason)}{extra}"
            )

    w_btns = []
    for item in WALLETS:
        k = item["key"]
        lbl = f"✅ {k}" if k == wk else f"{item['icon']} {k}"
        w_btns.append({"text": lbl, "callback_data": f"w2_hist:{k}:0"})
    wallet_rows = [w_btns[i : i + 3] for i in range(0, len(w_btns), 3)]

    row_nav = []
    if page > 0:
        row_nav.append({"text": "◀️ Prec", "callback_data": f"w2_hist:{wk}:{page - 1}"})
    row_nav.append({"text": "🔄 Aggiorna", "callback_data": f"w2_hist:{wk}:{page}"})
    if page + 1 < total_pages:
        row_nav.append({"text": "Succ ▶️", "callback_data": f"w2_hist:{wk}:{page + 1}"})

    return NL.join(lines), {"inline_keyboard": [*wallet_rows, row_nav]}


def _match_pair_trades(cl_a: list[dict], cl_b: list[dict]) -> list[tuple[dict, dict]]:
    used_b: set[int] = set()
    pairs: list[tuple[dict, dict]] = []
    for pa in cl_a:
        tok = pa["token"]
        ta = float(pa.get("entry_ts") or 0.0)
        mb = next(
            (p for p in cl_b if p["id"] not in used_b and p["token"] == tok and abs(float(p.get("entry_ts") or 0.0) - ta) <= 120.0),
            None,
        )
        if mb:
            used_b.add(mb["id"])
            pairs.append((pa, mb))
    return pairs


def _wallet_summary_line(w: dict, d: dict) -> str:
    cl, op = d["closed"], d["open"]
    s_lbl = html.escape(_short_label(w["label"]))
    if not w.get("active", True):
        s_lbl = s_lbl + " · ARCH"
    op_tag = f" · {len(op)} open" if op else ""
    if not cl:
        return f"{w['icon']} <b>{w['key']}</b> [{s_lbl}] · 0t{op_tag}"
    pnls = [float(p.get("pnl_eur") or 0.0) for p in cl]
    tot = sum(pnls)
    wr = 100.0 * sum(1 for x in pnls if x > 0) / len(pnls)
    mb_tag = ""
    if w.get("moonbag"):
        mb_n = sum(1 for p in cl if p.get("t1_done"))
        if mb_n:
            mb_tag = f" · MB75:{mb_n}"
    return f"{w['icon']} <b>{w['key']}</b> [{s_lbl}] · <b>{tot:+.2f}€</b> | {len(cl)}t · WR {wr:.0f}% · PF {_pf_str(pnls)}{mb_tag}{op_tag}"


def build_w2_compare_message(last_n: int = 8) -> tuple[str, dict]:
    wmap = {w["key"]: w for w in WALLETS}
    wdata = {w["key"]: _load_wallet_data(w["db"]) for w in WALLETS}

    lines = ["⚖️ <b>CONFRONTO A/B [🌊 3.2]</b>"]

    # 1. A/B BREAKOUT: B1 Core vs B2 Clean vs B3 Clean BE35
    lines.append("")
    lines.append("💎 <b>BREAKOUT (30m · age≤8.5m): B1 vs B2 vs B3</b>")
    for wk in ("B1", "B2", "B3"):
        if wk in wmap:
            lines.append(_wallet_summary_line(wmap[wk], wdata[wk]))
    if "B1" in wdata and "B2" in wdata:
        p12 = _match_pair_trades(wdata["B1"]["closed"], wdata["B2"]["closed"])
        if p12:
            d12 = sum(b["pnl_eur"] - a["pnl_eur"] for a, b in p12)
            only_b1 = [p for p in wdata["B1"]["closed"] if p["id"] not in {a["id"] for a, _ in p12}]
            lines.append(f"• B1∩B2: {len(p12)}t (Δ {d12:+.2f}€) | Scartati da B2: {len(only_b1)}t ({sum(p['pnl_eur'] for p in only_b1):+.2f}€)")
    if "B2" in wdata and "B3" in wdata:
        p23 = _match_pair_trades(wdata["B2"]["closed"], wdata["B3"]["closed"])
        if p23:
            d23 = sum(b["pnl_eur"] - a["pnl_eur"] for a, b in p23)
            lines.append(f"• B2 vs B3 BE35 ({len(p23)}t comuni): <b>Δ B3 {d23:+.2f}€</b>")

    # 2. A/B FRENZY: F1 Trail25 vs F3 Moonbag TR35 vs F4 Clean TR35 + F2 Sniper
    lines.append("")
    lines.append("🔥 <b>FRENZY: F1 vs F3 vs F4 (DP≤3m) · F2 Sniper</b>")
    for wk in ("F1", "F3", "F4", "F2"):
        if wk in wmap:
            lines.append(_wallet_summary_line(wmap[wk], wdata[wk]))
    if "F1" in wdata and "F3" in wdata:
        p13 = _match_pair_trades(wdata["F1"]["closed"], wdata["F3"]["closed"])
        if p13:
            t1 = sum(a["pnl_eur"] for a, _ in p13)
            t3 = sum(b["pnl_eur"] for _, b in p13)
            lines.append(f"• F1∩F3 ({len(p13)}t): F1 {t1:+.2f}€ vs F3 {t3:+.2f}€ (<b>Δ F3 {t3 - t1:+.2f}€</b>)")

    # 3. Archivio
    arc_keys = [w["key"] for w in WALLETS if not w.get("active", True)]
    if arc_keys:
        lines.append("")
        lines.append("📦 <b>ARCHIVIO (in pausa)</b>")
        for wk in arc_keys:
            lines.append(_wallet_summary_line(wmap[wk], wdata[wk]))

    lines.append("")
    now_hms = datetime.fromtimestamp(time.time(), tz=ROME_TZ).strftime("%H:%M:%S")
    lines.append(f"🕒 <i>{now_hms}</i>")
    markup = {"inline_keyboard": [[{"text": "🔄 Aggiorna", "callback_data": "refresh_compare"}]]}
    return NL.join(lines), markup
