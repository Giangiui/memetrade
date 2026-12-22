"""Parser regression tests on real Sn0wiper / Veritas messages (samples from the owner, #12).

Veritas calls are rich_message tables with label and value in the same cell; the fixtures go through
_flatten_rich_node like extract_event_text does."""
import importlib
import os
import sys
import types
import unittest

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)


def _alpha_listener():
    if "telethon" not in sys.modules:
        try:
            importlib.import_module("telethon")
        except ModuleNotFoundError:
            tl = types.ModuleType("telethon")
            tl.TelegramClient = object
            tl.events = types.SimpleNamespace(NewMessage=object, MessageEdited=object)
            ts = types.ModuleType("telethon.sessions")
            ts.StringSession = object
            sys.modules.update({"telethon": tl, "telethon.sessions": ts})
    return importlib.import_module("alpha_listener")


SNOW_GRADUATED = """✅ CALL
❄️ SN0WIPER RADAR · $Grinch
🟨🟨🟨🟨🟨🟨🟨⬜⬜⬜ 74/100
🔥 TOP CALL · 🎤 KOL in + 📈 trending + 💯 high score
🐺 PACK CALL · 2 smart + KOL 扑街仔 bought within 15 min
📝 ✅ bought by the bot

💰 MC at call $9.2k · now $102.6k
💧 liquidity $102.6k · pump.fun
📊 volume 5m $1 · 1h $5
📈 5m +3% · 1h +13%
🟢 buy 3 · 🔴 sell 9 (5m) · 1h 15/21
👥 top10 29% · dev 1.1%
🐋 smart wallet 15 (at call 2)
🎤 KOL: Leens, 扑街仔
⏱ age 10m

FmfvfVzs34gWQgCQ2w4qdP8ZBX9JvS3fPFJawJJJ6Ler

DexScreener

🏔 TOP 128.76x (MC $1.18M)
🚀 now 11.17x · called 4h ago · updated 17:32
"""

SNOW_BONDING = """⚠️ DANGEROUS CALL · HIGH RISK
❄️ SN0WIPER RADAR · $하양기
🟧🟧🟧🟧🟧🟧⬜⬜⬜⬜ 61/100
📝 🚀 vertical pump: not chasing it, waiting for it to cool down

💰 MC at call $14.8k · now $14.8k
💧 bonding curve · pump.fun
📊 volume 5m $34.5k · 1h $43.8k
📈 5m +189% · 1h +408%
🟢 buy 512 · 🔴 sell 345 (5m) · 1h 699/430
👥 top10 0% · dev 0.0%
🐋 smart wallet 0
⏱ age 7m

EeyppdFyB3zyRPWH1UrfphCGhe2DdzvyFEBmUtVSpump

DexScreener · Pump.fun
"""

SNOW_UPDATE = """🚀 $Melvin 2x since the call
MC $16.2k → $38.4k in 10m
"""

SNOW_DAILY = """📊 SN0WIPER RADAR · ultime 24h

call: 149
2x o più: 27% · 5x o più: 4%
x media al picco: 2.1x

🏆 TOP
1. $SHIBU 29.6x ($9.8k → $288.5k)
"""

SNOW_ANNOUNCE = """❄️ SN0WIPER PRO S 2.0 IS LIVE

We rebuilt the radar. Fewer calls, better filtered, and a clear reason behind each one.
🆕 WHAT'S NEW
🐺 PACK CALL
🔥 TOP CALL
"""

def _cell(t):
    return {"text": {"_": "TextPlain", "text": t}}


def _veritas(header: str, pairs: list[tuple[str, str]], footer: str):
    """A Veritas rich_message: header lines, a 2-column PageBlockTable (label and value in one cell), footer."""
    return {"_": "RichMessage", "blocks": [
        {"_": "PageBlockParagraph", "text": {"_": "TextPlain", "text": header}},
        {"_": "PageBlockTable", "rows": [{"cells": [_cell(a), _cell(b)]} for a, b in pairs]},
        {"_": "PageBlockParagraph", "text": {"_": "TextPlain", "text": footer}},
    ]}


DONATION = "◎ Donations help keep Veritas running · SOL wallet:\n45hmRX3ikV7YikDuwivoTihctZd8C2xbwrfZpSDLLiZg"
VER_CHUD = _veritas(
    "CHUDJAK · $CHUD\n🔍 MC called at $59.5K\n📊 ATH 24h x1.48\nCA\n12WCpy9SbASzWaSGt3cXkU8bhHbzKtzCpHD3ZGWEJjsu",
    [("💰 MC $59,492", "💧 Liq $34,848 (59%)"), ("⏱ Age 9m", "📊 Vol 1h $222.6K"), ("🧠 Smart 42", "🎯 Sniper 0"),
     ("📦 Bundler 38%", "🔟 Top10 19%"), ("🤖 Bot 54%", "🆕 Fresh 7%"), ("Dev wallet Holding 2%", "Dev-linked wallets 2%")],
    "Tokens launched 1\nBest token $148.2K ATH\n🖼 Image: 3 copies\n🧬 Similar tokens (8)\n" + DONATION,
)
VER_TAX = _veritas(
    "SUPER CAT · $SC\n🔍 MC called at $60.5K\n📊 ATH 24h x8.83\n⚠️ Transfer tax 1%\nCA\nJ8xJDFv4WL4JaFqWqiEwmE5NY44mYcCH7ZxjxmeJJXbU",
    [("💰 MC $60,511", "👥 Holders: 560"), ("🧠 Smart 24", "🎯 Sniper 0"), ("📦 Bundler 31%", "🔟 Top10 21%"),
     ("🤖 Bot 65%", "🆕 Fresh 10%"), ("Dev wallet Sold all", "Dev-linked wallets 0%")],
    "Tokens launched 201\nBest token $493.5K ATH\n🖼 Image: 7 copies\n" + DONATION,
)
VER_ORIGINAL = _veritas(
    "VAMP69LARPPAIRFEESDRILL · $SOLANA\n🔍 MC called at $84.6K\n📊 ATH 24h x1\nCA\nGCCmxZZuJrnHahemJ1v22aQEZRZfJxR6V5be6VxSpump",
    [("💰 MC $84,578", "💧 Liq $20,158 (24%)"), ("⏱ Age 11m", "📊 Vol 1h $263.9K"), ("🧠 Smart 49", "🎯 Sniper 0"),
     ("📦 Bundler 27%", "🔟 Top10 22%"), ("🤖 Bot 72%", "🆕 Fresh 10%"), ("Dev wallet Sold all", "Dev-linked wallets 0%")],
    "Tokens launched 1\nBest token $120.3K ATH\n🖼 Image: Original\n" + DONATION,
)
VER_DEX_PAID = """💠 DEX PAID — LMEOW
5PHwxowi88MhRLtHcVvCHBDaQK1uJhRzarrVC2PXn9LG
DexScreener profile paid 55 min after the call · MC $217.5K
"""


class TestSnowiperSamples(unittest.TestCase):
    def setUp(self) -> None:
        self.al = _alpha_listener()

    def test_graduated_call(self) -> None:
        self.assertEqual(self.al.parse_snowiper_meta(SNOW_GRADUATED), {
            "snow_score": 74.0,
            "snow_is_bc": 0,
            "snow_top10": 29.0,
            "snow_dev": 1.1,
            "snow_sw": 2,
            "snow_call_type": "CALL",
            "snow_is_top": 1,
            "snow_is_pack": 1,
            "snow_is_dangerous": 0,
            "snow_note": "✅ bought by the bot",
            "snow_top_reasons": "🎤 KOL in + 📈 trending + 💯 high score",
        })
        self.assertEqual(self.al.extract_mints(SNOW_GRADUATED), ["FmfvfVzs34gWQgCQ2w4qdP8ZBX9JvS3fPFJawJJJ6Ler"])

    def test_bonding_curve_call(self) -> None:
        sm = self.al.parse_snowiper_meta(SNOW_BONDING)
        self.assertEqual(
            (sm["snow_score"], sm["snow_is_bc"], sm["snow_sw"], sm["snow_call_type"], sm["snow_is_dangerous"], sm["snow_is_top"], sm["snow_is_pack"]),
            (61.0, 1, 0, "DANGEROUS", 1, 0, 0),
        )
        self.assertEqual(sm["snow_note"], "🚀 vertical pump: not chasing it, waiting for it to cool down")

    def test_old_call_without_dev(self) -> None:
        sm = self.al.parse_snowiper_meta(SNOW_GRADUATED.replace("👥 top10 29% · dev 1.1%", "👥 top10 23%"))
        self.assertEqual((sm["snow_top10"], sm["snow_dev"]), (23.0, None))

    def test_non_calls_are_ignored(self) -> None:
        self.assertEqual(self.al.parse_snowiper_meta(SNOW_UPDATE), {})
        self.assertEqual(self.al.parse_snowiper_meta(SNOW_DAILY), {})
        self.assertEqual(self.al.parse_snowiper_meta(SNOW_ANNOUNCE), {})
        self.assertEqual(self.al.extract_mints(SNOW_DAILY), [])

    def test_snow_v2_metadata_persisted_in_calls_db(self) -> None:
        import asyncio
        import tempfile
        from unittest import mock

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = os.path.join(tmp.name, "alpha_calls.db")
        sm = self.al.parse_snowiper_meta(SNOW_GRADUATED)
        mint = self.al.extract_mints(SNOW_GRADUATED)[0]
        with mock.patch.object(self.al, "DB_PATH", db_path), \
             mock.patch.object(self.al, "LATENCY_DELAY_SEC", 0), \
             mock.patch.object(self.al, "jupiter_quote", return_value={"outAmount": "1000000", "priceImpactPct": "0.01"}), \
             mock.patch.object(self.al, "fetch_dexscreener", return_value={"symbol": "Grinch", "dex": "pumpswap", "px": 0.01, "liq": 100000.0, "mc": 100000.0, "vol5": 1000.0}), \
             mock.patch.object(self.al, "fetch_rugcheck", return_value=(10.0, "")):
            conn = self.al.init_db()
            try:
                asyncio.run(self.al._handle_mint(conn, -1001, 1762, -1001, "sn0wiper", mint, 1700000000.0, snow_meta=sm, raw_text=SNOW_GRADUATED))
                row = conn.execute(
                    "SELECT tg_msg_id, call_type, radar_score, is_top_call, top_call_ts, top_call_reasons, raw_text FROM calls WHERE mint=?",
                    (mint,),
                ).fetchone()
            finally:
                conn.close()
        self.assertEqual(row[:6], (1762, "CALL", 74, 1, 1700000000.0, "🎤 KOL in + 📈 trending + 💯 high score"))
        self.assertIn("SN0WIPER RADAR", row[6])

    def test_snow_and_veritas_replies_use_call_events_and_never_open_trades(self) -> None:
        import asyncio
        import tempfile
        from unittest import mock
        import alpha_paper_wallet as apw

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = os.path.join(tmp.name, "alpha_calls.db")
        paper_db = os.path.join(tmp.name, "alpha_paper.db")
        base_call = SNOW_BONDING.replace("💧 bonding curve · pump.fun", "💧 liquidity $25k · pump.fun")
        sm = self.al.parse_snowiper_meta(base_call)
        s_mint = self.al.extract_mints(base_call)[0]
        v_flat = self.al._flatten_rich_node(VER_CHUD)
        v_mint, vm = self.al.parse_veritas_meta(v_flat)

        with mock.patch.object(self.al, "DB_PATH", db_path), \
             mock.patch.object(self.al, "LATENCY_DELAY_SEC", 0), \
             mock.patch.object(self.al, "jupiter_quote", return_value={"outAmount": "1000000", "priceImpactPct": "0.01"}), \
             mock.patch.object(self.al, "fetch_dexscreener", return_value={"symbol": "TOK", "dex": "pumpswap", "px": 0.01, "liq": 25000.0, "mc": 25000.0, "vol5": 1000.0}), \
             mock.patch.object(self.al, "fetch_rugcheck", return_value=(10.0, "")):
            conn = self.al.init_db()
            try:
                asyncio.run(self.al._handle_mint(conn, -1001, 2000, -1001, "sn0wiper", s_mint, 1700000000.0, snow_meta=sm, raw_text=base_call))
                asyncio.run(self.al._handle_mint(conn, -1002, 9847, -1002, "veritas", v_mint, 1700000010.0, ver_meta=vm, raw_text=v_flat))

                # Advance alpha_paper_wallet cursor past the 2 original calls
                pconn = apw.init_paper_db_at(paper_db) if hasattr(apw, "init_paper_db_at") else None
                with mock.patch.object(apw, "PAPER_DB", paper_db), mock.patch.object(apw, "CALLS_DB", db_path):
                    pconn = apw.init_paper_db()
                    apw.set_meta(pconn, "last_call_id", "2")

                    # Sn0wiper replies: TOP CALL (2x, first ts wins) + ASCII 'x' milestones + PACK + OTHER
                    s_cid, info = self.al.record_call_reply(
                        conn, "sn0wiper", -1001, 2001, 2000,
                        "🔥 TOP CALL · $HYG · 🐺 strong pack + 🎤 KOL in",
                        1700000120.0,
                    )
                    self.assertEqual(info["event_type"], "TOP_CALL")
                    self.al.record_call_reply(conn, "sn0wiper", -1001, 2002, 2000, "🔥 TOP CALL · $HYG · extra reason", 1700000300.0)
                    self.al.record_call_reply(conn, "sn0wiper", -1001, 2003, 2000, SNOW_UPDATE, 1700000600.0)
                    self.al.record_call_reply(conn, "sn0wiper", -1001, 2004, 2000, "🚀 $HYG 5x since the call\nMC $15k → $75k in 2h", 1700007200.0)
                    self.al.record_call_reply(conn, "sn0wiper", -1001, 2005, 2000, "🚀 $HYG 3x since the call\nMC $15k → $45k in 30m", 1700007300.0)
                    self.al.record_call_reply(conn, "sn0wiper", -1001, 2006, 2000, "🐺 PACK CALL · 3 smart bought", 1700007400.0)
                    cid_other, info_other = self.al.record_call_reply(conn, "sn0wiper", -1001, 2007, 9999, "✅ $X · CALL confirmed · MC $50k", 1700007500.0)
                    self.assertIsNone(cid_other)
                    self.assertEqual(info_other["event_type"], "OTHER")

                    # Veritas reply: Unicode '×' milestone with mint in plain text (fallback by mint+source when reply_to_msg_id misses)
                    ver_reply = f"🚀 $CHUD 3.5× dalla prima call\nCA {v_mint}\nMC $59.5K → $208.2K in 45m"
                    v_cid, v_info = self.al.record_call_reply(conn, "veritas", -1002, 9901, 99999, ver_reply, 1700002710.0)
                    self.assertEqual(v_info["event_type"], "MILESTONE")
                    self.assertEqual(v_info["mint"], v_mint)
                    self.assertIsNotNone(v_cid)

                    # Polling alpha_paper_wallet after all replies must open 0 new positions
                    apw.poll_new_calls(pconn)
                    n_pos = pconn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
                    pconn.close()

                n_calls = conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
                n_events = conn.execute("SELECT COUNT(*) FROM call_events").fetchone()[0]
                s_row = conn.execute(
                    "SELECT is_top_call, top_call_ts, top_call_reasons, max_milestone_x, max_milestone_min FROM calls WHERE id=?",
                    (s_cid,),
                ).fetchone()
                v_row = conn.execute(
                    "SELECT max_milestone_x, max_milestone_min FROM calls WHERE id=?",
                    (v_cid,),
                ).fetchone()
                v_ev = conn.execute(
                    "SELECT source_bot, mint, event_type, milestone_x FROM call_events WHERE tg_msg_id=9901"
                ).fetchone()
            finally:
                conn.close()
        self.assertEqual(n_calls, 2)
        self.assertEqual(n_pos, 0)
        self.assertEqual(n_events, 8)
        self.assertEqual(s_row, (1, 1700000120.0, "extra reason", 5.0, 120.0))
        self.assertEqual(v_row, (3.5, 45.0))
        self.assertEqual(v_ev, ("veritas", v_mint, "MILESTONE", 3.5))


class TestVeritasSamples(unittest.TestCase):
    def setUp(self) -> None:
        self.al = _alpha_listener()

    def test_full_calls(self) -> None:
        cases = [
            ("12WCpy9SbASzWaSGt3cXkU8bhHbzKtzCpHD3ZGWEJjsu", 19.0, 38.0, 54.0, 7.0, 2.0, 42, 0, 3),
            ("J8xJDFv4WL4JaFqWqiEwmE5NY44mYcCH7ZxjxmeJJXbU", 21.0, 31.0, 65.0, 10.0, 0.0, 24, 1, 7),
            ("GCCmxZZuJrnHahemJ1v22aQEZRZfJxR6V5be6VxSpump", 22.0, 27.0, 72.0, 10.0, 0.0, 49, 0, 0),
        ]
        keys = ("ver_top10", "ver_bundler", "ver_bot", "ver_fresh", "ver_dev_linked", "ver_smart", "ver_tax", "ver_img_copies")
        for rich, (mint, *vals) in ((VER_CHUD, cases[0]), (VER_TAX, cases[1]), (VER_ORIGINAL, cases[2])):
            with self.subTest(mint=mint):
                got_mint, vm = self.al.parse_veritas_meta(self.al._flatten_rich_node(rich))
                self.assertEqual(got_mint, mint)
                self.assertEqual(tuple(vm[k] for k in keys), tuple(vals))

    def test_flattened_rich_table(self) -> None:
        cell = lambda t: {"text": {"_": "TextPlain", "text": t}}
        table = {"_": "PageBlockTable", "rows": [
            {"cells": [cell("📦 Bundler 38%"), cell("🔟 Top10 19%")]},
            {"cells": [cell("Dev wallet Holding 2%"), cell("Dev-linked wallets 2%")]},
        ]}
        flat = self.al._flatten_rich_node(table)
        self.assertEqual(flat, "📦 Bundler 38% | 🔟 Top10 19%\nDev wallet Holding 2% | Dev-linked wallets 2%")
        _, vm = self.al.parse_veritas_meta("🔍 MC called at $59.5K\nCA\n12WCpy9SbASzWaSGt3cXkU8bhHbzKtzCpHD3ZGWEJjsu\n" + flat)
        self.assertEqual((vm["ver_top10"], vm["ver_dev_linked"]), (19.0, 2.0))

    def test_dex_paid_is_ignored(self) -> None:
        self.assertEqual(self.al.parse_veritas_meta(VER_DEX_PAID), (None, {}))


if __name__ == "__main__":
    unittest.main()
