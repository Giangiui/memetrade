#!/usr/bin/env python3
import argparse
import datetime
import html
import json
import os
import sqlite3
import urllib.parse
import urllib.request

BASE_DIR = "/home/azureuser/memecoin_bot"
STATE_FILE = os.path.join(BASE_DIR, "milestone_state.json")
NL = chr(10)

# Soglie target per il prossimo ciclo di analisi
TARGETS = [
    # --- GATE V4 (Alpha) ---
    {'key': 'W_VERITAS_CLEAN', 'group': 'gate', 'icon': '🧼', 'name': 'Veritas v2 (CLEAN/BE/FAST)', 'db': 'alpha_paper.db', 'wallet': 'W_VERITAS_CLEAN', 'target': 15},
    # --- NUOVI MOTORI & A/B ---
    {'key': 'W_SNOW_S70_20', 'group': 'lab', 'icon': '🧪', 'name': 'Sn0wiper S70 Imp<=2%', 'db': 'alpha_paper.db', 'wallet': 'W_SNOW_S70_20', 'target': 20},
    {'key': 'W_SNOW_S70_25', 'group': 'lab', 'icon': '🎯', 'name': 'Sn0wiper S70 Imp<=2.5%', 'db': 'alpha_paper.db', 'wallet': 'W_SNOW_S70_25', 'target': 20},
    {'key': 'W_SNOW_S70_GH25', 'group': 'lab', 'icon': '🌊', 'name': 'Sn0wiper S70 Imp<=2.5% GH>=25', 'db': 'alpha_paper.db', 'wallet': 'W_SNOW_S70_GH25', 'target': 20},
    {'key': 'W_SNOW_T18_GH25', 'group': 'lab', 'icon': '📈', 'name': 'Sn0wiper T18 Imp<=2.5% GH>=25', 'db': 'alpha_paper.db', 'wallet': 'W_SNOW_T18_GH25', 'target': 20},
    {'key': 'W_SNOW_T18_CONF', 'group': 'lab', 'icon': '🔗', 'name': 'Sn0wiper T18 CONF (VL<2+GH>=25)', 'db': 'alpha_paper.db', 'wallet': 'W_SNOW_T18_CONF', 'target': 20},
    {'key': 'F3', 'group': 'lab', 'icon': '☄️', 'name': 'Frenzy 3.4 MB35 (chk 10t)', 'db': 'wave2_w7.db', 'wallet': None, 'target': 10},
    {'key': 'B2', 'group': 'lab', 'icon': '🛡️', 'name': 'Breakout Clean (age<=8.5m)', 'db': 'wave2_w2.db', 'wallet': None, 'target': 30},
    {'key': 'B3', 'group': 'lab', 'icon': '⚡', 'name': 'Breakout BE35 (+10%@+35%)', 'db': 'wave2_b3.db', 'wallet': None, 'target': 15},
    {'key': 'B4', 'group': 'lab', 'icon': '🌌', 'name': 'Breakout Core No-AM', 'db': 'wave2_b4.db', 'wallet': None, 'target': 15},
    {'key': 'B5', 'group': 'lab', 'icon': '🦉', 'name': 'Breakout Clean No-AM', 'db': 'wave2_b5.db', 'wallet': None, 'target': 15},
    {'key': 'B6', 'group': 'lab', 'icon': '⚖️', 'name': 'Breakout Clean VarSize', 'db': 'wave2_b6.db', 'wallet': None, 'target': 20},
    {'key': 'C1', 'group': 'lab', 'icon': '🔎', 'name': 'Breakout Conf +3m (chk 10t)', 'db': 'wave2_c1.db', 'wallet': None, 'target': 10},
    {'key': 'K1', 'group': 'lab', 'icon': '🚀', 'name': 'Boost Young (chk 10t)', 'db': 'wave2_k1.db', 'wallet': None, 'target': 10},
    {'key': 'K2', 'group': 'lab', 'icon': '💥', 'name': 'Combo DP+Boost (chk 10t)', 'db': 'wave2_k2.db', 'wallet': None, 'target': 10},
]

def load_tg_creds():
    try:
        from tg_alerts import _load_tg_creds
        tok, cid = _load_tg_creds()
        if tok and cid:
            return tok.strip(), cid.strip()
    except Exception:
        pass
    env_map = {}
    env_path = os.path.join(BASE_DIR, ".env")
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8", errors="ignore") as fh:
            for ln in fh:
                s = ln.strip()
                if s and not s.startswith("#") and "=" in s:
                    k, v = s.split("=", 1)
                    env_map[k.strip()] = v.strip().strip('"').strip("'")
    tok = (os.environ.get("TG_BOT_TOKEN") or env_map.get("TG_BOT_TOKEN") or "").strip()
    cid = (os.environ.get("TG_CHAT_ID") or env_map.get("TG_CHAT_ID") or "").strip()
    return tok, cid


def send_tg(text):
    tok, cid = load_tg_creds()
    if not tok or not cid:
        raise RuntimeError("TG_BOT_TOKEN o TG_CHAT_ID mancanti")
    url = f"https://api.telegram.org/bot{tok}/sendMessage"
    data = urllib.parse.urlencode({
        "chat_id": cid,
        "text": text,
        "parse_mode": "HTML",
    }).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.status


def count_closed(db_name, wallet_key=None):
    """Closed trades of a target; 0 (logged) if its DB cannot be read, so one DB does not stop the others."""
    db_path = os.path.join(BASE_DIR, db_name)
    if not os.path.exists(db_path):
        return 0
    try:
        return _count_closed(db_path, wallet_key)
    except sqlite3.Error as exc:
        print(f"[MILESTONE] {db_name} non leggibile: {exc}")
        return 0


def _count_closed(db_path, wallet_key):
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    try:
        if wallet_key is None:
            row = con.execute(
                "SELECT COUNT(*) FROM positions WHERE UPPER(COALESCE(status,''))='CLOSED'"
            ).fetchone()
            return int(row[0] if row else 0)
        tbls = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        tbl = next((t for t in tbls if "pos" in t.lower()), None)
        if tbl is None:
            return 0
        cols = [r[1] for r in con.execute(f"PRAGMA table_info({tbl})").fetchall()]
        cl = {c.lower(): c for c in cols}
        c_w = next((cl[k] for k in ("wallet", "wallet_id", "strategy") if k in cl), "wallet")
        c_st = next((cl[k] for k in ("status", "state") if k in cl), "status")
        row = con.execute(
            f"SELECT COUNT(*) FROM {tbl} WHERE {c_w}=? AND UPPER(COALESCE({c_st},''))='CLOSED'",
            (wallet_key,),
        ).fetchone()
        return int(row[0] if row else 0)
    finally:
        con.close()


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except Exception:
            pass
    return {"sent": {}, "all_sent_sig": ""}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, STATE_FILE)


def format_message(statuses, newly_hit, trigger_all, now_s, test_prefix=False):
    head = "🧪 <b>[TEST]</b> 🎯 <b>TARGET ANALISI</b> [📊 AUDIT]" if test_prefix else "🎯 <b>TARGET ANALISI</b> [📊 AUDIT]"
    lines = [head, ""]

    if newly_hit:
        lines.append("🔔 <b>Appena raggiunto:</b>")
        for t, n in newly_hit:
            k = html.escape(t["key"])
            nm = html.escape(t["name"])
            lines.append(f"✅ {t['icon']} <b>{k}</b> · <b>{n}/{t['target']}t</b> | {nm}")
        lines.append("")

    gate = [x for x in statuses if x[0].get("group") == "gate"]
    lab = [x for x in statuses if x[0].get("group") != "gate"]

    def _add_section(title, items):
        if not items:
            return
        lines.append(title)
        for t, n, hit in items:
            st_ic = "✅" if hit else "⏳"
            k = html.escape(t["key"])
            nm = html.escape(t["name"])
            lines.append(f"{st_ic} {t['icon']} <b>{k}</b> · {n}/{t['target']}t | {nm}")
        lines.append("")

    _add_section("🚦 <b>Gate v4 (Alpha):</b>", gate)
    _add_section("🧪 <b>Nuovi motori &amp; A/B:</b>", lab)

    gate_ready = sum(1 for _, _, hit in gate if hit)
    tot_ready = sum(1 for _, _, hit in statuses if hit)
    if trigger_all:
        lines.append("🚀 <b>Tutti i target raggiunti: pronto per il Master Prompt!</b>")
    elif gate and gate_ready == len(gate):
        lines.append("🚦 <b>Gate v4 completo: pronto per il passaggio a v4!</b>")
    lines.append(f"🚦 Gate v4: <b>{gate_ready}/{len(gate)}</b> | 📌 Totale: <b>{tot_ready}/{len(statuses)}</b> | 🕒 {now_s}")
    return NL.join(lines)


def build_target_message():
    statuses = []
    all_hit = True
    for t in TARGETS:
        n = count_closed(t["db"], t["wallet"])
        hit = n >= t["target"]
        if not hit:
            all_hit = False
        statuses.append((t, n, hit))
    now_s = datetime.datetime.now().strftime("%d/%m %H:%M")
    return format_message(statuses, [], all_hit, now_s, test_prefix=False)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="Stampa stato senza inviare ne salvare")
    ap.add_argument("--test-tg", action="store_true", help="Invia un test simulando B2 pronto senza salvare stato")
    args = ap.parse_args()

    state = load_state()
    sent = state.get("sent", {})

    statuses = []
    newly_hit = []
    all_hit = True

    for t in TARGETS:
        n = count_closed(t["db"], t["wallet"])
        if args.test_tg and t["key"] == "B2":
            n = t["target"]
        hit = n >= t["target"]
        if not hit:
            all_hit = False
        statuses.append((t, n, hit))
        if args.test_tg:
            if t["key"] == "B2":
                newly_hit.append((t, n))
        elif hit and sent.get(t["key"]) != t["target"]:
            newly_hit.append((t, n))

    all_sig = "|".join(f"{t['key']}:{t['target']}" for t in TARGETS)
    trigger_all = (not args.test_tg) and all_hit and state.get("all_sent_sig") != all_sig
    now_s = datetime.datetime.now().strftime("%d/%m %H:%M")

    if args.dry_run:
        print(f"== MILESTONE CHECK DRY-RUN ({now_s}) ==")
        for t, n, hit in statuses:
            mark = "OK" if hit else ".."
            print(f"  [{mark}] {t['key']:<13} {n:2d}/{t['target']:<2d}  ({t['name']})")
        print(f"Nuove soglie da notificare: {len(newly_hit)} | All-ready: {trigger_all}")
        return

    if args.test_tg:
        msg = format_message(statuses, newly_hit, False, now_s, test_prefix=True)
        st = send_tg(msg)
        print("Test Telegram inviato, HTTP status:", st)
        return

    if not newly_hit and not trigger_all:
        return

    msg = format_message(statuses, newly_hit, trigger_all, now_s, test_prefix=False)
    send_tg(msg)

    for t, _ in newly_hit:
        sent[t["key"]] = t["target"]
    state["sent"] = sent
    if trigger_all:
        state["all_sent_sig"] = all_sig
    save_state(state)


if __name__ == "__main__":
    main()
