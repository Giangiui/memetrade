import asyncio
import html
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from telethon import TelegramClient, events
from telethon.sessions import StringSession

BASE_DIR = "/home/azureuser/memecoin_bot"
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
import paper_trader as pt
import http_client

NL = chr(10)
ENV_PATH = os.path.join(BASE_DIR, "alpha.env")
DB_PATH = os.path.join(BASE_DIR, "alpha_calls.db")
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
TRADE_SIZE_USDC = 21.6  # ~20 EUR
LATENCY_DELAY_SEC = 3.0
DEDUP_WINDOW_SEC = 6 * 3600

# Each mN/hN column is the multiple at that age; a check later than the upper bound (listener down) leaves it NULL.
# Soglie alert salita: +100% (2x), +200% (3x), +400% (5x), +900% (10x)
ALERT_MILESTONES = [2.0, 3.0, 5.0, 10.0]

# Telegram user id -> label, from alpha.env: TOP_CALLERS=123456:handle,789012:other (filled in main()).
TOP_CALLERS: dict[int, str] = {}


def parse_top_callers(raw: str) -> dict[int, str]:
    out: dict[int, str] = {}
    for part in (raw or "").strip().strip('"').strip("'").split(","):
        uid, sep, name = part.partition(":")
        if not sep:
            continue
        try:
            out[int(uid.strip())] = name.strip()
        except ValueError:
            continue
    return out

JUP_URLS = [
    "https://lite-api.jup.ag/swap/v1/quote",
    "https://quote-api.jup.ag/v6/quote",
]

MINT_RE = re.compile(r"\b[1-9A-HJ-NP-Za-km-z]{32,44}\b")

_INFLIGHT: set[tuple[int, str]] = set()
_TASKS: set = set()

# Veritas edits received before handle_mint has inserted the call: (chat_id, msg_id) -> (ts, ver_meta)
_PENDING_VER_EDITS: dict[tuple[int, int], tuple[float, dict]] = {}
PENDING_VER_EDIT_TTL_SEC = 3600.0
# Last observed channel title per chat_id for [TITLE CHANGE] logging
_LAST_CHANNEL_TITLE: dict[int, str] = {}


def log(msg: str):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


async def notify_tg(msg: str):
    try:
        await asyncio.to_thread(pt.send_telegram, msg)
    except Exception as exc:
        log(f"ERR notify_tg: {exc}")


def load_env(path: str) -> dict:
    env = {}
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def init_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS calls (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            call_ts REAL NOT NULL,
            chat_id INTEGER NOT NULL,
            msg_id INTEGER NOT NULL,
            sender_id INTEGER,
            sender_username TEXT,
            is_top_caller INTEGER DEFAULT 0,
            mint TEXT NOT NULL,
            symbol TEXT,
            dex TEXT,
            entry_jup_ok INTEGER DEFAULT 0,
            entry_tok_raw INTEGER DEFAULT 0,
            entry_price_impact REAL,
            entry_px_dex REAL,
            entry_liq REAL,
            entry_mc REAL,
            entry_vol5 REAL,
            rc_score REAL,
            rc_risks TEXT,
            m5_mult REAL,
            m15_mult REAL,
            m30_mult REAL,
            m60_mult REAL,
            h2_mult REAL,
            h4_mult REAL,
            h12_mult REAL,
            h24_mult REAL,
            peak_mult REAL DEFAULT 1.0,
            peak_min REAL DEFAULT 0.0,
            last_mult REAL DEFAULT 1.0,
            last_check_ts REAL DEFAULT 0,
            alerted_mult REAL DEFAULT 1.0,
            status TEXT DEFAULT 'TRACKING'
        )
    """)
    existing = {r[1] for r in conn.execute("PRAGMA table_info(calls)").fetchall()}
    for col, col_def in [
        ("h2_mult", "REAL"),
        ("h4_mult", "REAL"),
        ("h12_mult", "REAL"),
        ("h24_mult", "REAL"),
        ("last_check_ts", "REAL DEFAULT 0"),
        ("alerted_mult", "REAL DEFAULT 1.0"),
        ("snow_score", "REAL"),
        ("snow_is_bc", "INTEGER"),
        ("snow_top10", "REAL"),
        ("snow_dev", "REAL"),
        ("snow_sw", "INTEGER"),
        ("snow_call_type", "TEXT"),
        ("snow_is_top", "INTEGER"),
        ("snow_is_pack", "INTEGER"),
        ("snow_is_dangerous", "INTEGER"),
        ("snow_note", "TEXT"),
        ("tg_msg_id", "INTEGER"),
        ("raw_text", "TEXT"),
        ("call_type", "TEXT"),
        ("radar_score", "INTEGER"),
        ("is_top_call", "INTEGER"),
        ("top_call_ts", "REAL"),
        ("top_call_reasons", "TEXT"),
        ("max_milestone_x", "REAL"),
        ("max_milestone_min", "REAL"),
        ("ver_top10", "REAL"),
        ("ver_bundler", "REAL"),
        ("ver_bot", "REAL"),
        ("ver_fresh", "REAL"),
        ("ver_dev_linked", "REAL"),
        ("ver_smart", "INTEGER"),
        ("ver_tax", "INTEGER"),
        ("ver_img_copies", "INTEGER"),
        ("channel_title", "TEXT"),
    ]:
        if col not in existing:
            conn.execute(f"ALTER TABLE calls ADD COLUMN {col} {col_def};")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_calls_mint_ts ON calls(mint, call_ts);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_calls_status ON calls(status);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_calls_tg_msg_id ON calls(tg_msg_id);")
    conn.execute("UPDATE calls SET tg_msg_id = msg_id WHERE tg_msg_id IS NULL;")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS channel_titles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            ts REAL NOT NULL,
            old_title TEXT,
            new_title TEXT NOT NULL,
            source TEXT DEFAULT 'event'
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_channel_titles_chat_ts ON channel_titles(chat_id, ts);")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS call_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            call_id INTEGER,
            source_bot TEXT,
            tg_msg_id INTEGER UNIQUE,
            reply_to_msg_id INTEGER,
            mint TEXT,
            ts REAL,
            event_type TEXT,
            milestone_x REAL,
            raw_text TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_call_events_call_id ON call_events(call_id);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_call_events_reply ON call_events(reply_to_msg_id);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_call_events_source ON call_events(source_bot);")
    conn.commit()
    return conn


def http_get_json(url: str, timeout: int = 8):
    req = urllib.request.Request(url, headers={"User-Agent": "alpha-listener/1.2"})
    try:
        with http_client.open_url(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def jupiter_quote(in_mint: str, out_mint: str, amount_raw: int):
    return pt.jupiter_quote(in_mint, out_mint, amount_raw)


def fetch_dexscreener(mint: str) -> dict:
    data = http_get_json(f"https://api.dexscreener.com/latest/dex/tokens/{mint}", timeout=8)
    pairs = (data or {}).get("pairs") or []
    sol_pairs = [p for p in pairs if p.get("chainId") == "solana" and (p.get("baseToken") or {}).get("address") == mint]
    if not sol_pairs:
        return {}
    best = max(sol_pairs, key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0))
    return {
        "symbol": (best.get("baseToken") or {}).get("symbol") or "",
        "dex": best.get("dexId") or "",
        "px": float(best.get("priceUsd") or 0),
        "liq": float((best.get("liquidity") or {}).get("usd") or 0),
        "mc": float(best.get("marketCap") or best.get("fdv") or 0),
        "vol5": float((best.get("volume") or {}).get("m5") or 0),
    }


def fetch_rugcheck(mint: str) -> tuple:
    data = http_get_json(f"https://api.rugcheck.xyz/v1/tokens/{mint}/report/summary", timeout=8)
    if not data:
        return None, ""
    score = data.get("score_normalised")
    if score is None:
        score = data.get("score")
    risks = "; ".join(r.get("name", "") for r in (data.get("risks") or []) if r.get("name"))
    return (float(score) if score is not None else None), risks[:300]


def extract_mints(text: str) -> list:
    if not text:
        return []
    found = []
    for cand in MINT_RE.findall(text):
        if cand.isalpha() and (cand.islower() or cand.isupper()):
            continue
        if cand not in found:
            found.append(cand)
    return found


def is_recent_mint(conn: sqlite3.Connection, chat_id: int, mint: str, now_ts: float) -> bool:
    row = conn.execute(
        "SELECT 1 FROM calls WHERE chat_id=? AND mint=? AND call_ts > ? LIMIT 1",
        (chat_id, mint, now_ts - DEDUP_WINDOW_SEC),
    ).fetchone()
    return row is not None


def fmt_k(v: float) -> str:
    if not v:
        return "$0"
    if v >= 1_000_000:
        return f"${v / 1_000_000:.2f}M"
    if v >= 1_000:
        return f"${v / 1_000:.1f}k"
    return f"${v:.0f}"


def fmt_elapsed(age_min: float) -> str:
    if age_min < 60:
        return f"{age_min:.0f}m"
    return f"{int(age_min // 60)}h{int(age_min % 60):02d}m"


def _extract_snow_top_reasons(text: str) -> str | None:
    """Extract free-form TOP CALL reason text (after ticker or TOP CALL badge) without a rigid whitelist."""
    if not text or "top call" not in text.lower():
        return None
    for line in text.splitlines():
        if "top call" not in line.lower():
            continue
        m = re.search(r"top call\b(.*)", line, re.I)
        tail = (m.group(1) if m else "").strip()
        # Strip leading separators / optional $TICKER prefix (e.g. "· $GRINCH · 🐺 strong pack + 🎤 KOL in")
        tail = re.sub(r"^[\s·•:\-—|]+", "", tail)
        tail = re.sub(r"^\$[^\s·•:\-—|]+\s*[\s·•:\-—|]*", "", tail)
        tail = re.sub(r"\s+", " ", tail).strip()
        if tail:
            return tail[:300]
    # Fallback: if TOP CALL is on its own line and reasons are on the next line
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for i, ln in enumerate(lines):
        if "top call" in ln.lower() and i + 1 < len(lines):
            nxt = re.sub(r"\s+", " ", lines[i + 1]).strip()
            if nxt:
                return nxt[:300]
    return None


def parse_snowiper_meta(text: str) -> dict:
    if not text or "SN0WIPER RADAR" not in text:
        return {}
    low = text.lower()
    if any(k in low for k in ("ultime 24h", "last 24h", "storico live", "track record", "is live")):
        return {}
    m_sc = re.search(r"(\d+(?:\.\d+)?)\s*/\s*100", text)
    m_t10 = re.search(r"top10\s+(\d+(?:\.\d+)?)%", text, re.I)
    m_dev = re.search(r"dev\s+(\d+(?:\.\d+)?)%", text, re.I)
    # "smart wallet 15 (at call 2)" after Sn0wiper's live edits: the value at call time wins
    m_sw = re.search(r"smart wallet\s+(\d+)(?:\s*\(at call\s+(\d+)\))?", text, re.I)
    is_dangerous = 1 if "dangerous call" in low else 0
    is_top = 1 if "top call" in low else 0
    is_pack = 1 if "pack call" in low else 0
    if is_dangerous:
        call_type = "DANGEROUS"
    elif re.search(r"(?:^|\n)\s*✅?\s*CALL\b", text):
        call_type = "CALL"
    elif is_pack:
        call_type = "PACK"
    else:
        call_type = "OTHER"
    m_note = re.search(r"📝\s*(.+)", text)
    note = re.sub(r"\s+", " ", m_note.group(1)).strip()[:200] if m_note else None
    top_reasons = _extract_snow_top_reasons(text) if is_top else None
    return {
        "snow_score": float(m_sc.group(1)) if m_sc else None,
        "snow_is_bc": 1 if "bonding curve" in low else 0,
        "snow_top10": float(m_t10.group(1)) if m_t10 else None,
        "snow_dev": float(m_dev.group(1)) if m_dev else None,
        "snow_sw": int(m_sw.group(2) or m_sw.group(1)) if m_sw else None,
        "snow_call_type": call_type,
        "snow_is_top": is_top,
        "snow_is_pack": is_pack,
        "snow_is_dangerous": is_dangerous,
        "snow_note": note,
        "snow_top_reasons": top_reasons,
    }


def parse_call_reply(text: str) -> dict:
    """Classify a Sn0wiper or Veritas reply and extract passive telemetry (TOP_CALL / MILESTONE / PACK_CALL / OTHER)."""
    txt = text or ""
    low = txt.lower()
    is_top = "top call" in low
    m_x = re.search(r"(\d+(?:\.\d+)?)\s*[x×]\s*(?:since the call|dalla prima call|dalla call)", txt, re.I)
    is_milestone = m_x is not None
    is_pack = "pack call" in low
    if is_top:
        event_type = "TOP_CALL"
    elif is_milestone:
        event_type = "MILESTONE"
    elif is_pack:
        event_type = "PACK_CALL"
    else:
        event_type = "OTHER"

    milestone_x = float(m_x.group(1)) if m_x else None
    milestone_min = None
    if is_milestone:
        m_hm = re.search(r"\bin\s+(\d+)\s*h\s*(\d+)\s*m\b", txt, re.I)
        if m_hm:
            milestone_min = float(int(m_hm.group(1)) * 60 + int(m_hm.group(2)))
        else:
            m_t = re.search(r"\bin\s+(\d+(?:\.\d+)?)\s*([mh])\b", txt, re.I)
            if m_t:
                val = float(m_t.group(1))
                milestone_min = val * 60.0 if m_t.group(2).lower() == "h" else val

    mints = [m for m in extract_mints(txt) if m != VERITAS_DONATION_WALLET]
    return {
        "event_type": event_type,
        "is_top": is_top,
        "top_reasons": _extract_snow_top_reasons(txt) if is_top else None,
        "milestone_x": milestone_x,
        "milestone_min": milestone_min,
        "mint": mints[0] if mints else None,
    }


def record_call_reply(
    conn: sqlite3.Connection,
    source_bot: str,
    chat_id: int,
    tg_msg_id: int,
    reply_to_msg_id: int | None,
    raw_text: str,
    ts: float,
) -> tuple[int | None, dict]:
    """Persist any Sn0wiper/Veritas reply into call_events and update linked call telemetry (never inserts into calls)."""
    info = parse_call_reply(raw_text)
    call_id = None
    if reply_to_msg_id:
        row = conn.execute(
            "SELECT id FROM calls WHERE chat_id=? AND (tg_msg_id=? OR msg_id=?) LIMIT 1",
            (chat_id, reply_to_msg_id, reply_to_msg_id),
        ).fetchone()
        if row:
            call_id = row[0]
    if call_id is None and info["mint"]:
        row = conn.execute(
            "SELECT id FROM calls WHERE mint=? AND sender_username=? ORDER BY call_ts DESC LIMIT 1",
            (info["mint"], source_bot),
        ).fetchone()
        if row:
            call_id = row[0]

    conn.execute(
        """
        INSERT OR IGNORE INTO call_events (
            call_id, source_bot, tg_msg_id, reply_to_msg_id, mint, ts, event_type, milestone_x, raw_text
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            call_id, source_bot, tg_msg_id, reply_to_msg_id,
            info["mint"], ts, info["event_type"], info["milestone_x"], raw_text,
        ),
    )

    if call_id is not None:
        if info["is_top"]:
            conn.execute(
                """
                UPDATE calls
                SET is_top_call = 1,
                    snow_is_top = 1,
                    top_call_ts = COALESCE(top_call_ts, ?),
                    top_call_reasons = COALESCE(NULLIF(?, ''), top_call_reasons)
                WHERE id = ?
                """,
                (ts, info["top_reasons"] or "", call_id),
            )
        if info["milestone_x"] is not None:
            conn.execute(
                """
                UPDATE calls
                SET max_milestone_x = ?,
                    max_milestone_min = ?
                WHERE id = ? AND (max_milestone_x IS NULL OR max_milestone_x < ?)
                """,
                (info["milestone_x"], info["milestone_min"], call_id, info["milestone_x"]),
            )
    conn.commit()
    return call_id, info


VERITAS_DONATION_WALLET = "45hmRX3ikV7YikDuwivoTihctZd8C2xbwrfZpSDLLiZg"


def _flatten_rich_node(o) -> str:
    if not o:
        return ""
    if isinstance(o, str):
        return o
    if isinstance(o, list):
        return chr(10).join(x for x in (_flatten_rich_node(i) for i in o) if x)
    if isinstance(o, dict):
        t = o.get("_", "")
        if t == "TextPlain":
            return o.get("text", "")
        if t == "TextConcat":
            return "".join(_flatten_rich_node(x) for x in o.get("texts", []))
        if t == "PageBlockTable":
            rows = []
            for r in o.get("rows", []):
                cells = [_flatten_rich_node(c.get("text")).strip() for c in r.get("cells", [])]
                rows.append(" | ".join(x for x in cells if x))
            return chr(10).join(rows)
        if t == "PageBlockDetails":
            return (_flatten_rich_node(o.get("title")) + chr(10) + _flatten_rich_node(o.get("blocks", []))).strip()
        if "blocks" in o:
            return _flatten_rich_node(o["blocks"])
        if "items" in o:
            return _flatten_rich_node(o["items"])
        if "text" in o:
            return _flatten_rich_node(o["text"])
    return ""


def extract_event_text(event) -> str:
    raw = getattr(event, "raw_text", None) or ""
    if raw.strip():
        return raw
    msg = getattr(event, "message", None)
    if not msg:
        return ""
    try:
        d = msg.to_dict()
        parts = []
        rm = d.get("rich_message")
        if rm:
            flat = _flatten_rich_node(rm)
            if flat:
                parts.append(flat)
        mk = d.get("reply_markup")
        if mk:
            mints = [m for m in extract_mints(json.dumps(mk, default=str)) if m != VERITAS_DONATION_WALLET]
            if mints:
                parts.append(chr(10).join(mints))
        return chr(10).join(parts)
    except Exception:
        return ""


def parse_veritas_meta(text: str) -> tuple[str | None, dict]:
    if not text or "MC called at" not in text:
        return None, {}
    low = text.lower()
    if any(k in low for k in ("dex paid", "dalla prima call", "dalla prima quotazione", "report feed", "last 10 calls")):
        return None, {}
    m_ca = re.search(r"\bCA\s+([1-9A-HJ-NP-Za-km-z]{32,44})\b", text)
    mint = m_ca.group(1) if m_ca else None
    if not mint or mint == VERITAS_DONATION_WALLET:
        cands = [m for m in extract_mints(text) if m != VERITAS_DONATION_WALLET]
        mint = cands[0] if cands else None
    if not mint:
        return None, {}
    m_t10 = re.search(r"Top10\s+(\d+(?:\.\d+)?)%", text, re.I)
    m_bnd = re.search(r"Bundler\s+(\d+(?:\.\d+)?)%", text, re.I)
    m_bot = re.search(r"Bot\s+(\d+(?:\.\d+)?)%", text, re.I)
    m_frs = re.search(r"Fresh\s+(\d+(?:\.\d+)?)%", text, re.I)
    m_dvl = re.search(r"Dev-linked wallets\s+(\d+(?:\.\d+)?)%", text, re.I)
    m_smt = re.search(r"Smart\s+(\d+)", text, re.I)
    m_img = re.search(r"Image:\s*(Original|(\d+)\s*copies)", text, re.I)
    img_copies = None
    if m_img:
        img_copies = 0 if m_img.group(1).lower() == "original" else int(m_img.group(2))
    return mint, {
        "ver_top10": float(m_t10.group(1)) if m_t10 else None,
        "ver_bundler": float(m_bnd.group(1)) if m_bnd else None,
        "ver_bot": float(m_bot.group(1)) if m_bot else None,
        "ver_fresh": float(m_frs.group(1)) if m_frs else None,
        "ver_dev_linked": float(m_dvl.group(1)) if m_dvl else None,
        "ver_smart": int(m_smt.group(1)) if m_smt else None,
        "ver_tax": 1 if "transfer tax" in low else 0,
        "ver_img_copies": img_copies,
    }


def _utc_iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def record_channel_title(
    conn: sqlite3.Connection | None,
    chat_id: int,
    title: str | None,
    source: str = "event",
    now_ts: float | None = None,
) -> str | None:
    """Track latest channel title per chat_id, log [TITLE CHANGE] on changes, and persist history safely."""
    if title is None:
        return None
    clean = str(title).strip()
    if not clean:
        return None
    ts = float(now_ts) if now_ts is not None else time.time()
    prev = _LAST_CHANNEL_TITLE.get(chat_id)
    if prev is None and conn is not None:
        try:
            row = conn.execute(
                "SELECT new_title FROM channel_titles WHERE chat_id=? ORDER BY id DESC LIMIT 1",
                (chat_id,),
            ).fetchone()
            if row and row[0]:
                prev = str(row[0]).strip()
        except sqlite3.Error:
            prev = None

    if prev is not None and prev != clean:
        log(f"[TITLE CHANGE] {prev} -> {clean} (chat_id={chat_id}, utc={_utc_iso(ts)})")
        if conn is not None:
            try:
                conn.execute(
                    "INSERT INTO channel_titles (chat_id, ts, old_title, new_title, source) VALUES (?, ?, ?, ?, ?)",
                    (chat_id, ts, prev, clean, source),
                )
                conn.commit()
            except sqlite3.Error as exc:
                log(f"ERR record_channel_title insert: {exc}")
    elif prev is None:
        log(f"[CHANNEL TITLE] {clean} (chat_id={chat_id}, utc={_utc_iso(ts)}, source={source})")
        if conn is not None:
            try:
                conn.execute(
                    "INSERT INTO channel_titles (chat_id, ts, old_title, new_title, source) VALUES (?, ?, ?, ?, ?)",
                    (chat_id, ts, None, clean, source),
                )
                conn.commit()
            except sqlite3.Error as exc:
                log(f"ERR record_channel_title init: {exc}")
    elif source == "startup":
        log(f"[CHANNEL TITLE] {clean} (chat_id={chat_id}, utc={_utc_iso(ts)}, source=startup)")

    _LAST_CHANNEL_TITLE[chat_id] = clean
    return clean


def extract_event_chat_title(event) -> str | None:
    """Return chat.title or MessageActionChatEditTitle.title from a Telethon event, or None safely."""
    try:
        msg = getattr(event, "message", None)
        action = getattr(msg, "action", None) if msg is not None else None
        if action is not None and type(action).__name__ == "MessageActionChatEditTitle":
            atitle = getattr(action, "title", None)
            if atitle:
                return str(atitle).strip() or None
        new_title = getattr(event, "new_title", None)
        if new_title:
            return str(new_title).strip() or None
        chat = getattr(event, "chat", None)
        title = getattr(chat, "title", None) if chat is not None else None
        return str(title).strip() or None if title else None
    except Exception:
        return None


async def get_event_chat_title(event) -> str | None:
    """Best-effort async title resolution from event (never raises, returns None if unavailable)."""
    title = extract_event_chat_title(event)
    if title:
        return title
    get_chat = getattr(event, "get_chat", None)
    if callable(get_chat):
        try:
            chat = await get_chat()
            t = getattr(chat, "title", None) if chat is not None else None
            return str(t).strip() or None if t else None
        except Exception:
            return None
    return None


def observe_snow_chat_action(
    conn: sqlite3.Connection | None,
    chat_id: int,
    action,
    chat_title: str | None = None,
    now_ts: float | None = None,
) -> str | None:
    """Observation-only handler for MessageActionChatEditTitle on snow_chat_id (zero calls/trades)."""
    if action is None:
        return None
    if type(action).__name__ != "MessageActionChatEditTitle":
        return None
    new_title = getattr(action, "title", None) or chat_title
    ts = float(now_ts) if now_ts is not None else time.time()
    recorded = record_channel_title(conn, chat_id, new_title, source="edit_title", now_ts=ts)
    if recorded is None:
        log(f"[SNOW ACTION OBS] MessageActionChatEditTitle senza titolo (chat_id={chat_id}, utc={_utc_iso(ts)})")
    return recorded


def observe_snow_edit(
    conn: sqlite3.Connection | None,
    chat_id: int,
    msg_id: int | None,
    raw_text: str | None,
    chat_title: str | None = None,
    now_ts: float | None = None,
) -> None:
    """Observation-only logger for MessageEdited on snow_chat_id (never inserts/updates calls or replies)."""
    ts = float(now_ts) if now_ts is not None else time.time()
    if chat_title:
        record_channel_title(conn, chat_id, chat_title, source="message_edited", now_ts=ts)
    preview = re.sub(r"\s+", " ", (raw_text or "")).strip()[:100]
    log(f"[SNOW EDIT OBS] utc={_utc_iso(ts)} msg={msg_id} len={len(raw_text or '')} preview={preview}")


def _spawn(coro) -> asyncio.Task:
    """create_task keeping a reference until done (the loop keeps only weak references)."""
    task = asyncio.create_task(coro)
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return task


async def handle_mint(conn: sqlite3.Connection, chat_id: int, msg_id: int, sender_id: int, sender_user: str, mint: str, call_ts: float, snow_meta: dict = None, ver_meta: dict = None, raw_text: str | None = None, channel_title: str | None = None):
    # A second message with the same mint while the first is still being quoted is a duplicate:
    # check and mark before the first await (the dedup on `calls` sees the row only after the insert).
    key = (chat_id, mint)
    if key in _INFLIGHT or is_recent_mint(conn, chat_id, mint, call_ts):
        return
    _INFLIGHT.add(key)
    try:
        await _handle_mint(conn, chat_id, msg_id, sender_id, sender_user, mint, call_ts, snow_meta, ver_meta, raw_text=raw_text, channel_title=channel_title)
    finally:
        _INFLIGHT.discard(key)


async def _handle_mint(conn: sqlite3.Connection, chat_id: int, msg_id: int, sender_id: int, sender_user: str, mint: str, call_ts: float, snow_meta: dict = None, ver_meta: dict = None, raw_text: str | None = None, channel_title: str | None = None):

    await asyncio.sleep(LATENCY_DELAY_SEC)

    usdc_in_raw = int(round(TRADE_SIZE_USDC * 1_000_000))
    jup_q, dex, rc = await asyncio.gather(
        asyncio.to_thread(jupiter_quote, USDC_MINT, mint, usdc_in_raw),
        asyncio.to_thread(fetch_dexscreener, mint),
        asyncio.to_thread(fetch_rugcheck, mint),
    )

    if not jup_q and not dex:
        return

    jup_ok = 1 if jup_q else 0
    tok_raw = int(jup_q["outAmount"]) if jup_q else 0
    raw_imp = jup_q.get("priceImpactPct") if jup_q else None
    price_impact = float(raw_imp) * 100.0 if (raw_imp is not None and str(raw_imp).strip() != "") else None
    rc_score, rc_risks = rc
    is_top = 1 if sender_id in TOP_CALLERS else 0
    label_user = TOP_CALLERS.get(sender_id) or sender_user or str(sender_id)
    sym = dex.get("symbol") or mint[:8]
    dex_name = dex.get("dex") or "bonding"

    sm = snow_meta or {}
    vm = dict(ver_meta or {})
    # No await between here and the INSERT: an edit handled before this point is merged now,
    # one handled after it finds the row and UPDATEs it.
    pending = _PENDING_VER_EDITS.pop((chat_id, msg_id), None)
    if pending:
        vm.update({k: v for k, v in pending[1].items() if v is not None})
    radar_score = int(round(sm["snow_score"])) if sm.get("snow_score") is not None else None
    is_top_call = sm.get("snow_is_top") if sm else None
    top_call_ts = call_ts if is_top_call else None
    call_type = sm.get("snow_call_type") if sm else ("CALL" if vm else None)
    conn.execute("""
        INSERT INTO calls (
            call_ts, chat_id, msg_id, tg_msg_id, raw_text, sender_id, sender_username, is_top_caller,
            mint, symbol, dex, entry_jup_ok, entry_tok_raw, entry_price_impact,
            entry_px_dex, entry_liq, entry_mc, entry_vol5, rc_score, rc_risks,
            last_check_ts, alerted_mult,
            snow_score, snow_is_bc, snow_top10, snow_dev, snow_sw,
            snow_call_type, snow_is_top, snow_is_pack, snow_is_dangerous, snow_note,
            call_type, radar_score, is_top_call, top_call_ts, top_call_reasons,
            ver_top10, ver_bundler, ver_bot, ver_fresh, ver_dev_linked, ver_smart, ver_tax, ver_img_copies,
            channel_title
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1.0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        call_ts, chat_id, msg_id, msg_id, raw_text, sender_id, label_user, is_top,
        mint, dex.get("symbol", ""), dex.get("dex", ""), jup_ok, tok_raw, price_impact,
        dex.get("px", 0.0), dex.get("liq", 0.0), dex.get("mc", 0.0), dex.get("vol5", 0.0),
        rc_score, rc_risks, time.time(),
        sm.get("snow_score"), sm.get("snow_is_bc"), sm.get("snow_top10"), sm.get("snow_dev"), sm.get("snow_sw"),
        sm.get("snow_call_type"), sm.get("snow_is_top"), sm.get("snow_is_pack"), sm.get("snow_is_dangerous"), sm.get("snow_note"),
        call_type, radar_score, is_top_call, top_call_ts, sm.get("snow_top_reasons"),
        vm.get("ver_top10"), vm.get("ver_bundler"), vm.get("ver_bot"), vm.get("ver_fresh"),
        vm.get("ver_dev_linked"), vm.get("ver_smart"), vm.get("ver_tax"), vm.get("ver_img_copies"),
        channel_title,
    ))
    conn.commit()

    tag = "TOP" if is_top else "USR"
    snow_extra = ""
    if sm:
        snow_extra = (
            f" | SNOW sc={sm.get('snow_score')} type={sm.get('snow_call_type')} "
            f"top={sm.get('snow_is_top')} pack={sm.get('snow_is_pack')} dng={sm.get('snow_is_dangerous')}"
        )
    log(f"CALL [{tag}] {label_user} | {sym} ({dex_name}) | JUP={jup_ok} | Liq=${dex.get('liq',0):.0f} | MC=${dex.get('mc',0):.0f}{snow_extra}")

    # Alert Telegram immediato alla nuova call
    hdr = "👑 <b>ALPHA TOP CALL</b>" if is_top else "📡 <b>ALPHA CALL</b>"
    jup_str = f"✅ JUP (imp {price_impact:.1f}%)" if (jup_ok and price_impact is not None) else ("✅ JUP" if jup_ok else "⚠️ No JUP")
    rc_str = f"{rc_score:.0f}" if rc_score is not None else "N/D"
    lines = [
        f"{hdr} — <b>{html.escape(sym)}</b>",
        f"👤 Caller: <b>{html.escape(label_user)}</b> | DEX: {html.escape(dex_name)}",
        f"🔑 Mint: <code>{mint}</code>",
        f"💧 Liq: <b>{fmt_k(dex.get('liq', 0))}</b> | MC: <b>{fmt_k(dex.get('mc', 0))}</b> | Vol5: {fmt_k(dex.get('vol5', 0))}",
        f"🛡️ RC: <b>{rc_str}</b> | {jup_str}",
    ]
    if rc_risks:
        lines.append(f"⚠️ {html.escape(rc_risks[:140])}")
    if is_top:
        await notify_tg(NL.join(lines))


TRACKER_MAX_CONCURRENCY = 4
TRACKER_DEX_CHUNK_SIZE = 25
TRACKER_DEX_CHUNK_SLEEP = 0.25


def _parse_dex_batch_pairs(data, wanted: set[str]) -> dict[str, dict]:
    """Extract highest-liquidity Solana pair per wanted mint from DexScreener v1 (list) or latest (dict)."""
    pairs = data if isinstance(data, list) else ((data.get("pairs") or []) if isinstance(data, dict) else [])
    best: dict[str, dict] = {}
    for p in pairs:
        if not isinstance(p, dict):
            continue
        chain = p.get("chainId")
        if chain and chain != "solana":
            continue
        addr = (p.get("baseToken") or {}).get("address")
        if not addr or addr not in wanted:
            continue
        px = float(p.get("priceUsd") or 0.0)
        liq = float((p.get("liquidity") or {}).get("usd") or 0.0)
        if addr not in best or liq > best[addr]["liq"]:
            best[addr] = {"px": px, "liq": liq}
    return best


def fetch_dexscreener_batch(
    mints: list[str],
    chunk_size: int = TRACKER_DEX_CHUNK_SIZE,
    chunk_sleep: float = TRACKER_DEX_CHUNK_SLEEP,
) -> tuple[dict[str, dict], set[str]]:
    """Fetch Solana pairs in DexScreener batches (25-30 mints/req), returning (found_map, ok_mints)."""
    unique = list(dict.fromkeys(m for m in mints if m))
    if not unique:
        return {}, set()

    found: dict[str, dict] = {}
    ok_mints: set[str] = set()
    csize = max(1, min(30, int(chunk_size)))

    for idx, start in enumerate(range(0, len(unique), csize)):
        if idx > 0 and chunk_sleep > 0:
            time.sleep(chunk_sleep)
        chunk = unique[start : start + csize]
        wanted = set(chunk)
        batch = ",".join(chunk)
        endpoints = (
            ("v1", f"https://api.dexscreener.com/tokens/v1/solana/{batch}"),
            ("latest", f"https://api.dexscreener.com/latest/dex/tokens/{batch}"),
        )
        chunk_ok = False
        last_err = ""
        for ep_tag, url in endpoints:
            req = urllib.request.Request(url, headers={"User-Agent": "alpha-listener/1.3"})
            try:
                with http_client.open_url(req, timeout=8) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                if not isinstance(data, (list, dict)):
                    last_err = f"{ep_tag} non-json-container"
                    continue
                found.update(_parse_dex_batch_pairs(data, wanted))
                ok_mints.update(chunk)
                chunk_ok = True
                break
            except Exception as exc:
                last_err = f"{ep_tag} {exc}"
                continue
        if not chunk_ok:
            log(f"[TRACKER DEX] chunk {idx + 1} ({len(chunk)} mint) KO: {last_err[:160]}")
    return found, ok_mints


def _compute_tracker_mult(entry_px: float | None, dex_info: dict | None, chunk_ok: bool) -> float | None:
    """Compute checkpoint multiplier from DexScreener batch info with rug/dead-pool guard."""
    if entry_px is None or float(entry_px) <= 0.0:
        return None
    if not chunk_ok:
        return None
    if not dex_info:
        return 0.0
    liq = float(dex_info.get("liq") or 0.0)
    px = float(dex_info.get("px") or 0.0)
    if liq < 500.0 or px <= 0.0:
        return 0.0
    return px / float(entry_px)


async def _tracker_step(
    conn: sqlite3.Connection,
    now_ts: float | None = None,
    max_concurrency: int = TRACKER_MAX_CONCURRENCY,
) -> int:
    _ = max_concurrency  # kept for signature backward compatibility
    now_v = now_ts if now_ts is not None else time.time()
    rows = conn.execute(
        "SELECT id, call_ts, sender_username, is_top_caller, mint, symbol, "
        "entry_jup_ok, entry_tok_raw, entry_px_dex, entry_mc, "
        "m5_mult, m15_mult, m30_mult, m60_mult, h2_mult, h4_mult, h12_mult, h24_mult, "
        "peak_mult, peak_min, last_check_ts, COALESCE(alerted_mult, 1.0), COALESCE(dex, '') "
        "FROM calls WHERE status='TRACKING'"
    ).fetchall()

    due = []
    for r in rows:
        call_ts = r[1]
        last_chk = r[20]
        age_min = (now_v - call_ts) / 60.0
        if age_min < 65.0:
            min_gap = 55.0
        elif age_min < 365.0:
            min_gap = 290.0
        else:
            min_gap = 890.0
        if (now_v - (last_chk or 0.0)) >= min_gap:
            due.append((r, age_min))

    if not due:
        return 0

    unique_mints = list(dict.fromkeys(r[4] for r, _ in due if r[4]))
    found_map, ok_mints = await asyncio.to_thread(fetch_dexscreener_batch, unique_mints)

    pending_alerts: list[tuple[str, str]] = []
    updated = 0
    rug0_n = 0
    skip_n = 0
    for r, age_min in due:
        (
            cid, call_ts, usr, is_top, mint, sym,
            jup_ok, tok_raw, entry_px, entry_mc,
            m5, m15, m30, m60, h2, h4, h12, h24,
            peak_m, peak_min, last_chk, alerted_m, entry_dex,
        ) = r
        mult = _compute_tracker_mult(entry_px, found_map.get(mint), mint in ok_mints)
        if mult is None:
            skip_n += 1
        elif mult == 0.0:
            rug0_n += 1

        if mult is not None:
            if mult > (peak_m or 0.0):
                peak_m = mult
                peak_min = round(age_min, 1)
            if 5.0 <= age_min < 10.0 and m5 is None:
                m5 = round(mult, 4)
            if 15.0 <= age_min < 25.0 and m15 is None:
                m15 = round(mult, 4)
            if 30.0 <= age_min < 45.0 and m30 is None:
                m30 = round(mult, 4)
            if 60.0 <= age_min < 90.0 and m60 is None:
                m60 = round(mult, 4)
            if 120.0 <= age_min < 180.0 and h2 is None:
                h2 = round(mult, 4)
            if 240.0 <= age_min < 330.0 and h4 is None:
                h4 = round(mult, 4)
            if 720.0 <= age_min < 840.0 and h12 is None:
                h12 = round(mult, 4)
            if 1440.0 <= age_min < 1500.0 and h24 is None:
                h24 = round(mult, 4)

            crossed = [m for m in ALERT_MILESTONES if mult >= m and m > (alerted_m or 1.0)]
            new_alerted = max(crossed) if crossed else (alerted_m or 1.0)

            status = "DONE" if age_min >= (125.0 if usr == "sn0wiper" else (250.0 if usr == "veritas" else 1445.0)) else "TRACKING"
            conn.execute("""
                UPDATE calls
                SET m5_mult=?, m15_mult=?, m30_mult=?, m60_mult=?,
                    h2_mult=?, h4_mult=?, h12_mult=?, h24_mult=?,
                    peak_mult=?, peak_min=?, last_mult=?, last_check_ts=?,
                    alerted_mult=?, status=?
                WHERE id=?
            """, (
                m5, m15, m30, m60, h2, h4, h12, h24,
                round(peak_m, 4), peak_min, round(mult, 4), now_v,
                new_alerted, status, cid,
            ))
            updated += 1

            if crossed:
                pct = (mult - 1.0) * 100.0
                star = "👑" if is_top else "👤"
                label_sym = html.escape(sym or mint[:8])
                est_mc = fmt_k((entry_mc or 0) * mult) if entry_mc else "n/d"
                alert_msg = NL.join([
                    f"🚀 <b>ALPHA PUMP {new_alerted:.0f}x!</b> — <b>{label_sym}</b>",
                    f"📈 Ora: <b>+{pct:.0f}% ({mult:.2f}x)</b> in {fmt_elapsed(age_min)} | MC ~{est_mc}",
                    f"{star} Caller: <b>{html.escape(usr or '?')}</b>",
                    f"🔑 Mint: <code>{mint}</code>",
                ])
                if usr not in ("sn0wiper", "veritas"):
                    pending_alerts.append((alert_msg, f"ALERT {new_alerted:.0f}x | {sym or mint[:8]} ({mult:.2f}x in {age_min:.1f}m)"))
                else:
                    log(f"ALERT {new_alerted:.0f}x | {sym or mint[:8]} ({mult:.2f}x in {age_min:.1f}m)")
        else:
            status = "DONE" if age_min >= (130.0 if usr == "sn0wiper" else (255.0 if usr == "veritas" else 1450.0)) else "TRACKING"
            conn.execute(
                "UPDATE calls SET last_check_ts=?, status=? WHERE id=?",
                (now_v, status, cid),
            )
            updated += 1

    if updated:
        conn.commit()

    log(f"[TRACKER DEX] due={len(due)} mints={len(unique_mints)} ok={len(ok_mints)} updated={updated} rug0={rug0_n} skip={skip_n}")

    for alert_msg, log_line in pending_alerts:
        await notify_tg(alert_msg)
        log(log_line)

    return updated


async def tracker_loop(conn: sqlite3.Connection):
    while True:
        try:
            await _tracker_step(conn)
        except Exception as exc:
            log(f"ERR tracker_loop: {exc}")

        await asyncio.sleep(60)


async def main():
    env = load_env(ENV_PATH)
    api_id = int(env["TG_API_ID"])
    api_hash = env["TG_API_HASH"]
    session_str = env["TG_STRING_SESSION"]
    chat_id = int(env["ALPHA_CHAT_ID"])
    snow_chat_id = int(env.get("SNOW_CHAT_ID", "0"))
    veritas_chat_id = int(env.get("VERITAS_CHAT_ID", "0"))
    target_chats = [chat_id] + ([snow_chat_id] if snow_chat_id else []) + ([veritas_chat_id] if veritas_chat_id else [])

    TOP_CALLERS.update(parse_top_callers(env.get("TOP_CALLERS", "")))
    if not TOP_CALLERS:
        log("ATTENZIONE: TOP_CALLERS assente o vuoto in alpha.env: nessuna call sarà marcata TOP.")

    conn = init_db()
    client = TelegramClient(StringSession(session_str), api_id, api_hash)
    await client.start()
    me = await client.get_me()
    log(f"Alpha Listener v1.4 (24h + TG + Sn0wiper + Veritas Rich) avviato come {me.username or me.id} | Chats: {target_chats}")

    if snow_chat_id:
        try:
            snow_ent = await client.get_entity(snow_chat_id)
            record_channel_title(conn, snow_chat_id, getattr(snow_ent, "title", None), source="startup")
        except Exception as exc:
            log(f"ERR startup get_entity snow_chat_id={snow_chat_id}: {exc}")

    @client.on(events.NewMessage(chats=target_chats))
    async def on_new_msg(event):
        try:
            raw_txt = extract_event_text(event)
            if snow_chat_id and event.chat_id == snow_chat_id:
                msg_action = getattr(getattr(event, "message", None), "action", None)
                chat_title = await get_event_chat_title(event)
                if msg_action is not None and type(msg_action).__name__ == "MessageActionChatEditTitle":
                    observe_snow_chat_action(conn, event.chat_id, msg_action, chat_title=chat_title)
                    return
                recorded_title = record_channel_title(conn, event.chat_id, chat_title, source="new_msg")
                reply_to_id = getattr(event, "reply_to_msg_id", None)
                if event.is_reply or reply_to_id is not None:
                    cid, rinfo = record_call_reply(
                        conn, "sn0wiper", event.chat_id, event.id,
                        reply_to_id, raw_txt, time.time(),
                    )
                    log(
                        f"CALL EVENT [sn0wiper:{rinfo['event_type']}] msg={event.id} reply_to={reply_to_id} "
                        f"call_id={cid} x={rinfo['milestone_x']} min={rinfo['milestone_min']}"
                    )
                    return
                if "SN0WIPER RADAR" not in raw_txt or "bonding curve" in raw_txt.lower():
                    return
                mints = extract_mints(raw_txt)
                if not mints:
                    return
                sm = parse_snowiper_meta(raw_txt)
                if not sm:
                    return
                _spawn(handle_mint(
                    conn, event.chat_id, event.id,
                    snow_chat_id, "sn0wiper",
                    mints[0], time.time(), snow_meta=sm, raw_text=raw_txt,
                    channel_title=recorded_title or _LAST_CHANNEL_TITLE.get(snow_chat_id),
                ))
                return

            if veritas_chat_id and event.chat_id == veritas_chat_id:
                reply_to_id = getattr(event, "reply_to_msg_id", None)
                if event.is_reply or reply_to_id is not None:
                    cid, rinfo = record_call_reply(
                        conn, "veritas", event.chat_id, event.id,
                        reply_to_id, raw_txt, time.time(),
                    )
                    log(
                        f"CALL EVENT [veritas:{rinfo['event_type']}] msg={event.id} reply_to={reply_to_id} "
                        f"call_id={cid} x={rinfo['milestone_x']} min={rinfo['milestone_min']}"
                    )
                    return
                v_mint, vm = parse_veritas_meta(raw_txt)
                if not v_mint:
                    return
                _spawn(handle_mint(
                    conn, event.chat_id, event.id,
                    veritas_chat_id, "veritas",
                    v_mint, time.time(), ver_meta=vm, raw_text=raw_txt,
                ))
                return

            sender = await event.get_sender()
            if not sender or getattr(sender, "bot", False):
                return
            mints = extract_mints(raw_txt)
            if not mints:
                return
            now_ts = time.time()
            for mint in mints[:3]:
                _spawn(handle_mint(
                    conn, event.chat_id, event.id,
                    sender.id, getattr(sender, "username", "") or "",
                    mint, now_ts,
                ))
        except Exception as exc:
            log(f"ERR on_new_msg: {exc}")

    if veritas_chat_id:
        @client.on(events.MessageEdited(chats=[veritas_chat_id]))
        async def on_edit_veritas(event):
            try:
                if event.is_reply:
                    return
                raw_txt = extract_event_text(event)
                v_mint, vm = parse_veritas_meta(raw_txt)
                if not v_mint or not vm:
                    return
                if all(v is None for k, v in vm.items() if k != "ver_tax"):
                    return
                cur = conn.execute(
                    "UPDATE calls SET "
                    "ver_top10 = COALESCE(?, ver_top10), "
                    "ver_bundler = COALESCE(?, ver_bundler), "
                    "ver_bot = COALESCE(?, ver_bot), "
                    "ver_fresh = COALESCE(?, ver_fresh), "
                    "ver_dev_linked = COALESCE(?, ver_dev_linked), "
                    "ver_smart = COALESCE(?, ver_smart), "
                    "ver_tax = COALESCE(?, ver_tax), "
                    "ver_img_copies = COALESCE(?, ver_img_copies) "
                    "WHERE chat_id=? AND msg_id=?",
                    (
                        vm.get("ver_top10"), vm.get("ver_bundler"), vm.get("ver_bot"),
                        vm.get("ver_fresh"), vm.get("ver_dev_linked"), vm.get("ver_smart"),
                        vm.get("ver_tax"), vm.get("ver_img_copies"),
                        event.chat_id, event.id,
                    ),
                )
                conn.commit()
                if cur.rowcount > 0:
                    log(
                        f"EDIT VERITAS | msg={event.id} | {v_mint[:8]} | "
                        f"T10={vm.get('ver_top10')} Bnd={vm.get('ver_bundler')} "
                        f"Dvl={vm.get('ver_dev_linked')} Smt={vm.get('ver_smart')}"
                    )
                else:
                    # handle_mint is still waiting on its quotes: it merges this when it inserts the call
                    now_ts = time.time()
                    for k in [k for k, (ts, _) in _PENDING_VER_EDITS.items() if now_ts - ts > PENDING_VER_EDIT_TTL_SEC]:
                        _PENDING_VER_EDITS.pop(k, None)
                    key = (event.chat_id, event.id)
                    merged = dict(_PENDING_VER_EDITS.get(key, (now_ts, {}))[1])
                    merged.update({k: v for k, v in vm.items() if v is not None})
                    _PENDING_VER_EDITS[key] = (now_ts, merged)
                    log(f"EDIT VERITAS | msg={event.id} | {v_mint[:8]} | call non ancora salvata: metadati in attesa")
            except Exception as exc:
                log(f"ERR on_edit_veritas: {exc}")

    if snow_chat_id:
        @client.on(events.ChatAction(chats=[snow_chat_id]))
        async def on_snow_chat_action(event):
            try:
                action = getattr(getattr(event, "action_message", None), "action", None)
                new_t = getattr(event, "new_title", None)
                chat_title = new_t or await get_event_chat_title(event)
                if action is not None and type(action).__name__ == "MessageActionChatEditTitle":
                    observe_snow_chat_action(conn, event.chat_id, action, chat_title=chat_title)
                elif new_t:
                    record_channel_title(conn, event.chat_id, new_t, source="edit_title")
            except Exception as exc:
                log(f"ERR on_snow_chat_action: {exc}")

        @client.on(events.MessageEdited(chats=[snow_chat_id]))
        async def on_edit_snow(event):
            try:
                raw_txt = extract_event_text(event)
                chat_title = await get_event_chat_title(event)
                observe_snow_edit(conn, event.chat_id, getattr(event, "id", None), raw_txt, chat_title=chat_title)
            except Exception as exc:
                log(f"ERR on_edit_snow: {exc}")

    _spawn(tracker_loop(conn))
    await client.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
