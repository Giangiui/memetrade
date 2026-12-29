import glob
import html
import json
import os
import shutil
import sqlite3
import statistics
import subprocess
import time
from datetime import datetime, timezone

from wallets_config import WALLETS

BASE_DIR = "/home/azureuser/memecoin_bot"
ALPHA_PAPER_DB = os.path.join(BASE_DIR, "alpha_paper.db")
ALPHA_CALLS_DB = os.path.join(BASE_DIR, "alpha_calls.db")
NL = chr(10)

SERVICES = [
    ("collector", "memecoin-collector.service"),
    ("wave2", "wave2-trader.service"),
    ("telegram", "paper-telegram.service"),
    ("ticks", "paper-tick-logger.service"),
    ("market", "market-context.service"),
    ("alpha", "alpha-listener.service"),
    ("apaper", "alpha-paper.service"),
]
SERVICE_MAP = dict(SERVICES)

DB_MAP = {
    "meme": os.path.join(BASE_DIR, "memecoins.db"),
    "ticks": os.path.join(BASE_DIR, "wave2_ticks.db"),
    "alpha": os.path.join(BASE_DIR, "alpha_calls.db"),
    "apaper": os.path.join(BASE_DIR, "alpha_paper.db"),
    "w1": os.path.join(BASE_DIR, "wave2_w1.db"),
    "w2": os.path.join(BASE_DIR, "wave2_w2.db"),
    "w3": os.path.join(BASE_DIR, "wave2_w3.db"),
    "w4": os.path.join(BASE_DIR, "wave2_w4.db"),
    "w5": os.path.join(BASE_DIR, "wave2_w5.db"),
    "w6": os.path.join(BASE_DIR, "wave2_w6.db"),
    "w7": os.path.join(BASE_DIR, "wave2_w7.db"),
    "w8": os.path.join(BASE_DIR, "wave2_w8.db"),
    "b1": os.path.join(BASE_DIR, "wave2_w1.db"),
    "b2": os.path.join(BASE_DIR, "wave2_w2.db"),
    "b3": os.path.join(BASE_DIR, "wave2_b3.db"),
    "c1": os.path.join(BASE_DIR, "wave2_c1.db"),
    "k1": os.path.join(BASE_DIR, "wave2_k1.db"),
    "b4": os.path.join(BASE_DIR, "wave2_b4.db"),
    "b5": os.path.join(BASE_DIR, "wave2_b5.db"),
    "k2": os.path.join(BASE_DIR, "wave2_k2.db"),
    "f1": os.path.join(BASE_DIR, "wave2_w3.db"),
    "f2": os.path.join(BASE_DIR, "wave2_w4.db"),
    "f3": os.path.join(BASE_DIR, "wave2_w7.db"),
    "f4": os.path.join(BASE_DIR, "wave2_w8.db"),
    "lat": os.path.join(BASE_DIR, "wave2_latency.db"),
}
# Every wallet key (b1..b6, c1, k1, k2, f1..f6) is an alias of its wallet DB.
DB_MAP.update({w["key"].lower(): w["db"] for w in WALLETS})

# /sql runs user SQL: allow only reads. Introspection PRAGMAs take a table/index name;
# value PRAGMAs are reads only without an argument (journal_mode = DELETE would be a write).
_SQL_NAME_PRAGMAS = frozenset((
    "table_info", "table_xinfo", "table_list", "index_list", "index_info", "index_xinfo",
    "foreign_key_list", "database_list",
))
_SQL_VALUE_PRAGMAS = frozenset((
    "page_count", "page_size", "freelist_count", "journal_mode", "user_version", "compile_options",
))
_SQL_OK_ACTIONS = frozenset((
    sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION,
    getattr(sqlite3, "SQLITE_RECURSIVE", 33),
))


def _sql_read_only_authorizer(action, arg1, arg2, _db, _src):
    if action in _SQL_OK_ACTIONS:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA:
        name = (arg1 or "").lower()
        if name in _SQL_NAME_PRAGMAS or (name in _SQL_VALUE_PRAGMAS and arg2 is None):
            return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _fmt_bytes(n: int) -> str:
    val = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0 or unit == "GB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{n} B"


def _parse_ts(val):
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val) if val > 1e9 else None
    s = str(val).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _fmt_age(ts) -> str:
    if ts is None:
        return "n/d"
    diff = max(0.0, datetime.now(timezone.utc).timestamp() - ts)
    if diff < 120:
        return f"{int(diff)}s fa"
    if diff < 7200:
        return f"{int(diff // 60)}m fa"
    return f"{diff / 3600.0:.1f}h fa"


def build_disk_message() -> str:
    usage = shutil.disk_usage("/")
    pct = (usage.used / usage.total * 100.0) if usage.total else 0.0
    lines = [
        "<b>💾 SPAZIO DISCO &amp; DATABASE</b>",
        f"Disco /: <b>{_fmt_bytes(usage.used)}</b> / {_fmt_bytes(usage.total)} ({pct:.1f}%) — Liberi: <b>{_fmt_bytes(usage.free)}</b>",
        "",
        "<b>File DB (inclusi -wal):</b>",
    ]
    total_db = 0
    paths = sorted(glob.glob(os.path.join(BASE_DIR, "*.db*")))
    for p in paths:
        bn = os.path.basename(p)
        if bn.endswith("-shm") or ".bak" in bn or not (bn.endswith(".db") or bn.endswith(".db-wal")):
            continue
        try:
            sz = os.path.getsize(p)
        except OSError:
            continue
        total_db += sz
        lines.append(f"• <code>{html.escape(os.path.basename(p))}</code>: {_fmt_bytes(sz)}")
    lines.append("")
    lines.append(f"Totale DB: <b>{_fmt_bytes(total_db)}</b>")
    return NL.join(lines)


def build_status_message() -> str:
    lines = ["<b>🖥️ STATO SERVIZI &amp; VM</b>"]
    for short, unit in SERVICES:
        try:
            r = subprocess.run(
                ["systemctl", "is-active", unit],
                capture_output=True, text=True, timeout=3
            )
            st = (r.stdout or r.stderr or "unknown").strip()
        except Exception:
            st = "error"
        icon = "🟢" if st == "active" else ("⚪" if st == "inactive" else "🔴")
        lines.append(f"{icon} <b>{short}</b> (<code>{unit}</code>): {html.escape(st)}")

    try:
        with open("/proc/uptime", "r", encoding="utf-8") as f:
            up_s = float(f.read().split()[0])
        days = int(up_s // 86400)
        hrs = int((up_s % 86400) // 3600)
        mins = int((up_s % 3600) // 60)
        lines.append("")
        lines.append(f"⏱️ Uptime VM: <b>{days}g {hrs}h {mins}m</b>")
    except Exception:
        pass

    try:
        mem = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for row in f:
                parts = row.split()
                if len(parts) >= 2:
                    mem[parts[0].rstrip(":")] = int(parts[1]) * 1024
        if "MemTotal" in mem and "MemAvailable" in mem:
            used = mem["MemTotal"] - mem["MemAvailable"]
            pct = used / mem["MemTotal"] * 100.0
            lines.append(f"🧠 RAM: <b>{_fmt_bytes(used)}</b> / {_fmt_bytes(mem['MemTotal'])} ({pct:.0f}%)")
    except Exception:
        pass

    return NL.join(lines)


def build_health_message() -> str:
    lines = ["<b>🩺 HEALTH CHECK DATABASE</b>"]
    mdb = os.path.join(BASE_DIR, "memecoins.db")
    try:
        conn = sqlite3.connect(f"file:{mdb}?mode=ro", uri=True, timeout=3)
        n_tok = conn.execute("SELECT COUNT(*) FROM tokens").fetchone()[0]
        last_snap = conn.execute("SELECT MAX(collected_at_utc) FROM snapshots").fetchone()[0]
        n_snap = conn.execute("SELECT COALESCE(MAX(id), 0) FROM snapshots").fetchone()[0]  # append-only
        conn.close()
        ts = _parse_ts(last_snap)
        lines.append(f"• <b>memecoins.db</b>: {n_tok} token | {n_snap} snapshot | ultimo: <b>{_fmt_age(ts)}</b>")
    except Exception as exc:
        lines.append(f"• <b>memecoins.db</b>: errore ({html.escape(str(exc))})")

    tdb = os.path.join(BASE_DIR, "wave2_ticks.db")
    try:
        conn = sqlite3.connect(f"file:{tdb}?mode=ro", uri=True, timeout=3)
        row = conn.execute("SELECT id, ts_sec FROM ticks ORDER BY id DESC LIMIT 1").fetchone()  # append-only
        n_rows, last_t = (int(row[0]), row[1]) if row else (0, None)
        lines.append(f"• <b>wave2_ticks.db</b>: {n_rows} tick | ultimo: <b>{_fmt_age(_parse_ts(last_t)) if last_t else 'n/d'}</b>")
        conn.close()
    except Exception as exc:
        lines.append(f"• <b>wave2_ticks.db</b>: errore ({html.escape(str(exc))})")

    adb = os.path.join(BASE_DIR, "alpha_calls.db")
    if os.path.exists(adb):
        try:
            conn = sqlite3.connect(f"file:{adb}?mode=ro", uri=True, timeout=3)
            n_calls, last_call = conn.execute("SELECT COUNT(*), MAX(call_ts) FROM calls").fetchone()
            n_trk = conn.execute("SELECT COUNT(*) FROM calls WHERE status='TRACKING'").fetchone()[0]
            conn.close()
            lines.append(f"• <b>alpha_calls.db</b>: {n_calls} call ({n_trk} track) | ultima: <b>{_fmt_age(_parse_ts(last_call))}</b>")
        except Exception as exc:
            lines.append(f"• <b>alpha_calls.db</b>: errore ({html.escape(str(exc))})")

    jdb = "/dev/shm/jup_cache.db"
    if os.path.exists(jdb):
        try:
            import time as _t
            now_j = _t.time()
            conn = sqlite3.connect(f"file:{jdb}?mode=ro", uri=True, timeout=2)
            parts = []
            tot_429_1h = 0
            for lbl, sec in (("15m", 900), ("1h", 3600)):
                rows = dict(
                    conn.execute(
                        "SELECT event, COUNT(*) FROM quote_metrics WHERE ts >= ? GROUP BY event",
                        (now_j - sec,),
                    ).fetchall()
                )
                hits = rows.get("hit", 0) + rows.get("hit_scaled", 0)
                api_c = rows.get("miss", 0) + rows.get("bypass", 0)
                tot = hits + api_c
                hr = (100.0 * hits / tot) if tot else 0.0
                rpm = api_c / (sec / 60.0)
                if lbl == "1h":
                    tot_429_1h = rows.get("err_429", 0)
                parts.append(f"{lbl}: <b>{rpm:.1f}/60</b> req/m (HR {hr:.0f}%)")
            conn.close()
            em_429 = "🔴" if tot_429_1h > 0 else "🟢"
            lines.append(f"• <b>Jupiter Cache</b>: {' | '.join(parts)} | 429(1h): {em_429} <b>{tot_429_1h}</b>")
        except Exception as exc:
            lines.append(f"• <b>Jupiter Cache</b>: errore ({html.escape(str(exc))})")
    else:
        lines.append("• <b>Jupiter Cache</b>: non ancora inizializzata")

    return NL.join(lines)


def _escaped_fit(text: str, limit: int, keep_tail: bool) -> tuple[str, bool]:
    """html.escape(text) trimmed at line boundaries so the escaped result is at most limit chars.

    Returns (escaped_text, trimmed). Escaping happens before measuring, so entities are never cut."""
    lines = text.splitlines()
    seq = list(reversed(lines)) if keep_tail else lines
    out: list[str] = []
    size = 0
    for ln in seq:
        esc = html.escape(ln)
        if size + len(esc) + 1 > limit:
            if not out:  # one huge line: keep what fits of it (raw slice, then escape)
                part = ln[-(limit // 6):] if keep_tail else ln[: limit // 6]
                out.append(html.escape(part))
            break
        out.append(esc)
        size += len(esc) + 1
    trimmed = len(out) < len(lines)
    if keep_tail:
        out.reverse()
    return NL.join(out), trimmed


def _read_tail_lines(path: str, max_bytes: int = 512 * 1024) -> list[str]:
    """Lines of the last max_bytes of a file (log files can be large)."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - max_bytes))
        data = f.read()
    lines = data.decode("utf-8", errors="replace").splitlines()
    return lines[1:] if size > max_bytes and lines else lines


LOG_FILE_MAP = {
    "telegram": os.path.join(BASE_DIR, "telegram_bot.log"),
    "alpha": os.path.join(BASE_DIR, "alpha_listener.log"),
    "wave2": os.path.join(BASE_DIR, "wave2_trader.log"),
}


def _tail_wave2_scan(limit: int = 8) -> str:
    lp = "/home/azureuser/memecoin_bot/wave2_trader.log"
    try:
        lines = [ln.rstrip() for ln in _read_tail_lines(lp) if "[WAVE2_SCAN" in ln]
        if not lines:
            return "Nessuna riga [WAVE2_SCAN] trovata in wave2_trader.log"
        return NL.join(lines[-limit:])
    except Exception as exc:
        return f"Errore lettura WAVE2_SCAN: {exc}"


def build_logs_message(arg: str = "") -> str:
    key = (arg or "").strip().lower()
    if key == "wave2scan":
        scan, _ = _escaped_fit(_tail_wave2_scan(8), 3400, keep_tail=True)
        return f"📜 LOG wave2_trader.log (WAVE2_SCAN){NL}<pre>{scan}</pre>"

    if key not in SERVICE_MAP and key not in LOG_FILE_MAP:
        allowed = ", ".join(f"<code>{k}</code>" for k, _ in SERVICES) + ", <code>wave2scan</code>"
        return f"Uso: <code>/logs servizio</code>{NL}Servizi validi: {allowed}"
    elif key in LOG_FILE_MAP:
        fpath = LOG_FILE_MAP[key]
        src_label = os.path.basename(fpath)
        try:
            out = NL.join(_read_tail_lines(fpath)[-25:]).strip() or "(file vuoto)"
        except Exception as exc:
            out = f"Errore lettura {src_label}: {exc}"
    else:
        unit = SERVICE_MAP[key]
        src_label = unit
        try:
            r = subprocess.run(
                ["journalctl", "-u", unit, "-n", "25", "--no-pager", "-o", "short"],
                capture_output=True, text=True, timeout=5
            )
            out = (r.stdout or r.stderr or "(nessun log)").strip()
        except Exception as exc:
            out = f"Errore lettura log: {exc}"

    out_esc, _ = _escaped_fit(out, 3400, keep_tail=True)
    return f"<b>📜 LOG {html.escape(key)}</b> (<code>{html.escape(src_label)}</code>){NL}<pre>{out_esc}</pre>"


def _open_ro_db(db_key: str, timeout_s: float = 5.0):
    path = DB_MAP[db_key]
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3)
    conn.execute("PRAGMA query_only = ON")
    deadline = time.monotonic() + timeout_s
    conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10000)
    return conn


def build_schema_message(arg: str = "") -> str:
    parts = (arg or "").strip().split()
    if not parts or parts[0].lower() not in DB_MAP:
        allowed = ", ".join(f"<code>{k}</code>" for k in DB_MAP)
        return f"Uso: <code>/schema db [tabella]</code>{NL}DB validi: {allowed}"

    db_key = parts[0].lower()
    req_tbl = parts[1].strip() if len(parts) > 1 else None

    try:
        conn = _open_ro_db(db_key, timeout_s=4.0)
        tbls = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()]
        if req_tbl:
            if req_tbl not in tbls:
                conn.close()
                return f"Tabella <code>{html.escape(req_tbl)}</code> non trovata in <b>{db_key}</b>.{NL}Tabelle: {html.escape(', '.join(tbls))}"
            tbls = [req_tbl]

        lines = [f"<b>🗂️ SCHEMA {db_key.upper()}</b> (<code>{os.path.basename(DB_MAP[db_key])}</code>)"]
        size = len(lines[0])
        for t in tbls:
            cols = conn.execute(f"PRAGMA table_info({t})").fetchall()
            col_list = ", ".join(f"{c[1]} ({c[2] or 'ANY'})" for c in cols)
            block = f"{NL}<b>{html.escape(t)}</b>:{NL}<code>{html.escape(col_list)}</code>"
            if size + len(block) > 3800:
                lines.append(f"{NL}… <i>altre tabelle omesse: usa /schema {html.escape(db_key)} &lt;tabella&gt;</i>")
                break
            lines.append(block)
            size += len(block) + 1
        conn.close()
        return NL.join(lines)
    except Exception as exc:
        return f"Errore /schema: <code>{html.escape(str(exc))}</code>"


def build_sql_message(arg: str = "") -> str:
    parts = (arg or "").strip().split(None, 1)
    if len(parts) < 2 or parts[0].lower() not in DB_MAP:
        allowed = ", ".join(f"<code>{k}</code>" for k in DB_MAP)
        ex = "/sql apaper SELECT wallet, COUNT(*), ROUND(SUM(pnl_eur),2) FROM positions WHERE status='CLOSED' GROUP BY wallet"
        return (
            f"Uso: <code>/sql db SELECT ...</code>{NL}"
            f"DB validi: {allowed}{NL}"
            f"Esempio:{NL}<code>{html.escape(ex)}</code>"
        )

    db_key = parts[0].lower()
    q_raw = parts[1].replace("\u2018", "'").replace("\u2019", "'").replace("\u201c", '"').replace("\u201d", '"')
    query = q_raw.strip().rstrip(";").strip()
    if ";" in query:
        return "⛔ Bloccato: consentita una sola query per volta (niente punto e virgola multipli)."

    first_kw = query.split(None, 1)[0].lower() if query else ""
    if first_kw not in ("select", "with", "pragma", "explain"):
        return "⛔ Bloccato: consentite solo query in lettura (SELECT, WITH, PRAGMA)."

    t0 = time.monotonic()
    try:
        conn = _open_ro_db(db_key, timeout_s=5.0)
        conn.set_authorizer(_sql_read_only_authorizer)
        cur = conn.execute(query)
        cols = [d[0] for d in cur.description] if cur.description else []
        rows = cur.fetchmany(26)
        conn.close()
    except sqlite3.OperationalError as exc:
        msg = str(exc)
        if "interrupted" in msg.lower():
            return "⏱️ Query interrotta: superato il timeout di 5s (aggiungi un LIMIT o filtra meglio)."
        return f"❌ Errore SQL: <code>{html.escape(msg)}</code>"
    except Exception as exc:
        return f"❌ Errore SQL: <code>{html.escape(str(exc))}</code>"

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    truncated = len(rows) > 25
    rows = rows[:25]

    if not rows:
        return f"<b>🔍 SQL {db_key.upper()}</b> ({elapsed_ms}ms){NL}Nessun risultato."

    def fmt_cell(v):
        if v is None:
            return "-"
        if isinstance(v, float):
            return f"{v:.4g}"
        s = str(v).replace(NL, " ")
        return s[:22] + ".." if len(s) > 24 else s

    str_rows = [[fmt_cell(v) for v in r] for r in rows]
    widths = [len(c) for c in cols]
    for r in str_rows:
        for i, cell in enumerate(r):
            if i < len(widths) and len(cell) > widths[i]:
                widths[i] = len(cell)

    table_lines = [
        " | ".join(cols[i].ljust(widths[i]) for i in range(len(cols))),
        "-+-".join("-" * widths[i] for i in range(len(cols))),
    ]
    for r in str_rows:
        table_lines.append(" | ".join(r[i].ljust(widths[i]) for i in range(len(cols))))

    table_esc, trimmed = _escaped_fit(NL.join(table_lines), 3300, keep_tail=False)
    if trimmed:
        table_esc += NL + "... (troncato per limite Telegram)"
    elif truncated:
        table_esc += NL + "... (mostrate prime 25 righe)"

    return (
        f"<b>🔍 SQL {db_key.upper()}</b> ({len(rows)} righe, {elapsed_ms}ms){NL}"
        f"<pre>{table_esc}</pre>"
    )


def _alpha_now_hms() -> str:
    from datetime import datetime, timedelta, timezone
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Europe/Rome")
    except Exception:
        tz = timezone(timedelta(hours=1))
    return datetime.now(tz).strftime("%H:%M:%S")


SNOW_TP_REASONS = ("TP_2_5X", "TP1_TP2_5X", "TP2_TP2_5X")
VERITAS_TP_REASONS = ("TP_4X", "TP1_TP4X")
VERITAS_V3_HM_REASONS = ("TP1_HM_TRAIL_30", "TP1_HM_TIME_6H")


def _alpha_wallet_card(w_rows: list, label: str, tp_reason: str | tuple, tp_label: str, show_be: bool, target: int = 0) -> tuple[list[str], dict[int, float]]:
    op = [r for r in w_rows if r["status"] == "OPEN"]
    cl = [r for r in w_rows if r["status"] == "CLOSED"]
    n = len(cl)
    n_lbl = f"{n}/{target}t" if target > 0 else f"{n}t"
    closed_by_cid = {int(r["call_id"]): float(r["pnl_eur"] or 0.0) for r in cl if r["call_id"] is not None}
    if n == 0:
        return [
            f"<b>{label}</b> · {n_lbl} | <b>0.00€</b>",
            f"• 0 chiusi · {len(op)} open",
        ], closed_by_cid

    pnls = [float(r["pnl_eur"] or 0.0) for r in cl]
    tot = sum(pnls)
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    wr = (len(wins) / n) * 100.0
    gw, gl = sum(wins), abs(sum(losses))
    pf = f"{gw / gl:.2f}" if gl > 0 else ("∞" if gw > 0 else "0.00")
    tp_set = {tp_reason} if isinstance(tp_reason, str) else set(tp_reason)
    tp_n = sum(1 for r in cl if r["exit_reason"] in tp_set)
    be_n = sum(1 for r in cl if r["exit_reason"] == "BE_2X")
    avg_w = (gw / len(wins)) if wins else 0.0
    avg_l = (sum(losses) / len(losses)) if losses else 0.0
    op_s = f" · {len(op)} open" if op else ""
    be_s = f" · BE {be_n}" if show_be else ""
    ex_s = ""
    if n >= 6:
        ex2 = tot - sum(sorted(pnls, reverse=True)[:2])
        ex_s = f" · Ex2 <b>{ex2:+.2f}€</b>"
    return [
        f"<b>{label}</b> · {n_lbl} | <b>{tot:+.2f}€</b> ({len(wins)}🟢/{len(losses)}🔴){op_s}",
        f"• WR <b>{wr:.0f}%</b> · PF <b>{pf}</b> · {tp_label} <b>{tp_n}/{n}</b>{be_s}{ex_s} · Avg +{avg_w:.2f} / {avg_l:.2f}€",
    ], closed_by_cid

def build_alpha_top_message() -> str:
    db_path = ALPHA_CALLS_DB
    if not os.path.exists(db_path):
        return "🏆 <b>ALPHA ROOM — CLASSIFICA CALLER</b>" + NL + "Database non trovato (alpha_calls.db)."
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    conn.execute("PRAGMA query_only = ON")
    conn.row_factory = sqlite3.Row
    try:
        tot = conn.execute("SELECT COUNT(*) FROM calls WHERE LOWER(COALESCE(sender_username,'')) NOT IN ('sn0wiper', 'veritas')").fetchone()[0]
        if tot == 0:
            return "🏆 <b>ALPHA ROOM — CLASSIFICA CALLER</b>" + NL + "Nessuna call registrata finora."
        top_c = conn.execute("SELECT COUNT(*) FROM calls WHERE LOWER(COALESCE(sender_username,'')) NOT IN ('sn0wiper', 'veritas') AND is_top_caller=1").fetchone()[0]
        rows = conn.execute("""
            SELECT sender_username AS usr,
                   MAX(is_top_caller) AS is_top,
                   COUNT(*) AS n,
                   SUM(CASE WHEN peak_mult >= 2.0 THEN 1 ELSE 0 END) AS ge2,
                   AVG(peak_mult) AS avg_peak,
                   AVG(m30_mult) AS avg_30
            FROM calls WHERE LOWER(COALESCE(sender_username,'')) NOT IN ('sn0wiper', 'veritas')
            GROUP BY sender_username
            ORDER BY n DESC, avg_peak DESC
            LIMIT 15
        """).fetchall()
    finally:
        conn.close()

    def fmt_x(v):
        return "-" if v is None else f"{float(v):.2f}x"

    lines = [
        "🏆 <b>ALPHA ROOM — CLASSIFICA CALLER</b>",
        f"📊 Totale: <b>{tot}</b> call | 👑 Top: <b>{top_c}</b> | 👤 Altri: <b>{tot - top_c}</b>",
        "",
        "<pre>Caller       N  &gt;=2x  Peak   30m",
    ]
    for r in rows:
        star = "*" if r["is_top"] else " "
        name = (r["usr"] or "?")[:11]
        n = int(r["n"] or 0)
        pct = int(round(100.0 * (r["ge2"] or 0) / n)) if n else 0
        lines.append(f"{star}{html.escape(f'{name:<11}')} {n:>2}  {pct:>3}% {fmt_x(r['avg_peak']):>5} {fmt_x(r['avg_30']):>5}")
    lines.append("</pre>")
    lines.append("<i>* = Top Caller (tracking passivo Alpha Room · 0 wallet attivi)</i>")
    lines.append(f"🕒 <i>{_alpha_now_hms()}</i>")
    return NL.join(lines)


def build_alpha_message(arg: str = "") -> str:
    arg_clean = (arg or "").strip().lower()
    if arg_clean in ("top", "caller", "callers", "classifica"):
        return build_alpha_top_message()

    db_path = ALPHA_CALLS_DB
    if not os.path.exists(db_path):
        return "📡 <b>ALPHA ROOM — FEED PASSIVO</b>" + NL + "Database non trovato (alpha_calls.db)."

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    conn.execute("PRAGMA query_only = ON")
    conn.row_factory = sqlite3.Row
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(calls)").fetchall()}
        has_h2 = "h2_mult" in cols
        tot = conn.execute("SELECT COUNT(*) FROM calls WHERE LOWER(COALESCE(sender_username,'')) NOT IN ('sn0wiper', 'veritas')").fetchone()[0]
        if tot == 0:
            return "📡 <b>ALPHA ROOM — FEED PASSIVO</b>" + NL + "Nessuna call registrata finora (listener attivo)."

        tracking = conn.execute("SELECT COUNT(*) FROM calls WHERE LOWER(COALESCE(sender_username,'')) NOT IN ('sn0wiper', 'veritas') AND status='TRACKING'").fetchone()[0]
        ge2 = conn.execute("SELECT COUNT(*) FROM calls WHERE LOWER(COALESCE(sender_username,'')) NOT IN ('sn0wiper', 'veritas') AND peak_mult >= 2.0").fetchone()[0]
        ge5 = conn.execute("SELECT COUNT(*) FROM calls WHERE LOWER(COALESCE(sender_username,'')) NOT IN ('sn0wiper', 'veritas') AND peak_mult >= 5.0").fetchone()[0]

        limit = 6
        if arg_clean.isdigit():
            limit = max(1, min(15, int(arg_clean)))

        h2_sel = "h2_mult" if has_h2 else "NULL AS h2_mult"
        recent = conn.execute(f"""
            SELECT call_ts, sender_username, is_top_caller, mint, symbol, dex,
                   entry_jup_ok, entry_liq, m30_mult, {h2_sel}, peak_mult, last_mult
            FROM calls WHERE LOWER(COALESCE(sender_username,'')) NOT IN ('sn0wiper', 'veritas')
            ORDER BY id DESC
            LIMIT ?
        """, (limit,)).fetchall()

        top_rows = conn.execute("""
            SELECT sender_username AS usr,
                   COUNT(*) AS n,
                   AVG(peak_mult) AS avg_peak
            FROM calls WHERE LOWER(COALESCE(sender_username,'')) NOT IN ('sn0wiper', 'veritas') AND is_top_caller = 1
            GROUP BY sender_username
            ORDER BY n DESC, avg_peak DESC
            LIMIT 4
        """).fetchall()
    finally:
        conn.close()

    def fmt_x(v):
        return "-" if v is None else f"{float(v):.2f}x"

    def fmt_age_s(ts):
        diff = max(0, int(time.time() - float(ts)))
        if diff < 3600:
            return f"{diff // 60}m"
        if diff < 86400:
            return f"{diff // 3600}h{(diff % 3600) // 60:02d}m"
        return f"{diff // 86400}g{(diff % 86400) // 3600}h"

    pct2 = (100.0 * ge2 / tot) if tot else 0.0
    pct5 = (100.0 * ge5 / tot) if tot else 0.0
    lines = [
        "📡 <b>ALPHA ROOM — FEED PASSIVO</b>",
        "<i>Tracking passivo · 0 wallet attivi (attivi su /alpha, /snow, /veritas)</i>",
        f"📊 Call: <b>{tot}</b> ({tracking} attive) | ≥2x: <b>{ge2}</b> ({pct2:.0f}%) | ≥5x: <b>{ge5}</b> ({pct5:.0f}%)",
    ]
    if top_rows:
        top_str = " · ".join(f"{html.escape(r['usr'])} ({r['n']}c, {fmt_x(r['avg_peak'])})" for r in top_rows)
        lines.append(f"👑 Top: {top_str}")

    lines.append("")
    lines.append(f"<b>Ultime {len(recent)} call:</b>")
    for r in recent:
        star = "👑" if r["is_top_caller"] else "👤"
        sym = html.escape(r["symbol"] or r["mint"][:6])
        usr = html.escape((r["sender_username"] or "?")[:12])
        age = fmt_age_s(r["call_ts"])
        liq_k = (r["entry_liq"] or 0) / 1000.0
        jup = "💀" if liq_k < 1.0 else ("✅" if r["entry_jup_ok"] else "⚠️")
        mint_s = html.escape(str(r["mint"] or "")[:8])
        lines.append(f"{star} <b>{sym}</b> · {usr} ({age}) · Liq ${liq_k:.0f}k {jup}")
        lines.append(f"   Now <b>{fmt_x(r['last_mult'])}</b> · Peak <b>{fmt_x(r['peak_mult'])}</b> · 30m {fmt_x(r['m30_mult'])} · 2h {fmt_x(r['h2_mult'])} · <code>{mint_s}</code>")

    lines.append("")
    lines.append(f"🕒 <i>{_alpha_now_hms()}</i>")
    return NL.join(lines)


LAST_SEEN_FILE = os.path.join(BASE_DIR, "tg_last_seen.json")


def _get_and_update_last_seen(section: str, now_ts: float):
    data = {}
    try:
        if os.path.exists(LAST_SEEN_FILE):
            with open(LAST_SEEN_FILE, "r", encoding="utf-8") as fh:
                data = json.load(fh) or {}
    except Exception:
        data = {}
    prev = data.get(section)
    prev_ts = float(prev) if isinstance(prev, (int, float)) else None
    data[section] = now_ts
    try:
        tmp = LAST_SEEN_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, LAST_SEEN_FILE)
    except Exception:
        pass
    return prev_ts


def _fmt_elapsed(sec: float) -> str:
    s = max(0, int(sec))
    if s < 60:
        return f"{s}s fa"
    if s < 3600:
        return f"{s // 60}m fa"
    if s < 86400:
        return f"{s // 3600}h {(s % 3600) // 60:02d}m fa"
    return f"{s // 86400}g {(s % 86400) // 3600}h fa"


def _build_since_last_block(section: str, active_rows: list, tag_map: dict, has_exit_ts: bool, now_ts: float) -> list[str]:
    prev_ts = _get_and_update_last_seen(section, now_ts)
    if prev_ts is None:
        return ["🆕 <i>Prima apertura registrata: da ora mostro le novità.</i>"]
    since_s = _fmt_elapsed(now_ts - prev_ts)
    new_closed = []
    new_open = []
    for r in active_rows:
        ets = float(r["entry_ts"] or 0.0)
        if r["status"] == "CLOSED":
            xts = float(r["exit_ts"] or 0.0) if has_exit_ts else ets
            if xts > prev_ts:
                new_closed.append(r)
        elif r["status"] == "OPEN" and ets > prev_ts:
            new_open.append(r)
    if not new_closed and not new_open:
        return [f"🆕 <b>Dall'ultima apertura ({since_s}):</b> nessuna novità"]
    out = [f"🆕 <b>Dall'ultima apertura ({since_s})</b>"]
    parts = []
    if new_closed:
        c_pnl = sum(float(r["pnl_eur"] or 0.0) for r in new_closed)
        c_w = sum(1 for r in new_closed if float(r["pnl_eur"] or 0.0) > 0)
        c_l = len(new_closed) - c_w
        parts.append(f"Chiusi: <b>{len(new_closed)}</b> (<b>{c_pnl:+.2f}€</b> · {c_w}🟢/{c_l}🔴)")
    if new_open:
        parts.append(f"Nuovi open: <b>+{len(new_open)}</b>")
    out.append("• " + " | ".join(parts))
    for r in new_closed[:4]:
        tag = tag_map.get(r["wallet"], r["wallet"])
        sym = html.escape(r["symbol"] or r["mint"][:6])
        pnl = float(r["pnl_eur"] or 0.0)
        rsn = r["exit_reason"] or "?"
        ic = "🚀" if pnl > 0 else ("🛡️" if "TP1_" in rsn else "🔴")
        out.append(f"  {ic} [{tag}] <b>{sym}</b> [{rsn}] · <b>{pnl:+.2f}€</b>")
    if len(new_closed) > 4:
        out.append(f"  <i>... e altri {len(new_closed) - 4} chiusi</i>")
    return out


SNOW_CHANNEL_V3_CUTOVER_TS = int(datetime(2026, 12, 27, 14, 18, 41, tzinfo=timezone.utc).timestamp())  # 1798381121 (15:18:41 IT)
SNOW_CHANNEL_V3_MIN_MSG_ID = 3701
SNOW_CHANNEL_V3_MORNING_SHIFT_TS = int(datetime(2026, 12, 27, 6, 31, 52, tzinfo=timezone.utc).timestamp())  # 1798353112 (msg 3635)

SNOW_V3_WALLETS = frozenset((
    "W_SNOW_PRO", "W_SNOW_PRO25", "W_SNOW_T18", "W_SNOW_T18_SW", "W_SNOW_S70_20",
    "W_SNOW_S70_25", "W_SNOW_S70_GH25", "W_SNOW_S70_GH25_VL2", "W_SNOW_T18_GH25", "W_SNOW_T18_CONF",
))


def classify_snow_note(snow_note: str | None, raw_text: str | None = None) -> str:
    """Classify Sn0wiper passive note into still_quiet / watching / pullback / other."""
    txt = f"{snow_note or ''} {raw_text or ''}".lower()
    if "still quiet" in txt or "keeping an eye" in txt:
        return "still_quiet"
    if "interesting: watching" in txt or "watching" in txt:
        return "watching"
    if "pullback" in txt:
        return "pullback"
    return "other"


def _snow_post_cutover_stats(w_rows: list, cutover_ts: float = SNOW_CHANNEL_V3_CUTOVER_TS) -> dict:
    cl = [
        r for r in w_rows
        if r["status"] == "CLOSED" and float(r["entry_ts"] or 0.0) >= float(cutover_ts)
    ]
    n = len(cl)
    mints = {r["mint"] for r in cl if r["mint"]}
    n_uniq = len(mints)
    if n == 0:
        return {"n": 0, "n_uniq": 0, "pnl": 0.0, "wr": 0.0, "pf": "0.00", "ex2": 0.0, "tp": 0}
    pnls = [float(r["pnl_eur"] or 0.0) for r in cl]
    tot = sum(pnls)
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    wr = (len(wins) / n) * 100.0
    gw, gl = sum(wins), abs(sum(losses))
    pf = f"{gw / gl:.2f}" if gl > 0 else ("∞" if gw > 0 else "0.00")
    ex2 = tot - sum(sorted(pnls, reverse=True)[:2]) if n > 2 else 0.0
    tp_n = sum(1 for r in cl if r["exit_reason"] in SNOW_TP_REASONS)
    return {"n": n, "n_uniq": n_uniq, "pnl": tot, "wr": wr, "pf": pf, "ex2": ex2, "tp": tp_n}


def _snow_post_cutover_line(w_rows: list) -> str:
    st = _snow_post_cutover_stats(w_rows)
    if st["n"] == 0:
        return "  └ <i>Dal 27/12 15:18 IT (PRO S 3.0 · msg≥3701): 0 tok</i>"
    return (
        f"  └ Dal 27/12 15:18 IT (PRO S 3.0 · msg≥3701): <b>{st['n_uniq']}</b> tok | "
        f"<b>{st['pnl']:+.2f}€</b> · WR <b>{st['wr']:.0f}%</b> · PF <b>{st['pf']}</b> · "
        f"Ex2 <b>{st['ex2']:+.2f}€</b> · TP2.5x <b>{st['tp']}/{st['n']}</b>"
    )


def _build_snow_note_telemetry_lines(active_closed_rows: list, calls_db_path: str | None = None) -> list[str]:
    """Passive telemetry by snow_note (deduplicated per unique mint across active W_SNOW wallets)
    + post-cutover-only CALL vs DANGEROUS split (never mixing pre/post 27/12)."""
    if not active_closed_rows:
        return []
    cdb = calls_db_path or ALPHA_CALLS_DB
    calls_map: dict[int, dict] = {}
    if os.path.exists(cdb):
        cconn = None
        try:
            cconn = sqlite3.connect(f"file:{cdb}?mode=ro", uri=True, timeout=3)
            cconn.execute("PRAGMA query_only = ON")
            cconn.row_factory = sqlite3.Row
            ccols = {r[1] for r in cconn.execute("PRAGMA table_info(calls)").fetchall()}
            cids = sorted({int(r["call_id"]) for r in active_closed_rows if r["call_id"] is not None})
            if cids:
                sel_parts = ["id"]
                for col in ("snow_note", "raw_text", "call_type", "snow_call_type", "snow_is_dangerous"):
                    sel_parts.append(col if col in ccols else f"NULL AS {col}")
                ph = ",".join("?" for _ in cids)
                for cr in cconn.execute(f"SELECT {', '.join(sel_parts)} FROM calls WHERE id IN ({ph})", cids).fetchall():
                    calls_map[int(cr["id"])] = dict(cr)
        except Exception:
            calls_map = {}
        finally:
            if cconn is not None:
                try:
                    cconn.close()
                except Exception:
                    pass

    # Deduplicate per unique mint across active wallets (prefer W_SNOW_S70_25 PnL if present, else mean)
    by_mint: dict[str, list] = {}
    for r in active_closed_rows:
        m = str(r["mint"] or "")
        if m:
            by_mint.setdefault(m, []).append(r)

    by_cat: dict[str, list[tuple[float, bool]]] = {k: [] for k in ("still_quiet", "watching", "pullback", "other")}
    post_ct: dict[str, list[tuple[float, bool]]] = {"CALL": [], "DANGEROUS": []}

    for mint, mrows in by_mint.items():
        # Representative call metadata
        cmeta = None
        for mr in mrows:
            cid = mr["call_id"]
            if cid is not None and int(cid) in calls_map:
                cmeta = calls_map[int(cid)]
                break
        cat = classify_snow_note(
            cmeta.get("snow_note") if cmeta else None,
            cmeta.get("raw_text") if cmeta else None,
        )
        s25 = [float(x["pnl_eur"] or 0.0) for x in mrows if x["wallet"] == "W_SNOW_S70_25"]
        pnl_u = s25[0] if s25 else (sum(float(x["pnl_eur"] or 0.0) for x in mrows) / len(mrows))
        hit_tp = any(x["exit_reason"] in SNOW_TP_REASONS for x in mrows)
        by_cat[cat].append((pnl_u, hit_tp))

        # Post-cutover-only CALL / DANGEROUS split
        if any(float(x["entry_ts"] or 0.0) >= SNOW_CHANNEL_V3_CUTOVER_TS for x in mrows) and cmeta:
            ct = str(cmeta.get("call_type") or cmeta.get("snow_call_type") or "").upper()
            if not ct and cmeta.get("snow_is_dangerous") == 1:
                ct = "DANGEROUS"
            if ct in post_ct:
                post_ct[ct].append((pnl_u, hit_tp))

    def _fmt_bucket(items: list[tuple[float, bool]]) -> str:
        n = len(items)
        pnls = [p for p, _ in items]
        tot = sum(pnls)
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]
        wr = (len(wins) / n) * 100.0
        gw, gl = sum(wins), abs(sum(losses))
        pf = f"{gw / gl:.2f}" if gl > 0 else ("∞" if gw > 0 else "0.00")
        tp_n = sum(1 for _, h in items if h)
        return f"{n} tok | <b>{tot:+.2f}€</b> · WR {wr:.0f}% · PF {pf} · TP2.5x {tp_n}/{n}"

    out = ["📝 <b>Telemetria snow_note (passiva · token unici attivi)</b>"]
    has_any = False
    for cat in ("still_quiet", "watching", "pullback", "other"):
        items = by_cat[cat]
        if items:
            has_any = True
            out.append(f"• <code>{cat}</code>: {_fmt_bucket(items)}")
    if not has_any:
        return []
    ct_parts = [f"{k} {_fmt_bucket(v)}" for k, v in post_ct.items() if v]
    if ct_parts:
        out.append("• <i>Post-cutover 3.0 tipo:</i> " + " | ".join(ct_parts))
    return out


def _render_open_only(rows: list, tag_map: dict, has_tr: bool, has_tp1: bool, tp1_wallets: set, now_ts: float) -> list[str]:
    open_rows = [r for r in rows if r["status"] == "OPEN"]
    if not open_rows:
        return ["🟢 <b>Open:</b> nessuna"]
    out = [f"🟢 <b>Open ({len(open_rows)})</b>"]
    for r in open_rows[:8]:
        wk = r["wallet"]
        tag = tag_map.get(wk, wk)
        sym = html.escape(r["symbol"] or r["mint"][:6])
        lm = float(r["last_mult"] or 1.0)
        pm = float(r["peak_mult"] or 1.0)
        tm = float(r["trough_mult"] or 1.0) if has_tr else 1.0
        sz = float(r["size_eur"] or 10.0)
        tp1 = int(r["tp1_done"] or 0) if has_tp1 else 0
        if wk in tp1_wallets and tp1:
            real = float(r["realized_eur"] or 0.0)
            if wk in SNOW_V3_WALLETS:
                # Sn0wiper v3: 40% sold at TP1, another 30% at TP2
                tp2 = int(r["tp2_done"] or 0) if "tp2_done" in r.keys() else 0
                rem_frac = 0.3 if tp2 else 0.6
            elif wk == "W_VERITAS_V3":
                # Veritas v3 House-Money: 55% sold at 2.0x, 45% left in TRAIL_30 / TIME_6H
                tp2 = 0
                rem_frac = 0.45
            else:
                tp2 = 0
                rem_frac = 0.5
            pnl_now = real + (lm - 1.0) * (sz * rem_frac)
            tp1_s = " · TP2✅" if tp2 else (" · HM2x✅" if wk == "W_VERITAS_V3" else " · TP1✅")
        else:
            pnl_now = (lm - 1.0) * sz
            tp1_s = ""
        age_m = max(0.0, (now_ts - float(r["entry_ts"])) / 60.0)
        age_s = f"{age_m:.0f}m" if age_m < 60 else f"{int(age_m // 60)}h{int(age_m % 60):02d}m"
        out.append(f"• [{tag}] <b>{sym}</b> · <b>{lm:.2f}x</b> ({pnl_now:+.1f}€){tp1_s} · pk {pm:.2f}x / min {tm:.2f}x · {age_s}")
    return out


SNOW_ARCHIVED_SPEC = (
    ("W_SNOW_S70_20", "S70_20"),
    ("W_SNOW_S70_GH25", "S70_GH25"),
    ("W_SNOW_T18_GH25", "T18_GH25"),
    ("W_SNOW", "BASE"),
    ("W_SNOW_BE", "BE"),
    ("W_SNOW_PTP", "PTP"),
    ("W_SNOW_PRO", "PRO"),
    ("W_SNOW_PRO25", "PRO25"),
    ("W_SNOW_T18", "T18"),
    ("W_SNOW_T18_SW", "T18_SW"),
)

VERITAS_ARCHIVED_SPEC = (
    ("W_VERITAS_PTP", "PTP"),
    ("W_VERITAS_CLEAN", "CLEAN"),
    ("W_VERITAS_BE", "BE"),
    ("W_VERITAS_FAST", "FAST"),
    ("W_VERITAS", "BASE"),
    ("W_ALPHA", "ALPHA"),
    ("W_ALPHA_BE", "ALPHA_BE"),
)

ALPHA_ACTIVE_SPEC = (
    ("W_VERITAS_V3", "🟣", "Veritas v3 · Curve≥90s · HM 55%@2x"),
    ("W_SNOW_S70_25", "🎯", "Sn0wiper S70 · Imp≤2.5%"),
    ("W_SNOW_S70_GH25_VL2", "❄️", "Sn0wiper S70 · GH≥25 · VL<2"),
    ("W_SNOW_T18_CONF", "🔗", "Sn0wiper T18 CONF · Imp≤2% · GH≥25 · VL<2"),
)

ALPHA_ROOM_ARCHIVED_SPEC = (
    ("W_ALPHA", "W_ALPHA [Puro · Arch]"),
    ("W_ALPHA_BE", "W_ALPHA_BE [BE 2x→+5% · Arch]"),
)


def _alpha_wallet_metrics(w_rows: list) -> dict:
    """Compute closed/open counts, realized PnL, ROI on closed stake, WR and PF."""
    op = [r for r in w_rows if r["status"] == "OPEN"]
    cl = [r for r in w_rows if r["status"] == "CLOSED"]
    pnls = [float(r["pnl_eur"] or 0.0) for r in cl]
    tot = sum(pnls)
    stake = sum(float((r["size_eur"] if "size_eur" in r.keys() else None) or 10.0) for r in cl)
    roi = (tot / stake) * 100.0 if stake > 0 else 0.0
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    wr = (len(wins) / len(cl)) * 100.0 if cl else 0.0
    gw, gl = sum(wins), abs(sum(losses))
    pf = f"{gw / gl:.2f}" if gl > 0 else ("∞" if gw > 0 else "0.00")
    return {
        "closed": len(cl), "open": len(op), "pnl": tot,
        "stake": stake, "roi": roi, "wr": wr, "pf": pf,
    }


def _load_alpha_paper_rows(db_path: str | None = None) -> tuple[bool, list, dict]:
    p = db_path or ALPHA_PAPER_DB
    if not os.path.exists(p):
        return False, [], {"has_w": False, "has_tr": False, "has_tp1": False, "has_exit_ts": False}
    conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=10)
    conn.execute("PRAGMA query_only = ON")
    conn.row_factory = sqlite3.Row
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(positions)").fetchall()}
        flags = {
            "has_w": "wallet" in cols,
            "has_tr": "trough_mult" in cols,
            "has_tp1": "tp1_done" in cols,
            "has_exit_ts": "exit_ts" in cols,
        }
        rows = conn.execute("SELECT * FROM positions ORDER BY id DESC").fetchall()
        return True, rows, flags
    finally:
        conn.close()


def _fmt_radar_card(
    w_rows: list,
    name: str,
    subtitle: str,
    tp_reasons: str | tuple,
    tp_label: str,
    count_unit: str = "tok",
    target: int = 0,
    min_entry_ts: float | None = None,
) -> tuple[list[str], dict[int, float]]:
    """Unified Opzione A card for both /snow and /veritas."""
    op = [r for r in w_rows if r["status"] == "OPEN"]
    cl = [
        r for r in w_rows
        if r["status"] == "CLOSED"
        and (min_entry_ts is None or float(r["entry_ts"] or 0.0) >= float(min_entry_ts))
    ]
    n = len(cl)
    n_uniq = len({r["mint"] for r in cl if r["mint"]})
    closed_by_cid = {int(r["call_id"]): float(r["pnl_eur"] or 0.0) for r in cl if r["call_id"] is not None}
    op_s = f" · {len(op)}⏳" if op else ""
    if target > 0:
        cnt_lbl = f"{n}/{target}t"
    elif count_unit == "tok":
        cnt_lbl = f"{n_uniq} tok"
    else:
        cnt_lbl = f"{n}t"

    if n == 0:
        return [
            f"⚪ <b>{name}</b> · <b>0.00€</b> | {cnt_lbl}{op_s}",
            f"   <i>{subtitle}</i>",
        ], closed_by_cid

    pnls = [float(r["pnl_eur"] or 0.0) for r in cl]
    tot = sum(pnls)
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    wr = (len(wins) / n) * 100.0
    gw, gl = sum(wins), abs(sum(losses))
    pf = f"{gw / gl:.2f}" if gl > 0 else ("∞" if gw > 0 else "0.00")
    tp_set = {tp_reasons} if isinstance(tp_reasons, str) else set(tp_reasons)
    tp_n = sum(1 for r in cl if r["exit_reason"] in tp_set)
    dot = "🟢" if tot > 0 else ("🔴" if tot < 0 else "⚪")
    if n >= 4:
        ex2 = tot - sum(sorted(pnls, reverse=True)[:2])
        tail_s = f" · Ex2 <b>{ex2:+.2f}€</b>"
    else:
        avg_w = (gw / len(wins)) if wins else 0.0
        avg_l = (sum(losses) / len(losses)) if losses else 0.0
        tail_s = f" · Avg +{avg_w:.1f}/{avg_l:.1f}€"
    return [
        f"{dot} <b>{name}</b> · <b>{tot:+.2f}€</b> | {cnt_lbl}{op_s}",
        f"   WR <b>{wr:.0f}%</b> · PF <b>{pf}</b> · {tp_label} <b>{tp_n}/{n}</b>{tail_s}",
    ], closed_by_cid


def _fmt_radar_archive_lines(title: str, all_rows: list, has_w: bool, spec_list: tuple[tuple[str, str], ...]) -> list[str]:
    lines = [
        f"📦 <b>{title}</b>",
        "<i>In pausa · solo storico (nessun nuovo ingresso)</i>",
        "",
    ]
    shown = 0
    tot_arch = 0.0
    for wk, lbl in spec_list:
        w_cl = [r for r in all_rows if (r["wallet"] if has_w else "") == wk and r["status"] == "CLOSED"]
        if not w_cl:
            continue
        shown += 1
        pnls = [float(r["pnl_eur"] or 0.0) for r in w_cl]
        tot = sum(pnls)
        tot_arch += tot
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]
        wr = (len(wins) / len(w_cl)) * 100.0
        gw, gl = sum(wins), abs(sum(losses))
        pf = f"{gw / gl:.2f}" if gl > 0 else ("∞" if gw > 0 else "0.00")
        dot = "🟢" if tot > 0 else ("🔴" if tot < 0 else "⚪")
        lines.append(f"{dot} <b>{lbl}</b> · <b>{tot:+.2f}€</b> | {len(w_cl)}t · WR {wr:.0f}% · PF {pf}")
    if shown == 0:
        lines.append("Nessun trade archiviato finora.")
    else:
        lines.extend(["", f"📌 Archivio ({shown} wallet): <b>{tot_arch:+.2f}€</b>"])
    lines.append(f"🕒 <i>{_alpha_now_hms()}</i>")
    return lines


def build_alpha_snow_message(tab: str = "main") -> str:
    t = (tab or "main").strip().lower()
    ok, all_rows, flags = _load_alpha_paper_rows(ALPHA_PAPER_DB)
    if not ok:
        return "❄️ <b>SN0WIPER · PRO S 3.0</b>" + NL + "<i>Database non ancora inizializzato.</i>"

    has_w, has_tr, has_tp1, has_exit_ts = flags["has_w"], flags["has_tr"], flags["has_tp1"], flags["has_exit_ts"]
    snow_tags = {
        "W_SNOW_S70_25": "S70_25",
        "W_SNOW_S70_GH25_VL2": "S70_GH25_VL2",
        "W_SNOW_T18_CONF": "T18_CONF",
        **{wk: lbl for wk, lbl in SNOW_ARCHIVED_SPEC},
    }
    s25_rows = [r for r in all_rows if (r["wallet"] if has_w else "") == "W_SNOW_S70_25"]
    sghvl_rows = [r for r in all_rows if (r["wallet"] if has_w else "") == "W_SNOW_S70_GH25_VL2"]
    tcf_rows = [r for r in all_rows if (r["wallet"] if has_w else "") == "W_SNOW_T18_CONF"]
    active_rows = sorted(s25_rows + sghvl_rows + tcf_rows, key=lambda r: int(r["id"]), reverse=True)
    active_closed = [r for r in active_rows if r["status"] == "CLOSED"]
    open_rows_all = sorted(
        [r for r in all_rows if (r["wallet"] if has_w else "") in snow_tags and r["status"] == "OPEN"],
        key=lambda r: int(r["id"]), reverse=True,
    )
    now_ts = time.time()

    if t == "arch":
        return NL.join(_fmt_radar_archive_lines("SN0WIPER · ARCHIVIO", all_rows, has_w, SNOW_ARCHIVED_SPEC))

    if t == "notes":
        note_lines = _build_snow_note_telemetry_lines(active_closed, ALPHA_CALLS_DB)
        lines = [
            "📝 <b>SN0WIPER · NOTE &amp; TIPO</b>",
            "<i>Telemetria passiva · token unici dei wallet attivi</i>",
            "",
            *(note_lines[1:] if len(note_lines) > 1 else ["Nessun trade chiuso con metadati disponibili."]),
            "",
            f"<i>ℹ️ Transizione 27/12 06:31Z (msg 3635) esclusa da post-cutover 3.0 · 🕒 {_alpha_now_hms()}</i>",
        ]
        return NL.join(lines)

    if t == "all":
        c_s25, map_s25 = _fmt_radar_card(s25_rows, "S70_25", "SC≥70 · Imp≤2.5%", SNOW_TP_REASONS, "TP2.5", count_unit="t")
        c_sghvl, map_sghvl = _fmt_radar_card(sghvl_rows, "S70_GH25_VL2", "SC≥70 · GH≥25 · VL&lt;2", SNOW_TP_REASONS, "TP2.5", count_unit="t")
        c_tcf, map_tcf = _fmt_radar_card(tcf_rows, "T18_CONF", "Imp≤2% · GH≥25 · VL&lt;2", SNOW_TP_REASONS, "TP2.5", count_unit="t")
        lines = [
            "📊 <b>SN0WIPER · STORICO COMPLETO</b>",
            "<i>Cumulato 2.0 + 3.0 · solo wallet attivi</i>",
            "",
            *c_s25,
            "",
            *c_sghvl,
            "",
            *c_tcf,
        ]
        deltas = []
        for _lbl, _mp in (("S70_GH25_VL2", map_sghvl), ("T18_CONF", map_tcf)):
            _com = set(map_s25) & set(_mp)
            if _com:
                _dc = sum(_mp[c] - map_s25[c] for c in _com)
                deltas.append(f"{_lbl} {_dc:+.2f}€ ({len(_com)}t)")
        if deltas:
            lines.extend(["", "⚖️ <b>Δ vs S70_25:</b> " + " · ".join(deltas)])
        lines.extend([
            "",
            f"<i>ℹ️ Cutover 3.0: 27/12 15:18 IT (msg≥3701) · transizione 06:31Z (msg 3635) · 🕒 {_alpha_now_hms()}</i>",
        ])
        return NL.join(lines)

    # Default tab == "main": clean Opzione A focus on PRO S 3.0 (post-cutover)
    c_s25, _ = _fmt_radar_card(s25_rows, "S70_25", "SC≥70 · Imp≤2.5%", SNOW_TP_REASONS, "TP2.5", count_unit="tok", min_entry_ts=SNOW_CHANNEL_V3_CUTOVER_TS)
    c_sghvl, _ = _fmt_radar_card(sghvl_rows, "S70_GH25_VL2", "SC≥70 · GH≥25 · VL&lt;2", SNOW_TP_REASONS, "TP2.5", count_unit="tok", min_entry_ts=SNOW_CHANNEL_V3_CUTOVER_TS)
    c_tcf, _ = _fmt_radar_card(tcf_rows, "T18_CONF", "Imp≤2% · GH≥25 · VL&lt;2", SNOW_TP_REASONS, "TP2.5", count_unit="tok", min_entry_ts=SNOW_CHANNEL_V3_CUTOVER_TS)
    delta_lines = _build_since_last_block("snow", active_rows, snow_tags, has_exit_ts, now_ts)

    lines = [
        "❄️ <b>SN0WIPER · PRO S 3.0</b>",
        "<i>Dal 27/12 15:18 IT · msg≥3701</i>",
        "",
        *c_s25,
        "",
        *c_sghvl,
        "",
        *c_tcf,
        "",
        *_render_open_only(open_rows_all, snow_tags, has_tr, has_tp1, set(snow_tags.keys()), now_ts),
        *delta_lines,
        f"🕒 <i>{_alpha_now_hms()}</i>",
    ]
    return NL.join(lines)


def build_snow_view(tab: str = "main") -> tuple[str, dict]:
    t = (tab or "main").strip().lower()
    if t not in ("main", "all", "notes", "arch"):
        t = "main"
    txt = build_alpha_snow_message(t)
    def _btn(key: str, lbl: str) -> dict:
        return {"text": ("• " + lbl if t == key else lbl), "callback_data": f"snow:{key}"}
    row1 = [
        _btn("main", "❄️ 3.0"),
        _btn("all", "📊 Storico"),
        _btn("notes", "📝 Note"),
        _btn("arch", f"📦 Arch ({len(SNOW_ARCHIVED_SPEC)})"),
    ]
    row2 = [
        {"text": "🔄 Aggiorna", "callback_data": f"snow:{t}"},
        {"text": "🟣 Veritas", "callback_data": "veritas:main"},
    ]
    return txt, {"inline_keyboard": [row1, row2]}


def build_alpha_veritas_message(tab: str = "main") -> str:
    t = (tab or "main").strip().lower()
    ok, all_rows, flags = _load_alpha_paper_rows(ALPHA_PAPER_DB)
    if not ok:
        return "🟣 <b>VERITAS · v3 (Gate 30t)</b>" + NL + "<i>Database non ancora inizializzato.</i>"

    has_w, has_tr, has_tp1, has_exit_ts = flags["has_w"], flags["has_tr"], flags["has_tp1"], flags["has_exit_ts"]
    ver_tags = {
        "W_VERITAS_V3": "V3",
        "W_VERITAS": "BASE",
        "W_VERITAS_PTP": "PTP",
        "W_VERITAS_CLEAN": "CLEAN",
        "W_VERITAS_BE": "BE",
        "W_VERITAS_FAST": "FAST",
    }
    v3_rows = [r for r in all_rows if (r["wallet"] if has_w else "") == "W_VERITAS_V3"]
    open_rows_all = sorted(
        [r for r in all_rows if (r["wallet"] if has_w else "") in ver_tags and r["status"] == "OPEN"],
        key=lambda r: int(r["id"]), reverse=True,
    )
    now_ts = time.time()

    if t == "arch":
        return NL.join(_fmt_radar_archive_lines("VERITAS &amp; ALPHA · ARCHIVIO", all_rows, has_w, VERITAS_ARCHIVED_SPEC))

    if t == "recent":
        cl_v3 = [r for r in v3_rows if r["status"] == "CLOSED"]
        lines = [
            "📜 <b>VERITAS · ULTIMI CHIUSI (V3)</b>",
            f"<i>Totale chiusi: {len(cl_v3)}/30t</i>",
            "",
        ]
        if not cl_v3:
            lines.append("Nessun trade chiuso finora su W_VERITAS_V3.")
        else:
            for r in cl_v3[:10]:
                sym = html.escape(r["symbol"] or r["mint"][:6])
                em = float(r["exit_mult"] or 0.0)
                pm = float(r["peak_mult"] or 1.0)
                pnl = float(r["pnl_eur"] or 0.0)
                rsn = r["exit_reason"] or "?"
                ic = "🚀" if pnl > 0 else ("🛡️" if "TP1_" in rsn else "🔴")
                lines.append(f"{ic} <b>{sym}</b> [{rsn}] · {em:.2f}x (pk {pm:.2f}x) · <b>{pnl:+.2f}€</b>")
        lines.extend(["", f"🕒 <i>{_alpha_now_hms()}</i>"])
        return NL.join(lines)

    # Default tab == "main": clean Opzione A focus on W_VERITAS_V3 (Gate 30t)
    c_v3, _ = _fmt_radar_card(
        v3_rows,
        "W_VERITAS_V3",
        "No SL25 · TIME_30M o HM 55%@2x + TRAIL_30/6h",
        VERITAS_V3_HM_REASONS,
        "HM2x",
        count_unit="t",
        target=30,
    )
    delta_lines = _build_since_last_block("veritas", v3_rows, ver_tags, has_exit_ts, now_ts)

    lines = [
        "🟣 <b>VERITAS · v3 (Gate 30t)</b>",
        "<i>in_DB PIT · Curve≥90s · Bnd≤20% · VL&lt;4 · Imp≤3%</i>",
        "",
        *c_v3,
        "",
        *_render_open_only(
            open_rows_all,
            ver_tags,
            has_tr,
            has_tp1,
            {"W_VERITAS_V3", "W_VERITAS_PTP", "W_VERITAS_CLEAN", "W_VERITAS_BE", "W_VERITAS_FAST"},
            now_ts,
        ),
        *delta_lines,
        f"🕒 <i>{_alpha_now_hms()}</i>",
    ]
    return NL.join(lines)


def build_veritas_view(tab: str = "main") -> tuple[str, dict]:
    t = (tab or "main").strip().lower()
    if t not in ("main", "recent", "arch"):
        t = "main"
    txt = build_alpha_veritas_message(t)
    def _btn(key: str, lbl: str) -> dict:
        return {"text": ("• " + lbl if t == key else lbl), "callback_data": f"veritas:{key}"}
    row1 = [
        _btn("main", "🟣 V3"),
        _btn("recent", "📜 Ultimi"),
        _btn("arch", f"📦 Arch ({len(VERITAS_ARCHIVED_SPEC)})"),
    ]
    row2 = [
        {"text": "🔄 Aggiorna", "callback_data": f"veritas:{t}"},
        {"text": "❄️ Snow", "callback_data": "snow:main"},
    ]
    return txt, {"inline_keyboard": [row1, row2]}

def build_alpha_dashboard_message() -> str:
    """Compact default /alpha view showing strictly the 4 active Alpha wallets."""
    ok, all_rows, flags = _load_alpha_paper_rows(ALPHA_PAPER_DB)
    if not ok:
        return "🔥 <b>ALPHA · WALLET ATTIVI (4)</b>" + NL + "<i>Database non ancora inizializzato.</i>"

    has_w, has_tr, has_tp1 = flags["has_w"], flags["has_tr"], flags["has_tp1"]
    active_keys = {wk for wk, _, _ in ALPHA_ACTIVE_SPEC}
    active_tags = {
        "W_VERITAS_V3": "VER_V3",
        "W_SNOW_S70_25": "S70_25",
        "W_SNOW_S70_GH25_VL2": "S70_GH25_VL2",
        "W_SNOW_T18_CONF": "T18_CONF",
    }
    by_wallet: dict[str, list] = {wk: [] for wk, _, _ in ALPHA_ACTIVE_SPEC}
    for r in all_rows:
        wk = (r["wallet"] if has_w else "") or ""
        if wk in by_wallet:
            by_wallet[wk].append(r)

    lines = [
        "🔥 <b>ALPHA · WALLET ATTIVI (4)</b>",
        "<i>Solo strategie attive · dettagli per canale su /snow e /veritas</i>",
        "",
    ]
    tot_c = tot_o = 0
    tot_pnl = tot_stake = 0.0
    active_open = []
    for wk, ico, sub in ALPHA_ACTIVE_SPEC:
        w_rows = by_wallet[wk]
        m = _alpha_wallet_metrics(w_rows)
        tot_c += m["closed"]
        tot_o += m["open"]
        tot_pnl += m["pnl"]
        tot_stake += m["stake"]
        active_open.extend(r for r in w_rows if r["status"] == "OPEN")
        dot = "🟢" if m["pnl"] > 0 else ("🔴" if m["pnl"] < 0 else "⚪")
        pnl_s = f"{m['pnl']:+.2f}€" if m["closed"] > 0 else "0.00€"
        roi_s = f"{m['roi']:+.1f}%" if m["closed"] > 0 else "0.0%"
        lines.append(
            f"{dot} {ico} <b>{html.escape(wk)}</b> · <code>{m['closed']}c/{m['open']}o</code> · "
            f"PnL <b>{pnl_s}</b> (ROI <b>{roi_s}</b>)"
        )
        if m["closed"] > 0:
            lines.append(f"   WR <b>{m['wr']:.0f}%</b> · PF <b>{m['pf']}</b> · <i>{html.escape(sub)}</i>")
        else:
            lines.append(f"   <i>{html.escape(sub)}</i>")

    active_open.sort(key=lambda r: int(r["id"]), reverse=True)
    lines.append("")
    lines.extend(_render_open_only(active_open, active_tags, has_tr, has_tp1, active_keys, time.time()))
    tot_roi = (tot_pnl / tot_stake) * 100.0 if tot_stake > 0 else 0.0
    lines.extend([
        "",
        f"📊 <b>Tot attivi:</b> <code>{tot_c}c/{tot_o}o</code> · PnL <b>{tot_pnl:+.2f}€</b> (ROI <b>{tot_roi:+.1f}%</b>)",
        "🔎 Canali: /snow · /veritas | 📦 /alpha arch | 📡 /alpha room · /alpha top",
        f"🕒 <i>{_alpha_now_hms()}</i>",
    ])
    return NL.join(lines)


def build_alpha_archive_message() -> str:
    """Archive view (/alpha arch) for W_ALPHA, W_ALPHA_BE and dismissed Veritas/Sn0wiper wallets."""
    ok, all_rows, flags = _load_alpha_paper_rows(ALPHA_PAPER_DB)
    if not ok:
        return "📦 <b>ALPHA · ARCHIVIO WALLET</b>" + NL + "<i>Database non ancora inizializzato.</i>"

    has_w = flags["has_w"]
    by_wallet: dict[str, list] = {}
    for r in all_rows:
        wk = (r["wallet"] if has_w else "W_ALPHA") or "W_ALPHA"
        by_wallet.setdefault(wk, []).append(r)

    sections = [
        ("🎯 <b>Alpha Room (Archiviati · NO-GO)</b>", ALPHA_ROOM_ARCHIVED_SPEC, True),
        (
            "🟣 <b>Veritas (Archiviati)</b>",
            tuple((wk, f"{wk} [Arch]") for wk, _ in VERITAS_ARCHIVED_SPEC if not wk.startswith("W_ALPHA")),
            False,
        ),
        (
            "❄️ <b>Sn0wiper (Archiviati)</b>",
            tuple((wk, f"{wk} [Arch]") for wk, _ in SNOW_ARCHIVED_SPEC),
            False,
        ),
    ]

    lines = [
        "📦 <b>ALPHA · ARCHIVIO WALLET</b>",
        "<i>Strategie archiviate / dismesse (solo storico, nessuna nuova operazione)</i>",
        "",
    ]
    tot_w = tot_c = tot_o = 0
    tot_pnl = tot_stake = 0.0
    for sec_title, specs, always_show in sections:
        sec_lines = []
        for wk, lbl in specs:
            w_rows = by_wallet.get(wk, [])
            m = _alpha_wallet_metrics(w_rows)
            if m["closed"] == 0 and m["open"] == 0 and not always_show:
                continue
            tot_w += 1
            tot_c += m["closed"]
            tot_o += m["open"]
            tot_pnl += m["pnl"]
            tot_stake += m["stake"]
            dot = "🟢" if m["pnl"] > 0 else ("🔴" if m["pnl"] < 0 else "⚪")
            if m["closed"] > 0:
                sec_lines.append(
                    f"{dot} <b>{html.escape(lbl)}</b> · <b>{m['pnl']:+.2f}€</b> (ROI {m['roi']:+.1f}%) | "
                    f"{m['closed']}c/{m['open']}o · WR {m['wr']:.0f}% · PF {m['pf']}"
                )
            else:
                sec_lines.append(f"{dot} <b>{html.escape(lbl)}</b> · 0t (archiviato)")
        if sec_lines:
            lines.append(sec_title)
            lines.extend(sec_lines)
            lines.append("")

    tot_roi = (tot_pnl / tot_stake) * 100.0 if tot_stake > 0 else 0.0
    lines.extend([
        f"📌 <b>Totale archivio ({tot_w} wallet):</b> <b>{tot_pnl:+.2f}€</b> (ROI {tot_roi:+.1f}% · {tot_c}c/{tot_o}o)",
        "🔥 Wallet attivi: /alpha · 📜 Dettaglio A/B Alpha Room: /alpha trades",
        f"🕒 <i>{_alpha_now_hms()}</i>",
    ])
    return NL.join(lines)


def build_alpha_trades_message() -> str:
    db_path = ALPHA_PAPER_DB
    if not os.path.exists(db_path):
        return "📦 <b>WALLET ALPHA — STORICO ARCHIVIATO</b>" + NL + "<i>Database non ancora inizializzato.</i>"

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    conn.execute("PRAGMA query_only = ON")
    conn.row_factory = sqlite3.Row
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(positions)").fetchall()}
        has_w = "wallet" in cols
        has_tr = "trough_mult" in cols
        all_rows = conn.execute("SELECT * FROM positions ORDER BY id DESC").fetchall()
    finally:
        conn.close()

    al_rows = [r for r in all_rows if (r["wallet"] if has_w else "W_ALPHA") == "W_ALPHA"]
    be_rows = [r for r in all_rows if (r["wallet"] if has_w else "W_ALPHA") == "W_ALPHA_BE"]
    alpha_rows = al_rows + be_rows
    alpha_rows.sort(key=lambda r: int(r["id"]), reverse=True)

    c_al, map_al = _alpha_wallet_card(al_rows, "🎯 W_ALPHA [Arch · Puro]", "TP_5X", "TP 5x", show_be=False)
    c_be, map_be = _alpha_wallet_card(be_rows, "🛡️ W_ALPHA_BE [Arch · BE 2x→+5%]", "TP_5X", "TP 5x", show_be=True)

    now_ts = time.time()
    lines = [
        "📦 <b>WALLET ALPHA — STORICO ARCHIVIATO</b>",
        "<i>Archiviati NO-GO Alpha Room (nessuna nuova operazione) · TP 5x / 24h (10€)</i>",
        "",
        *c_al,
        "",
        *c_be,
    ]
    common = set(map_al) & set(map_be)
    if common:
        delta_c = sum(map_be[c] - map_al[c] for c in common)
        lines.append("")
        lines.append(f"⚖️ <b>Confronto A/B ({len(common)}t comuni): Δ BE {delta_c:+.2f}€</b>")

    def compact_rows(rows_in, is_closed=False):
        grouped = []
        seen = {}
        for r in rows_in:
            wk = r["wallet"] if has_w else "W_ALPHA"
            tag = "BE" if wk == "W_ALPHA_BE" else "AL"
            key = (r["call_id"], r["exit_reason"] if is_closed else "OPEN", round(float(r["pnl_eur"] or 0.0), 2) if is_closed else 0)
            if key in seen:
                idx = seen[key]
                grouped[idx] = ("AL+BE", grouped[idx][1])
            else:
                seen[key] = len(grouped)
                grouped.append((tag, r))
        return grouped

    open_main = compact_rows([r for r in alpha_rows if r["status"] == "OPEN"], is_closed=False)
    lines.append("")
    if open_main:
        lines.append(f"🟢 <b>Posizioni Aperte ({len(open_main)})</b>")
        for tag, r in open_main[:8]:
            sym = html.escape(r["symbol"] or r["mint"][:6])
            lm = float(r["last_mult"] or 1.0)
            pm = float(r["peak_mult"] or 1.0)
            tm = float(r["trough_mult"] or 1.0) if has_tr else 1.0
            pnl_now = (lm - 1.0) * float(r["size_eur"] or 10.0)
            age_m = max(0.0, (now_ts - float(r["entry_ts"])) / 60.0)
            age_s = f"{age_m:.0f}m" if age_m < 60 else f"{int(age_m // 60)}h{int(age_m % 60):02d}m"
            lines.append(f"• [{tag}] <b>{sym}</b> · <b>{lm:.2f}x</b> ({pnl_now:+.1f}€) · pk {pm:.2f}x / min {tm:.2f}x · {age_s}")
    else:
        lines.append("🟢 <b>Posizioni Aperte:</b> nessuna")

    closed_all = compact_rows([r for r in alpha_rows if r["status"] == "CLOSED"], is_closed=True)
    if closed_all:
        lines.append("")
        lines.append("📜 <b>Ultimi Chiusi (max 6)</b>")
        for tag, r in closed_all[:6]:
            sym = html.escape(r["symbol"] or r["mint"][:6])
            em = float(r["exit_mult"] or 0.0)
            tm = float(r["trough_mult"] or 1.0) if has_tr else 1.0
            pnl = float(r["pnl_eur"] or 0.0)
            rsn = r["exit_reason"] or "?"
            ic = "🚀" if pnl > 0 else ("🛡️" if rsn == "BE_2X" else "🔴")
            lines.append(f"{ic} [{tag}] <b>{sym}</b> [{rsn}] · {em:.2f}x (min {tm:.2f}x) · <b>{pnl:+.2f}€</b>")

    lines.append("")
    lines.append("🔥 Attivi: /alpha · 📦 Tutti gli archiviati: /alpha arch")
    lines.append(f"🕒 <i>{_alpha_now_hms()}</i>")
    return NL.join(lines)


def build_alpha_view(mode: str = "main", arg: str = ""):
    m = (mode or "main").strip().lower()
    al = (arg or "").strip().lower()
    if m in ("main", "group", "room") and al in ("top", "caller", "callers", "classifica"):
        m = "top"
    elif m in ("main", "group") and al in ("veritas", "ver"):
        m = "veritas"
    elif m in ("main", "group") and al in ("arch", "archivio", "archived"):
        m = "arch"
    elif m in ("main", "group") and al in ("room", "feed", "group"):
        m, arg = "group", ""
    safe_arg = (arg or "").encode("utf-8")[:40].decode("utf-8", errors="ignore")  # callback_data <= 64 bytes
    if m == "arch":
        txt = build_alpha_archive_message()
        active = "arch"
        refresh_cb = "alpha:arch:"
    elif m == "trades":
        txt = build_alpha_trades_message()
        active = "arch"
        refresh_cb = "alpha:trades:"
    elif m == "snow":
        return build_snow_view(al if al in ("main", "all", "notes", "arch") else "main")
    elif m == "veritas":
        return build_veritas_view(al if al in ("main", "recent", "arch") else "main")
    elif m == "top":
        txt = build_alpha_top_message()
        active = "top"
        refresh_cb = "alpha:top:"
    elif m in ("group", "room", "feed"):
        txt = build_alpha_message(arg)
        active = "group"
        refresh_cb = f"alpha:group:{safe_arg}"
    else:
        txt = build_alpha_dashboard_message()
        active = "main"
        refresh_cb = "alpha:main:"
    def _tb(key: str, label: str, cb: str) -> dict:
        return {"text": ("• " + label if active == key else label), "callback_data": cb}
    row1 = [
        _tb("main", "🔥 Attivi", "alpha:main:"),
        _tb("arch", "📦 Arch", "alpha:arch:"),
        _tb("group", "📡 Room", "alpha:group:"),
        _tb("top", "🏆 Top", "alpha:top:"),
    ]
    row2 = [
        {"text": "❄️ Snow", "callback_data": "snow:main"},
        {"text": "🟣 Veritas", "callback_data": "veritas:main"},
        {"text": "🔄 Aggiorna", "callback_data": refresh_cb},
    ]
    mk = {"inline_keyboard": [row1, row2]}
    return txt, mk




def _w2_wallet_block(key: str, label: str, db_path: str) -> str:
    if not os.path.exists(db_path):
        return f"• <b>{html.escape(label)}</b>: DB non creato"
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    try:
        cl = conn.execute(
            "SELECT pnl_eur, pnl_pct FROM positions WHERE status='CLOSED' AND pnl_eur IS NOT NULL"
        ).fetchall()
        op = conn.execute(
            "SELECT id, symbol, size_eur, exit_due_ts FROM positions WHERE status='OPEN' ORDER BY id ASC"
        ).fetchall()
        cash_row = conn.execute("SELECT value FROM state WHERE key='cash_eur'").fetchone()
        cash = float(cash_row[0]) if cash_row else 1000.0
    finally:
        conn.close()

    n = len(cl)
    pnl = sum(r[0] for r in cl)
    avg = (pnl / n) if n > 0 else 0.0
    wr = (100.0 * sum(1 for r in cl if r[0] > 0) / n) if n > 0 else 0.0
    rugs = sum(1 for r in cl if (r[1] or 0.0) <= -95.0)
    now_ts = time.time()

    lines = [
        f"• <b>{html.escape(label)}</b>",
        f"  Chiusi: <code>{n}</code> | PnL: <code>{pnl:+.2f}€</code> (<code>{avg:+.2f}€/t</code>) | WR: <code>{wr:.1f}%</code> | Rug: <code>{rugs}</code> | Cash: <code>{cash:.1f}€</code>",
    ]
    if op:
        op_parts = []
        for pid, sym, sz, due in op:
            rem_m = max(0.0, (due - now_ts) / 60.0)
            op_parts.append(f"#{pid} {html.escape(str(sym or '?'))} ({sz:.0f}€, {rem_m:.0f}m)")
        lines.append("  Open: " + ", ".join(op_parts))
    return NL.join(lines)


def build_latency_message() -> str:
    lat_db = os.path.join(BASE_DIR, "wave2_latency.db")
    if not os.path.exists(lat_db):
        return "⏱ <b>Latenza Jupiter 3s</b>" + NL + "Nessun dato registrato finora."
    conn = sqlite3.connect(f"file:{lat_db}?mode=ro", uri=True, timeout=5)
    try:
        rows = conn.execute(
            "SELECT side, q0_impact_pct, slippage_3s_pct FROM latency_logs WHERE slippage_3s_pct IS NOT NULL"
        ).fetchall()
    finally:
        conn.close()

    if not rows:
        return "⏱ <b>Latenza Jupiter 3s</b>" + NL + "Nessun campione completato (0 trade)."

    def _fmt_side(side_name: str, subset: list[tuple]) -> list[str]:
        if not subset:
            return [f"• <b>{side_name}</b>: 0 campioni"]
        slips = sorted(r[2] for r in subset)
        imps = [r[1] for r in subset if r[1] is not None]
        n = len(slips)
        avg_s = sum(slips) / n
        med_s = statistics.median(slips)
        avg_i = (sum(imps) / len(imps)) if imps else 0.0
        out = [
            f"• <b>{side_name}</b> (N={n}): slip 3s medio <code>{avg_s:+.2f}%</code> | med <code>{med_s:+.2f}%</code> | impact <code>{avg_i:.2f}%</code>"
        ]
        if side_name == "BUY":
            c1 = sum(1 for x in slips if x > 1.0)
            c2 = sum(1 for x in slips if x > 2.0)
            c3 = sum(1 for x in slips if x > 3.0)
            out.append(
                f"  Scarti tetto BUY: &gt;1% <code>{100*c1/n:.1f}%</code> ({c1}) | &gt;2% <code>{100*c2/n:.1f}%</code> ({c2}) | &gt;3% <code>{100*c3/n:.1f}%</code> ({c3})"
            )
        return out

    buys = [r for r in rows if r[0] == "BUY"]
    sells = [r for r in rows if r[0] in ("SELL", "MB75", "SCALE1", "SCALE2")]
    lines = ["⏱ <b>Latenza Jupiter ~3s (Wave 2)</b>"]
    lines.extend(_fmt_side("BUY", buys))
    lines.extend(_fmt_side("SELL", sells))
    return NL.join(lines)








