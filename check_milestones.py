#!/usr/bin/env python3
import argparse
import datetime
import html
import json
import os
import sqlite3
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

BASE_DIR = "/home/azureuser/memecoin_bot"
STATE_FILE = os.path.join(BASE_DIR, "milestone_state.json")
NL = chr(10)
ROME_TZ = ZoneInfo("Europe/Rome")

# Canonical cohort v4 start timestamps (single source of truth; Sn0wiper imported from sys_commands)
WAVE2_V4_COHORT_TS = 1798492994  # 2026-12-28 21:23:14 UTC (deploy 7eb9869: Wave2 v4 + W_VERITAS_V3)
VERITAS_V3_COHORT_TS = WAVE2_V4_COHORT_TS
try:
    from sys_commands import SNOW_CHANNEL_V3_CUTOVER_TS as SNOW_V4_COHORT_TS
except Exception:
    SNOW_V4_COHORT_TS = 1798381121  # 2026-12-27 14:18:41 UTC (Sn0wiper PRO S 3.0)

# Data Gate v2 cutoff (2026-12-29T07:16:47Z): prefix without trailing 'Z' matches both '...Z' and '...+00:00'
DATA_V2_CUTOFF_ISO = "2026-12-29T07:16:47"
DATA_V2_CUTOFF_LABEL = "2026-12-29T07:16:47Z"
GECKO_EXCLUDED_SOURCES = ("gecko_fallback_pumpswap", "gecko_fallback_polluted")
W1_WAKE_TARGET = 15

# Soglie target Coorte v4 -> v5 / Gate Real (16 wallet attivi + 3 contatori telemetria collector v2)
TARGETS = [
    # --- GATE REAL (shadow_*) ---
    {"key": "B5_REAL", "group": "real", "icon": "🧪", "name": "Breakout Clean No-AM (Real)", "db": "wave2_b5_real.db", "wallet": None, "target": 20, "since_ts": WAVE2_V4_COHORT_TS, "unit": "t"},
    {"key": "K2_REAL", "group": "real", "icon": "🛰️", "name": "Combo DP+Boost (Real)", "db": "wave2_k2_real.db", "wallet": None, "target": 25, "since_ts": WAVE2_V4_COHORT_TS, "unit": "t"},
    # --- ALPHA v4 ---
    {"key": "W_VERITAS_V3", "group": "alpha", "icon": "🟣", "name": "Veritas v3", "db": "alpha_paper.db", "wallet": "W_VERITAS_V3", "target": 15, "since_ts": VERITAS_V3_COHORT_TS, "unit": "t"},
    {"key": "W_SNOW_S70_25", "group": "alpha", "icon": "🎯", "name": "Sn0wiper S70 Imp<=2.5%", "db": "alpha_paper.db", "wallet": "W_SNOW_S70_25", "target": 30, "since_ts": SNOW_V4_COHORT_TS, "unit": "t"},
    {"key": "W_SNOW_S70_GH25_VL2", "group": "alpha", "icon": "❄️", "name": "Sn0wiper S70 GH>=25 VL<2", "db": "alpha_paper.db", "wallet": "W_SNOW_S70_GH25_VL2", "target": 25, "since_ts": SNOW_V4_COHORT_TS, "unit": "t"},
    {"key": "W_SNOW_T18_CONF", "group": "alpha", "icon": "🔗", "name": "Sn0wiper T18 CONF", "db": "alpha_paper.db", "wallet": "W_SNOW_T18_CONF", "target": 20, "since_ts": SNOW_V4_COHORT_TS, "unit": "t"},
    # --- WAVE2 v4 ---
    {"key": "B1", "group": "wave2", "icon": "💎", "name": "Breakout Baseline", "db": "wave2_w1.db", "wallet": None, "target": 30, "since_ts": WAVE2_V4_COHORT_TS, "unit": "t"},
    {"key": "B2", "group": "wave2", "icon": "🛡️", "name": "Breakout Clean (age<=8.5m)", "db": "wave2_w2.db", "wallet": None, "target": 25, "since_ts": WAVE2_V4_COHORT_TS, "unit": "t"},
    {"key": "B5", "group": "wave2", "icon": "🦉", "name": "Breakout Clean No-AM", "db": "wave2_b5.db", "wallet": None, "target": 25, "since_ts": WAVE2_V4_COHORT_TS, "unit": "t"},
    {"key": "B6", "group": "wave2", "icon": "⚖️", "name": "Breakout Clean VarSize", "db": "wave2_b6.db", "wallet": None, "target": 25, "since_ts": WAVE2_V4_COHORT_TS, "unit": "t"},
    {"key": "K1", "group": "wave2", "icon": "🚀", "name": "Boost Young", "db": "wave2_k1.db", "wallet": None, "target": 15, "since_ts": WAVE2_V4_COHORT_TS, "unit": "t"},
    {"key": "K2", "group": "wave2", "icon": "💥", "name": "Combo DP+Boost", "db": "wave2_k2.db", "wallet": None, "target": 30, "since_ts": WAVE2_V4_COHORT_TS, "unit": "t"},
    {"key": "K2_CURVE120", "group": "wave2", "icon": "🧭", "name": "Combo Curve 120s", "db": "wave2_k2_curve120.db", "wallet": None, "target": 20, "since_ts": WAVE2_V4_COHORT_TS, "unit": "t"},
    {"key": "F2", "group": "wave2", "icon": "🎯", "name": "Frenzy Baseline", "db": "wave2_w4.db", "wallet": None, "target": 15, "since_ts": WAVE2_V4_COHORT_TS, "unit": "t"},
    {"key": "F2_V4", "group": "wave2", "icon": "🔱", "name": "Frenzy v4 (no MB75)", "db": "wave2_f2_v4.db", "wallet": None, "target": 15, "since_ts": WAVE2_V4_COHORT_TS, "unit": "t"},
    {"key": "W1_WAKE", "group": "wave2", "icon": "🌅", "name": "Wake-Up 06-12 CET", "db": "wave2_w1_wake.db", "wallet": None, "target": W1_WAKE_TARGET, "since_ts": WAVE2_V4_COHORT_TS, "unit": "t"},
    # --- DATA GATE v2 (memecoins.db) ---
    {"key": "tokens_v2 (grad)", "group": "data", "icon": "🪙", "name": "pumpfun_grad v2", "db": "memecoins.db", "wallet": None, "metric": "tokens_v2_grad", "target": 100, "since_iso": DATA_V2_CUTOFF_ISO, "unit": ""},
    {"key": "holder_cp_3600s", "group": "data", "icon": "👥", "name": "holder_checkpoints +1h", "db": "memecoins.db", "wallet": None, "metric": "holder_cp_3600s", "target": 100, "since_iso": DATA_V2_CUTOFF_ISO, "unit": ""},
    {"key": "microstruct", "group": "data", "icon": "🔬", "name": "token_microstructure", "db": "memecoins.db", "wallet": None, "metric": "microstruct", "target": 50, "since_iso": DATA_V2_CUTOFF_ISO, "unit": ""},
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


def _open_ro(db_path: str) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    con.execute("PRAGMA query_only = ON;")
    return con


def count_closed(db_name, wallet_key=None, since_ts=None):
    """Closed trades of a target (optionally filtered to entry_ts >= since_ts); 0 on unreadable DB."""
    db_path = os.path.join(BASE_DIR, db_name)
    if not os.path.exists(db_path):
        return 0
    try:
        return _count_closed(db_path, wallet_key, since_ts)
    except sqlite3.Error as exc:
        print(f"[MILESTONE] {db_name} non leggibile: {exc}")
        return 0


def _count_closed(db_path, wallet_key, since_ts=None):
    con = _open_ro(db_path)
    try:
        tbls = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        tbl = "positions" if "positions" in tbls else next((t for t in tbls if "pos" in t.lower()), None)
        if tbl is None:
            return 0
        cols = [r[1] for r in con.execute(f"PRAGMA table_info({tbl})").fetchall()]
        cl = {c.lower(): c for c in cols}
        c_st = next((cl[k] for k in ("status", "state") if k in cl), None)
        if c_st is None:
            return 0
        where = [f"UPPER(COALESCE({c_st},''))='CLOSED'"]
        params = []
        if wallet_key is not None:
            c_w = next((cl[k] for k in ("wallet", "wallet_id", "strategy") if k in cl), None)
            if c_w is None:
                return 0
            where.append(f"{c_w}=?")
            params.append(wallet_key)
        if since_ts is not None:
            c_ts = next((cl[k] for k in ("entry_ts", "ts", "created_ts") if k in cl), None)
            if c_ts is not None:
                where.append(f"COALESCE({c_ts}, 0) >= ?")
                params.append(float(since_ts))
        row = con.execute(
            f"SELECT COUNT(*) FROM {tbl} WHERE {' AND '.join(where)}",
            tuple(params),
        ).fetchone()
        return int(row[0] if row else 0)
    finally:
        con.close()


def count_data_metric(db_name, metric, since_iso=DATA_V2_CUTOFF_ISO):
    """Read-only collector v2 telemetry counts from memecoins.db (excluding gecko_fallback_*)."""
    db_path = os.path.join(BASE_DIR, db_name)
    if not os.path.exists(db_path):
        return 0
    cutoff = str(since_iso or DATA_V2_CUTOFF_ISO).rstrip("Z")
    try:
        con = _open_ro(db_path)
    except sqlite3.Error as exc:
        print(f"[MILESTONE] {db_name} non leggibile: {exc}")
        return 0
    try:
        tbls = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if metric == "tokens_v2_grad":
            if "tokens" not in tbls:
                return 0
            cols = {r[1] for r in con.execute("PRAGMA table_info(tokens)").fetchall()}
            if not {"source", "first_seen_utc"}.issubset(cols):
                return 0
            ph = ",".join("?" for _ in GECKO_EXCLUDED_SOURCES)
            row = con.execute(
                f"SELECT COUNT(*) FROM tokens WHERE source = 'pumpfun_grad' "
                f"AND source NOT IN ({ph}) AND first_seen_utc >= ?",
                (*GECKO_EXCLUDED_SOURCES, cutoff),
            ).fetchone()
            return int(row[0] if row else 0)
        if metric == "holder_cp_3600s":
            if "holder_checkpoints" not in tbls:
                return 0
            cols = {r[1] for r in con.execute("PRAGMA table_info(holder_checkpoints)").fetchall()}
            if not {"checkpoint_sec", "sampled_at_utc"}.issubset(cols):
                return 0
            row = con.execute(
                "SELECT COUNT(*) FROM holder_checkpoints WHERE checkpoint_sec = 3600 AND sampled_at_utc >= ?",
                (cutoff,),
            ).fetchone()
            return int(row[0] if row else 0)
        if metric == "microstruct":
            if "token_microstructure" not in tbls:
                return 0
            cols = {r[1] for r in con.execute("PRAGMA table_info(token_microstructure)").fetchall()}
            if "sampled_at_utc" not in cols:
                return 0
            row = con.execute(
                "SELECT COUNT(*) FROM token_microstructure WHERE sampled_at_utc >= ?",
                (cutoff,),
            ).fetchone()
            return int(row[0] if row else 0)
        return 0
    except sqlite3.Error as exc:
        print(f"[MILESTONE] {db_name} ({metric}) errore: {exc}")
        return 0
    finally:
        con.close()


def count_target(t):
    metric = t.get("metric")
    if metric:
        return count_data_metric(t["db"], metric, t.get("since_iso", DATA_V2_CUTOFF_ISO))
    return count_closed(t["db"], t.get("wallet"), t.get("since_ts"))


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
    head = "🧪 <b>[TEST]</b> 🎯 <b>TARGET ANALISI</b> [📊 v4 → v5]" if test_prefix else "🎯 <b>TARGET ANALISI</b> [📊 v4 → v5]"
    lines = [head, ""]

    if newly_hit:
        lines.append("🔔 <b>Appena raggiunto:</b>")
        for t, n in newly_hit:
            k = html.escape(str(t["key"]))
            nm = html.escape(str(t["name"]))
            u = t.get("unit", "t")
            lines.append(f"✅ {t['icon']} <b>{k}</b> · <b>{n}/{t['target']}{u}</b> | {nm}")
        lines.append("")

    real = [x for x in statuses if x[0].get("group") == "real"]
    alpha = [x for x in statuses if x[0].get("group") == "alpha"]
    wave2 = [x for x in statuses if x[0].get("group") == "wave2"]
    data = [x for x in statuses if x[0].get("group") == "data"]

    def _add_section(title, items):
        if not items:
            return
        lines.append(title)
        for t, n, hit in items:
            st_ic = "✅" if hit else "⏳"
            k = html.escape(str(t["key"]))
            nm = html.escape(str(t["name"]))
            u = t.get("unit", "t")
            lines.append(f"{st_ic} {t['icon']} <b>{k}</b> · {n}/{t['target']}{u} | {nm}")
        lines.append("")

    _add_section("🚦 <b>Gate Real (shadow_*):</b>", real)
    _add_section("🔥 <b>Alpha v4:</b>", alpha)
    _add_section("🌊 <b>Wave2 v4:</b>", wave2)
    _add_section("🛰️ <b>Data Gate v2:</b>", data)

    real_ready = sum(1 for _, _, hit in real if hit)
    alpha_ready = sum(1 for _, _, hit in alpha if hit)
    wave2_ready = sum(1 for _, _, hit in wave2 if hit)
    data_ready = sum(1 for _, _, hit in data if hit)
    tot_ready = sum(1 for _, _, hit in statuses if hit)

    if trigger_all or (statuses and tot_ready == len(statuses)):
        lines.append(f"🚀 <b>Tutti i target raggiunti ({tot_ready}/{len(statuses)}): pronto per review v5!</b>")
    elif real and data and real_ready == len(real) and data_ready == len(data):
        lines.append("✅ <b>Gate Real &amp; Data v2 pronti per review v5!</b>")

    lines.append(
        f"🚦 Real: <b>{real_ready}/{len(real)}</b> | "
        f"🔥 Alpha: <b>{alpha_ready}/{len(alpha)}</b> | "
        f"🌊 Wave2: <b>{wave2_ready}/{len(wave2)}</b> | "
        f"🛰️ Data: <b>{data_ready}/{len(data)}</b> | "
        f"📌 Tot: <b>{tot_ready}/{len(statuses)}</b> | 🕒 {now_s}"
    )
    return NL.join(lines)


def build_target_message():
    statuses = []
    all_hit = True
    for t in TARGETS:
        n = count_target(t)
        hit = n >= t["target"]
        if not hit:
            all_hit = False
        statuses.append((t, n, hit))
    now_s = datetime.datetime.now(ROME_TZ).strftime("%d/%m %H:%M")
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
        n = count_target(t)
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
    now_s = datetime.datetime.now(ROME_TZ).strftime("%d/%m %H:%M")

    if args.dry_run:
        print(f"== MILESTONE CHECK DRY-RUN ({now_s}) ==")
        for t, n, hit in statuses:
            mark = "OK" if hit else ".."
            u = t.get("unit", "t")
            print(f"  [{mark}] {t['key']:<20} {n:3d}/{t['target']:<3d}{u:<1s} ({t['name']})")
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
