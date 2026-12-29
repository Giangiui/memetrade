from __future__ import annotations

import html
import http.client
import json
import os
import sqlite3
import time
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from wallets_config import WALLETS
import http_client

BASE_DIR = "/home/azureuser/memecoin_bot"
TICKS_DB = os.path.join(BASE_DIR, "wave2_ticks.db")
MEMECOINS_DB = os.path.join(BASE_DIR, "memecoins.db")
DEX_LIVE_CACHE_TTL = 3.0
_DEX_LIVE_CACHE: dict[str, tuple[float, dict]] = {}
EUR_USD = float(os.environ.get("EUR_USD", "1.08"))
START_CAPITAL = 1000.0
ROME_TZ = ZoneInfo("Europe/Rome")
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


def _load_wallet_data(db_path: str, with_closed: bool = True) -> dict:
    """Wallet state for the views; a DB that cannot be read yields an empty wallet (logged), not an error."""
    out = {"exists": False, "cash": START_CAPITAL, "closed": [], "open": [], "first_ts": None}
    if not os.path.exists(db_path):
        return out
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        conn.execute("PRAGMA query_only = ON;")
    except sqlite3.Error as exc:
        print(f"[wave2_ui] {db_path} non leggibile: {exc}", flush=True)
        return out
    out["exists"] = True
    conn.row_factory = sqlite3.Row
    try:
        r_cash = conn.execute("SELECT value FROM state WHERE key='cash_eur'").fetchone()
        if r_cash:
            out["cash"] = float(r_cash["value"])
        if with_closed:
            out["closed"] = [dict(r) for r in conn.execute(
                "SELECT * FROM positions WHERE status='CLOSED' AND pnl_eur IS NOT NULL ORDER BY id ASC"
            ).fetchall()]
        out["open"] = [dict(r) for r in conn.execute(
            "SELECT * FROM positions WHERE status='OPEN' ORDER BY id ASC"
        ).fetchall()]
        r_first = conn.execute("SELECT MIN(entry_ts) AS m FROM positions").fetchone()
        out["first_ts"] = float(r_first["m"]) if (r_first and r_first["m"]) else os.path.getctime(db_path)
    except sqlite3.Error as exc:
        print(f"[wave2_ui] {db_path} non leggibile: {exc}", flush=True)
        out.update({"exists": False, "closed": [], "open": []})
    finally:
        conn.close()
    return out


def _is_conn_error(exc: Exception) -> bool:
    if isinstance(exc, (ConnectionError, http.client.RemoteDisconnected)):
        return True
    reqs = getattr(http_client, "requests", None)
    if reqs is not None:
        conn_cls = getattr(getattr(reqs, "exceptions", None), "ConnectionError", None)
        if conn_cls is not None and isinstance(exc, conn_cls):
            return True
    low = f"{type(exc).__name__} {exc}".lower()
    return "remotedisconnected" in low or "connectionreset" in low or "connection aborted" in low


def _parse_dex_pairs(data) -> list[dict]:
    if isinstance(data, list):
        return [p for p in data if isinstance(p, dict)]
    if isinstance(data, dict):
        return [p for p in (data.get("pairs") or []) if isinstance(p, dict)]
    return []


def _fmt_age_short(age_s: float) -> str:
    s = max(0, int(age_s))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    return f"{s // 3600}h"


def _fetch_dex_live(tokens: list[str]) -> dict[str, dict]:
    res: dict[str, dict] = {}
    if not tokens:
        return res

    now_mono = time.monotonic()
    if len(_DEX_LIVE_CACHE) > 200:
        for k in [k for k, (ts_c, _) in _DEX_LIVE_CACHE.items() if now_mono - ts_c > DEX_LIVE_CACHE_TTL]:
            _DEX_LIVE_CACHE.pop(k, None)

    to_fetch: list[str] = []
    for tok in dict.fromkeys(tokens):
        cached = _DEX_LIVE_CACHE.get(tok)
        if cached is not None and (now_mono - cached[0]) <= DEX_LIVE_CACHE_TTL:
            res[tok] = dict(cached[1])
        else:
            to_fetch.append(tok)

    if not to_fetch:
        return res

    req_timeout = 2.5 if (http_client._urlopen_is_patched() or http_client.requests is None) else (1.5, 2.5)
    for i in range(0, len(to_fetch), 25):
        batch = ",".join(to_fetch[i:i + 25])
        endpoints = (
            ("v1", f"https://api.dexscreener.com/tokens/v1/solana/{batch}"),
            ("latest", f"https://api.dexscreener.com/latest/dex/tokens/{batch}"),
        )
        batch_res: dict[str, dict] = {}
        for ep_tag, url in endpoints:
            for attempt in range(2):
                req = urllib.request.Request(url, headers={"User-Agent": "wave3-ui/1.0"})
                try:
                    with http_client.open_url(req, timeout=req_timeout) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                    for p in _parse_dex_pairs(data):
                        addr = (p.get("baseToken") or {}).get("address")
                        px = float(p.get("priceUsd") or 0.0)
                        liq = float((p.get("liquidity") or {}).get("usd") or 0.0)
                        if addr and px > 0 and (addr not in batch_res or liq > batch_res[addr]["liq"]):
                            batch_res[addr] = {"px": px, "liq": liq, "src": "dex", "age_s": 0.0}
                    break
                except Exception as exc:
                    if attempt == 0 and _is_conn_error(exc):
                        http_client.reset_session()
                        print(f"[OPEN DEX ERR] {ep_tag} stale socket, retry: {exc}", flush=True)
                        continue
                    print(f"[OPEN DEX ERR] {ep_tag}: {exc}", flush=True)
                    break
            if batch_res:
                break
        if batch_res:
            ts_now = time.monotonic()
            for addr, entry in batch_res.items():
                _DEX_LIVE_CACHE[addr] = (ts_now, dict(entry))
                res[addr] = entry
    return res


def _fetch_local_price_fallback(tokens: list[str], now_ts: float | None = None) -> dict[str, dict]:
    """Read-only local fallback: latest non-outlier tick in wave2_ticks.db, then memecoins.db snapshots."""
    res: dict[str, dict] = {}
    if not tokens:
        return res
    now_v = now_ts if now_ts is not None else time.time()
    remaining = list(dict.fromkeys(tokens))

    if os.path.exists(TICKS_DB):
        conn = None
        try:
            conn = sqlite3.connect(f"file:{TICKS_DB}?mode=ro", uri=True, timeout=2)
            conn.execute("PRAGMA query_only = ON;")
            for tok in remaining:
                row = conn.execute(
                    "SELECT price_usd, liq_usd, ts_sec FROM ticks "
                    "WHERE token = ? AND COALESCE(is_outlier, 0) = 0 AND price_usd > 0 "
                    "ORDER BY ts_sec DESC LIMIT 1",
                    (tok,),
                ).fetchone()
                if row and row[0] and float(row[0]) > 0:
                    age_s = max(0.0, now_v - float(row[2])) if row[2] is not None else 0.0
                    res[tok] = {
                        "px": float(row[0]),
                        "liq": float(row[1] or 0.0),
                        "src": "tick",
                        "age_s": age_s,
                    }
        except sqlite3.Error as exc:
            print(f"[OPEN DEX ERR] ticks fallback: {exc}", flush=True)
        finally:
            if conn is not None:
                conn.close()

    still_missing = [t for t in remaining if t not in res]
    if still_missing and os.path.exists(MEMECOINS_DB):
        conn = None
        try:
            conn = sqlite3.connect(f"file:{MEMECOINS_DB}?mode=ro", uri=True, timeout=2)
            conn.execute("PRAGMA query_only = ON;")
            for tok in still_missing:
                row = conn.execute(
                    "SELECT price_usd, liquidity_usd, collected_at_utc FROM snapshots "
                    "WHERE token_address = ? AND price_usd > 0 "
                    "ORDER BY collected_at_utc DESC LIMIT 1",
                    (tok,),
                ).fetchone()
                if row and row[0] and float(row[0]) > 0:
                    age_s = 0.0
                    if row[2]:
                        try:
                            dt = datetime.fromisoformat(str(row[2]).replace("Z", "+00:00"))
                            if dt.tzinfo is None:
                                dt = dt.replace(tzinfo=timezone.utc)
                            age_s = max(0.0, now_v - dt.timestamp())
                        except Exception:
                            age_s = 0.0
                    res[tok] = {
                        "px": float(row[0]),
                        "liq": float(row[1] or 0.0),
                        "src": "snap",
                        "age_s": age_s,
                    }
        except sqlite3.Error as exc:
            print(f"[OPEN DEX ERR] snapshots fallback: {exc}", flush=True)
        finally:
            if conn is not None:
                conn.close()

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


def build_w2_wallet_message(show_archived: bool = False) -> str:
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
            gt = w.get("gate_target")
            if not d["exists"]:
                n_lbl = f"0/{gt}t" if gt else "0t"
                out.append(f"{w['icon']} <b>{w['key']}</b> · {n_lbl} · 0.00€")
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
            if cl_today and w.get("active", True):  # same "Oggi" as /stats today: active wallets only
                tot_today += sum(p["pnl_eur"] for p in cl_today)
            op_tag = f" · {op_cnt}⏳" if op_cnt > 0 else ""
            n_lbl = f"{n}/{gt}t" if gt else f"{n}t"
            out.append(f"{w['icon']} <b>{w['key']}</b> · <b>{tp:+.2f}€</b> | {n_lbl} · WR {wr:.0f}% · PF {pf}{op_tag}")
        return out, g_pnl

    if show_archived:
        arc_w = [w for w in WALLETS if not w.get("active", True)]
        r_arc, p_arc = _fmt_group(arc_w)
        lines = [
            f"📦 <b>ARCHIVIO PORTAFOGLI [🌊 v4]</b> · <b>{p_arc:+.2f}€</b>",
            "<i>In pausa · solo storico (nessun nuovo ingresso)</i>",
            "",
            *(r_arc if r_arc else ["Nessun portafoglio archiviato."]),
            "",
            f"📌 Wallet archiviati: {len(arc_w)} | Open residui: {tot_open}",
        ]
        return NL.join(lines)

    brk_w = [w for w in WALLETS if w.get("category") == "BREAKOUT" and w.get("active", True)]
    cnf_w = [w for w in WALLETS if w.get("category") == "CONFIRM" and w.get("active", True)]
    bst_w = [w for w in WALLETS if w.get("category") == "BOOST" and w.get("active", True)]
    frz_w = [w for w in WALLETS if w.get("category") == "FRENZY" and w.get("active", True)]
    wak_w = [w for w in WALLETS if w.get("category") == "WAKE" and w.get("active", True)]
    r_brk, p_brk = _fmt_group(brk_w)
    r_cnf, p_cnf = _fmt_group(cnf_w)
    r_bst, p_bst = _fmt_group(bst_w)
    r_frz, p_frz = _fmt_group(frz_w)
    r_wak, p_wak = _fmt_group(wak_w)

    lines = [
        "💼 <b>PORTAFOGLI [🌊 v4]</b>",
        "",
        f"💎 <b>BREAKOUT (30m · age≤8.5m)</b> · <b>{p_brk:+.2f}€</b>",
        *r_brk,
        "",
        *([f"🔎 <b>CONFIRM (30m · conf +3m)</b> · <b>{p_cnf:+.2f}€</b>", *r_cnf, ""] if r_cnf else []),
        *([f"🚀 <b>BOOST (30m)</b> · <b>{p_bst:+.2f}€</b>", *r_bst, ""] if r_bst else []),
        f"🔥 <b>FRENZY (15m / 6h)</b> · <b>{p_frz:+.2f}€</b>",
        *r_frz,
        "",
        *([f"🌅 <b>WAKE-UP (60m · 06–12 IT)</b> · <b>{p_wak:+.2f}€</b>", *r_wak, ""] if r_wak else []),
        f"📌 Open: {tot_open} | Oggi: <b>{tot_today:+.2f}€</b> | Attivi: <b>{tot_active:+.2f}€</b>",
    ]
    return NL.join(lines)


def build_w2_wallet_view(show_archived: bool = False) -> tuple[str, dict]:
    txt = build_w2_wallet_message(show_archived=show_archived)
    n_arch = sum(1 for w in WALLETS if not w.get("active", True))
    if show_archived:
        row = [
            {"text": "💼 Attivi", "callback_data": "w2_wallet:active"},
            {"text": "🔄 Aggiorna", "callback_data": "w2_wallet:arch"},
        ]
    elif n_arch > 0:
        row = [
            {"text": f"📦 Archivio ({n_arch})", "callback_data": "w2_wallet:arch"},
            {"text": "🔄 Aggiorna", "callback_data": "w2_wallet:active"},
        ]
    else:
        row = [{"text": "🔄 Aggiorna", "callback_data": "w2_wallet:active"}]
    return txt, {"inline_keyboard": [row]}


def build_w2_open_message(only_moonbag: bool = False) -> tuple[str, dict]:
    now_ts = time.time()
    wdata_map = {w["key"]: _load_wallet_data(w["db"], with_closed=False) for w in WALLETS}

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
            lines = ["🌙 <b>Nessuna Moonbag aperta [🌊 v4]</b>", f"🕒 <i>{now_hms}</i>"]
            kb = [[{"text": "⏳ Tutte", "callback_data": "refresh_open"}, {"text": "🔄 Aggiorna", "callback_data": "open_moonbag"}]]
        else:
            lines = ["⏳ <b>Nessuna posizione aperta [🌊 v4]</b>", f"🕒 <i>{now_hms}</i>"]
            mb_lbl = f"🌙 Moonbag ({mb_count})" if mb_count > 0 else "🌙 Moonbag"
            kb = [[{"text": mb_lbl, "callback_data": "open_moonbag"}, {"text": "🔄 Aggiorna", "callback_data": "refresh_open_all"}]]
        return NL.join(lines), {"inline_keyboard": kb}

    tok_list = list(by_tok.keys())
    live_map = _fetch_dex_live(tok_list)
    missing_toks = [t for t in tok_list if not (live_map.get(t) and float(live_map[t].get("px") or 0.0) > 0)]
    if missing_toks:
        fb_map = _fetch_local_price_fallback(missing_toks, now_ts=now_ts)
        for t, entry in fb_map.items():
            live_map[t] = entry

    tot_unr = 0.0
    any_priced = False
    any_fb = False
    tok_blocks = []

    for tok, items in by_tok.items():
        first_p = items[0][1]
        sym = html.escape(str(first_p.get("symbol") or tok[:8]))
        lv = live_map.get(tok)
        cur_px = float(lv["px"]) if (lv and lv.get("px")) else 0.0
        has_px = cur_px > 0
        is_fb = bool(has_px and lv.get("src") in ("tick", "snap"))
        if is_fb:
            any_fb = True
        fb_mark = "~" if is_fb else ""
        fb_age = f" (~{_fmt_age_short(float(lv.get('age_s') or 0.0))})" if is_fb else ""
        cur_liq = float(lv["liq"]) if (lv and lv.get("liq")) else float(first_p.get("liq_usd") or 0.0)

        pcts = []
        tok_pnl = 0.0
        tok_has_val = False
        w_lines = []
        ent_hm = datetime.fromtimestamp(first_p["entry_ts"], tz=ROME_TZ).strftime("%H:%M")
        rem_str = _fmt_rem(first_p["exit_due_ts"] - now_ts)

        for w, p in items:
            sz = float(p.get("size_eur") or 10.0)
            rem_raw = int(p.get("rem_token_raw") or 0)
            real_eur = float(p.get("realized_eur") or 0.0)
            tok_raw = int(p.get("token_amount_raw") or 0)
            tok_dec = p.get("tok_dec")
            dec = int(tok_dec) if tok_dec is not None else 6
            pos_has_val = True
            if has_px and rem_raw > 0:
                rem_val_eur = ((rem_raw / (10 ** dec)) * cur_px) / EUR_USD
                live_pnl = (real_eur + rem_val_eur) - sz
            elif real_eur > 0:
                # Moonbag with realized profit and no live price: value remaining share at cost basis.
                rem_val_eur = sz * (rem_raw / tok_raw) if tok_raw > 0 else sz
                live_pnl = (real_eur + rem_val_eur) - sz
            else:
                pos_has_val = False
                live_pnl = 0.0

            if pos_has_val:
                live_pct = (live_pnl / sz * 100.0) if sz > 0 else 0.0
                tok_pnl += live_pnl
                tot_unr += live_pnl
                pcts.append(live_pct)
                tok_has_val = True
                any_priced = True

            wk = w["key"]
            if w.get("category") in ("BREAKOUT", "CONFIRM", "BOOST"):
                sh_tag = " · Shadow" if w.get("shadow_delay") else ""
                extra = f" (SL-25% {w.get('be_tag', 'BE_50')}{sh_tag})"
            elif w.get("category") == "WAKE":
                extra = " (SL-25% TP3x 60m)"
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

            pnl_lbl = f"{fb_mark}{live_pnl:+.2f}€" if pos_has_val else "n/d"
            w_lines.append(
                f"{w['icon']} <b>{wk}</b> #{p['id']} ({sz:.0f}€): <b>{pnl_lbl}</b>{extra}"
            )

        if tok_has_val:
            avg_pct = sum(pcts) / len(pcts) if pcts else 0.0
            em_tok = "🟢" if avg_pct >= 0 else "🔴"
            tok_hdr_val = f"<b>{fb_mark}{avg_pct:+.1f}%</b> (<b>{fb_mark}{tok_pnl:+.2f}€</b>)"
        else:
            em_tok = "⚪"
            tok_hdr_val = "<b>n/d</b>"
        now_px_lbl = f"{_fmt_px(cur_px)}{fb_age}" if has_px else "n/d"
        blk = [
            "",
            f"{em_tok} <b>{sym}</b> · {tok_hdr_val} | ⏱ <b>{rem_str}</b>",
            f"Now: {now_px_lbl} | Liq: ${cur_liq:,.0f} | In: {ent_hm}",
            *w_lines,
            f'🔗 <a href="https://dexscreener.com/solana/{tok}">DexScreener</a> | <code>{tok}</code>',
        ]
        tok_blocks.append(blk)

    hdr_lbl = "🌙 <b>MOONBAG APERTE [🌊 v4]</b>" if only_moonbag else "⏳ <b>APERTE [🌊 v4]</b>"
    tot_lbl = f"{'~' if any_fb else ''}{tot_unr:+.2f}€" if any_priced else "n/d"
    lines = [f"{hdr_lbl} · {len(by_tok)} coin · <b>{tot_lbl}</b>"]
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
    from datetime import timedelta as _td
    now_ts = time.time()
    now_str = datetime.fromtimestamp(now_ts, tz=ROME_TZ).strftime("%d/%m %H:%M")
    today_str = datetime.fromtimestamp(now_ts, tz=ROME_TZ).strftime("%Y-%m-%d")
    if day_filter:
        df_norm = str(day_filter).strip().lower()
        if df_norm in ("today", "oggi"):
            day_filter = today_str
        elif df_norm in ("yesterday", "ieri"):
            day_filter = (datetime.fromtimestamp(now_ts, tz=ROME_TZ) - _td(days=1)).strftime("%Y-%m-%d")
        d_start, d_end = _day_bounds(day_filter)
        d_lbl = datetime.strptime(day_filter, "%Y-%m-%d").strftime("%d/%m")
        now_hm = datetime.fromtimestamp(now_ts, tz=ROME_TZ).strftime("%H:%M")
        if day_filter == today_str:
            title = f"📊 <b>OGGI {d_lbl} [🌊 v4]</b> · {now_hm}"
        else:
            title = f"📊 <b>GIORNO {d_lbl} [🌊 v4]</b>"
    else:
        d_start = d_end = None
        title = f"📊 <b>STATISTICHE [🌊 v4]</b> · {now_str}"

    families = [
        ("breakout", "📈 <b>Breakout</b>"),
        ("boost",    "🚀 <b>Boost &amp; Combo</b>"),
        ("frenzy",   "🔥 <b>Frenzy</b>"),
        ("wake",     "🌅 <b>Wake-Up</b>"),
        ("other",    "🧩 <b>Altro</b>"),
    ]
    fam_items = {k: [] for k, _ in families}
    zero_active = []
    arch_parts = []
    tot_n = tot_w = tot_l = 0
    tot_pnl_act = 0.0

    for w in WALLETS:
        d = _load_wallet_data(w["db"])
        cl = d["closed"] if d["exists"] else []
        if d_start is not None:
            cl = [x for x in cl if d_start <= (x.get("exit_ts") or 0) < d_end]
        n = len(cl)
        is_act = bool(w.get("active", True))
        if not is_act:
            if n > 0:
                ap = sum(x["pnl_eur"] for x in cl)
                arch_parts.append(f"{w['key']} {ap:+.2f}€ ({n}t)")
            continue
        if n == 0:
            zero_active.append(f"{w['icon']} {w['key']}")
            continue

        pnls = [x["pnl_eur"] for x in cl]
        tot_pnl = sum(pnls)
        wins = [x for x in pnls if x > 0]
        losses = [x for x in pnls if x <= 0]
        wr = 100.0 * len(wins) / n
        pf = _pf_str(pnls)
        avg = tot_pnl / n
        tot_n += n
        tot_w += len(wins)
        tot_l += len(losses)
        tot_pnl_act += tot_pnl

        extras = []
        runs = [x for x in cl if (x.get("pnl_pct") or 0) >= 50.0]
        rugs = [x for x in cl if (x.get("pnl_pct") or 0) <= -95.0]
        if runs:
            extras.append(f"Run {len(runs)}")
        if rugs:
            extras.append(f"💀{len(rugs)}")
        if w.get("moonbag"):
            mb_n = sum(1 for x in cl if x.get("t1_done"))
            if mb_n:
                extras.append(f"MB75:{mb_n}")
        ext_s = (" · " + " · ".join(extras)) if extras else ""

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
            "w": len(wins), "l": len(losses),
            "pnl": tot_pnl, "wr": wr, "pf": pf, "avg": avg, "ext_s": ext_s,
        })

    wr_tot = (100.0 * tot_w / tot_n) if tot_n > 0 else 0.0
    tot_dot = "🟢" if tot_pnl_act > 0 else ("🔴" if tot_pnl_act < 0 else "⚪")
    lines = [
        title,
        f"{tot_dot} <b>{tot_pnl_act:+.2f}€</b> · {tot_n}t ({tot_w}🟢/{tot_l}🔴 · WR {wr_tot:.0f}%)",
    ]

    for fk, ftitle in families:
        items = fam_items[fk]
        if not items:
            continue
        items.sort(key=lambda x: x["pnl"], reverse=True)
        fpnl = sum(x["pnl"] for x in items)
        fn = sum(x["n"] for x in items)
        fw = sum(x["w"] for x in items)
        fwr = (100.0 * fw / fn) if fn > 0 else 0.0
        lines.append("")
        lines.append(f"{ftitle} (<code>{fpnl:+.2f}€</code> · {fn}t · WR {fwr:.0f}%)")
        for it in items:
            dot = "🟢" if it["pnl"] > 0 else ("🔴" if it["pnl"] < 0 else "⚪")
            lines.append(
                f"{dot} {it['icon']} <b>{it['key']}</b> · {it['n']}t | <b>{it['pnl']:+.2f}€</b> ({it['w']}🟢/{it['l']}🔴)"
            )
            lines.append(
                f"└ WR <b>{it['wr']:.0f}%</b> · PF <b>{it['pf']}</b> · Avg {it['avg']:+.2f}€{it['ext_s']}"
            )

    if zero_active:
        lines.append("")
        lines.append(f"<i>0t: {' · '.join(zero_active)}</i>")
    if arch_parts:
        lines.append("")
        lines.append(f"📦 <i>Archiviati: {' · '.join(arch_parts)}</i>")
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
    cl = sorted(d["closed"], key=lambda p: (p.get("exit_ts") or 0.0, p.get("id") or 0), reverse=True)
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
        if not item.get("active", True):
            continue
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


def _match_pair_trades(cl_a: list[dict], cl_b: list[dict], max_dt_sec: float = 120.0) -> list[tuple[dict, dict]]:
    used_b: set[int] = set()
    pairs: list[tuple[dict, dict]] = []
    for pa in cl_a:
        tok = pa["token"]
        ta = float(pa.get("entry_ts") or 0.0)
        mb = next(
            (p for p in cl_b if p["id"] not in used_b and p["token"] == tok and abs(float(p.get("entry_ts") or 0.0) - ta) <= max_dt_sec),
            None,
        )
        if mb:
            used_b.add(mb["id"])
            pairs.append((pa, mb))
    return pairs


_CMP_TAGS = {
    "B1": "Core", "B2": "Clean", "B3": "BE35", "B4": "Core No-AM", "B5": "Clean No-AM", "B6": "VarSize",
    "B5_REAL": "Shadow Cap3%",
    "C1": "Conf+3m", "K1": "Young", "K2": "Combo DP+B", "K2_CURVE120": "Curve≥120s", "K2_REAL": "Shadow Cap3%",
    "F1": "3.4 15m", "F2": "NoAge", "F2_V4": "V4 15m", "F3": "3.4 MB35", "F4": "3.4 NoVer",
    "W1_WAKE": "06-12 CET",
}


def _wallet_summary_line(w: dict, d: dict) -> str:
    cl, op = d["closed"], d["open"]
    tag = _CMP_TAGS.get(w["key"], _short_label(w["label"]))
    op_s = f" · {len(op)}⏳" if op else ""
    if not cl:
        return f"{w['icon']} <b>{w['key']}</b> {tag} · <i>0t</i>{op_s}"
    pnls = [float(p.get("pnl_eur") or 0.0) for p in cl]
    tot = sum(pnls)
    wr = 100.0 * sum(1 for x in pnls if x > 0) / len(pnls)
    mb_s = ""
    if w.get("moonbag"):
        mb_n = sum(1 for p in cl if p.get("t1_done"))
        if mb_n:
            mb_s = f" · MB:{mb_n}"
    return f"{w['icon']} <b>{w['key']}</b> {tag} · <b>{tot:+.2f}€</b> | {len(cl)}t · {wr:.0f}% · PF {_pf_str(pnls)}{mb_s}{op_s}"


def build_w2_compare_message(last_n: int = 8) -> tuple[str, dict]:
    wmap = {w["key"]: w for w in WALLETS}
    wdata = {w["key"]: _load_wallet_data(w["db"]) for w in WALLETS}
    now_hm = datetime.fromtimestamp(time.time(), tz=ROME_TZ).strftime("%H:%M")

    lines = [f"⚖️ <b>CONFRONTO A/B [🌊 v4]</b> · {now_hm}"]

    # 1. BREAKOUT (attivi)
    lines.append("")
    lines.append("💎 <b>BREAKOUT</b> · 30m (age≤8.5m)")
    for wk in ("B1", "B2", "B5", "B6", "B5_REAL"):
        if wk in wmap and wmap[wk].get("active", True):
            lines.append(_wallet_summary_line(wmap[wk], wdata[wk]))
    if "B1" in wdata and "B2" in wdata:
        p12 = _match_pair_trades(wdata["B1"]["closed"], wdata["B2"]["closed"])
        if p12:
            d12 = sum(b["pnl_eur"] - a["pnl_eur"] for a, b in p12)
            only_b1 = [p for p in wdata["B1"]["closed"] if p["id"] not in {a["id"] for a, _ in p12}]
            lines.append(f"↳ <i>B2 vs B1</i> ({len(p12)}t): <b>Δ {d12:+.2f}€</b> · scartati {len(only_b1)}t ({sum(p['pnl_eur'] for p in only_b1):+.2f}€)")
    if "B5" in wdata and "B5_REAL" in wdata:
        p5r = _match_pair_trades(wdata["B5"]["closed"], wdata["B5_REAL"]["closed"])
        if p5r:
            d5r = sum(b["pnl_eur"] - a["pnl_eur"] for a, b in p5r)
            lines.append(f"↳ <i>B5_REAL vs B5</i> ({len(p5r)}t): <b>Δ {d5r:+.2f}€</b>")

    # 2. BOOST (attivi)
    if any(k in wmap and wmap[k].get("active", True) for k in ("K1", "K2", "K2_CURVE120", "K2_REAL")):
        lines.append("")
        lines.append("🚀 <b>BOOST</b> · 30m (Young / Combo)")
        for wk in ("K1", "K2", "K2_CURVE120", "K2_REAL"):
            if wk in wmap and wmap[wk].get("active", True):
                lines.append(_wallet_summary_line(wmap[wk], wdata[wk]))
        if "K2" in wdata and "K2_CURVE120" in wdata:
            pk2 = _match_pair_trades(wdata["K2"]["closed"], wdata["K2_CURVE120"]["closed"])
            if pk2:
                dk2 = sum(b["pnl_eur"] - a["pnl_eur"] for a, b in pk2)
                lines.append(f"↳ <i>K2_CURVE120 vs K2</i> ({len(pk2)}t): <b>Δ {dk2:+.2f}€</b>")
        if "K2" in wdata and "K2_REAL" in wdata:
            pk2r = _match_pair_trades(wdata["K2"]["closed"], wdata["K2_REAL"]["closed"])
            if pk2r:
                dk2r = sum(b["pnl_eur"] - a["pnl_eur"] for a, b in pk2r)
                lines.append(f"↳ <i>K2_REAL vs K2</i> ({len(pk2r)}t): <b>Δ {dk2r:+.2f}€</b>")

    # 3. FRENZY (attivi)
    lines.append("")
    lines.append("🔥 <b>FRENZY</b> · 15m / MB 6h")
    for wk in ("F2", "F2_V4"):
        if wk in wmap and wmap[wk].get("active", True):
            lines.append(_wallet_summary_line(wmap[wk], wdata[wk]))
    if "F2" in wdata and "F2_V4" in wdata:
        pf2 = _match_pair_trades(wdata["F2"]["closed"], wdata["F2_V4"]["closed"])
        if pf2:
            df2 = sum(b["pnl_eur"] - a["pnl_eur"] for a, b in pf2)
            lines.append(f"↳ <i>F2_V4 vs F2</i> ({len(pf2)}t): <b>Δ {df2:+.2f}€</b>")

    # 3b. WAKE-UP (attivi)
    if "W1_WAKE" in wmap and wmap["W1_WAKE"].get("active", True):
        try:
            from check_milestones import W1_WAKE_TARGET as _wake_gate_t
        except Exception:
            _wake_gate_t = 15
        lines.append("")
        n_w = len(wdata["W1_WAKE"]["closed"])
        lines.append(f"🌅 <b>WAKE-UP</b> · 60m (06–12 IT · Gate {n_w}/{_wake_gate_t}t)")
        lines.append(_wallet_summary_line(wmap["W1_WAKE"], wdata["W1_WAKE"]))

    # 4. Archivio compatto
    arc_parts = []
    for w in WALLETS:
        if not w.get("active", True):
            cl_a = wdata[w["key"]]["closed"]
            if cl_a:
                arc_parts.append(f"{w['key']} {sum(x['pnl_eur'] for x in cl_a):+.2f}€ ({len(cl_a)}t)")
    if arc_parts:
        lines.append("")
        lines.append(f"📦 <i>Archiviati: {' · '.join(arc_parts)}</i>")

    markup = {"inline_keyboard": [[{"text": "🔄 Aggiorna", "callback_data": "refresh_compare"}]]}
    return NL.join(lines), markup
