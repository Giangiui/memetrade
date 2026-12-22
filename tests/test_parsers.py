"""Parser regression tests on real Sn0wiper / Veritas messages (samples from the owner, #12)."""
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

VER_CHUD = """CHUDJAK · $CHUD
🔍 MC called at $59.5K
📊 ATH 24h x1.48
CA
12WCpy9SbASzWaSGt3cXkU8bhHbzKtzCpHD3ZGWEJjsu
💰 MC | $59,492
💧 Liq | $34,848 (59%)
⏱ Age | 9m
📊 Vol 1h | $222.6K
👥 Holders: 289
🧠 Smart | 42
🎯 Sniper | 0
📦 Bundler | 38%
🔟 Top10 | 19%
🤖 Bot | 54%
🆕 Fresh | 7%
👨‍💻 Dev
Dev wallet | Holding 2%
Dev-linked wallets | 2%
Tokens launched | 1
Best token | $148.2K ATH
🖼 Image: 3 copies
🧬 Similar tokens (8)
Chud | ATH $9.7M | 11.7K holders · 941d before
◎ Donations help keep Veritas running · SOL wallet:
45hmRX3ikV7YikDuwivoTihctZd8C2xbwrfZpSDLLiZg
"""

VER_TAX = """SUPER CAT · $SC
🔍 MC called at $60.5K
📊 ATH 24h x8.83
⚠️ Transfer tax 1%
CA
J8xJDFv4WL4JaFqWqiEwmE5NY44mYcCH7ZxjxmeJJXbU
💰 MC | $60,511
👥 Holders: 560
🧠 Smart | 24
🎯 Sniper | 0
📦 Bundler | 31%
🔟 Top10 | 21%
🤖 Bot | 65%
🆕 Fresh | 10%
👨‍💻 Dev
Dev wallet | Sold all
Dev-linked wallets | 0%
Tokens launched | 201
Best token | $493.5K ATH
🖼 Image: 7 copies
◎ Donations help keep Veritas running · SOL wallet:
45hmRX3ikV7YikDuwivoTihctZd8C2xbwrfZpSDLLiZg
"""

VER_ORIGINAL = """VAMP69LARPPAIRFEESDRILL · $SOLANA
🔍 MC called at $84.6K
📊 ATH 24h x1
CA
GCCmxZZuJrnHahemJ1v22aQEZRZfJxR6V5be6VxSpump
💰 MC | $84,578
💧 Liq | $20,158 (24%)
⏱ Age | 11m
📊 Vol 1h | $263.9K
👥 Holders: 767
🧠 Smart | 49
🎯 Sniper | 0
📦 Bundler | 27%
🔟 Top10 | 22%
🤖 Bot | 72%
🆕 Fresh | 10%
👨‍💻 Dev
Dev wallet | Sold all
Dev-linked wallets | 0%
Tokens launched | 1
Best token | $120.3K ATH
🖼 Image: Original
◎ Donations help keep Veritas running · SOL wallet:
45hmRX3ikV7YikDuwivoTihctZd8C2xbwrfZpSDLLiZg
"""

VER_DEX_PAID = """💠 DEX PAID — LMEOW
5PHwxowi88MhRLtHcVvCHBDaQK1uJhRzarrVC2PXn9LG
DexScreener profile paid 55 min after the call · MC $217.5K
"""


class TestSnowiperSamples(unittest.TestCase):
    def setUp(self) -> None:
        self.al = _alpha_listener()

    def test_graduated_call(self) -> None:
        self.assertEqual(self.al.parse_snowiper_meta(SNOW_GRADUATED), {
            "snow_score": 74.0, "snow_is_bc": 0, "snow_top10": 29.0, "snow_dev": 1.1, "snow_sw": 2,
        })
        self.assertEqual(self.al.extract_mints(SNOW_GRADUATED), ["FmfvfVzs34gWQgCQ2w4qdP8ZBX9JvS3fPFJawJJJ6Ler"])

    def test_bonding_curve_call(self) -> None:
        sm = self.al.parse_snowiper_meta(SNOW_BONDING)
        self.assertEqual((sm["snow_score"], sm["snow_is_bc"], sm["snow_sw"]), (61.0, 1, 0))

    def test_old_call_without_dev(self) -> None:
        sm = self.al.parse_snowiper_meta(SNOW_GRADUATED.replace("👥 top10 29% · dev 1.1%", "👥 top10 23%"))
        self.assertEqual((sm["snow_top10"], sm["snow_dev"]), (23.0, None))

    def test_non_calls_have_no_mint(self) -> None:
        self.assertEqual(self.al.parse_snowiper_meta(SNOW_UPDATE), {})
        self.assertEqual(self.al.extract_mints(SNOW_DAILY), [])


class TestVeritasSamples(unittest.TestCase):
    def setUp(self) -> None:
        self.al = _alpha_listener()

    def test_full_calls(self) -> None:
        cases = {
            VER_CHUD: ("12WCpy9SbASzWaSGt3cXkU8bhHbzKtzCpHD3ZGWEJjsu", 19.0, 38.0, 54.0, 7.0, 2.0, 42, 0, 3),
            VER_TAX: ("J8xJDFv4WL4JaFqWqiEwmE5NY44mYcCH7ZxjxmeJJXbU", 21.0, 31.0, 65.0, 10.0, 0.0, 24, 1, 7),
            VER_ORIGINAL: ("GCCmxZZuJrnHahemJ1v22aQEZRZfJxR6V5be6VxSpump", 22.0, 27.0, 72.0, 10.0, 0.0, 49, 0, 0),
        }
        keys = ("ver_top10", "ver_bundler", "ver_bot", "ver_fresh", "ver_dev_linked", "ver_smart", "ver_tax", "ver_img_copies")
        for text, (mint, *vals) in cases.items():
            with self.subTest(mint=mint):
                got_mint, vm = self.al.parse_veritas_meta(text)
                self.assertEqual(got_mint, mint)
                self.assertEqual(tuple(vm[k] for k in keys), tuple(vals))

    def test_flattened_rich_table(self) -> None:
        cell = lambda t: {"text": {"_": "TextPlain", "text": t}}
        table = {"_": "PageBlockTable", "rows": [
            {"cells": [cell("🔟 Top10"), cell("19%")]},
            {"cells": [cell("Dev-linked wallets"), cell("2%")]},
        ]}
        flat = self.al._flatten_rich_node(table)
        self.assertEqual(flat, "🔟 Top10 | 19%\nDev-linked wallets | 2%")
        _, vm = self.al.parse_veritas_meta("🔍 MC called at $59.5K\nCA\n12WCpy9SbASzWaSGt3cXkU8bhHbzKtzCpHD3ZGWEJjsu\n" + flat)
        self.assertEqual((vm["ver_top10"], vm["ver_dev_linked"]), (19.0, 2.0))

    def test_dex_paid_is_ignored(self) -> None:
        self.assertEqual(self.al.parse_veritas_meta(VER_DEX_PAID), (None, {}))


if __name__ == "__main__":
    unittest.main()
