import os
import re
import sqlite3
import sys
import tempfile
import unittest
from html.parser import HTMLParser
from unittest import mock

CODE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if CODE_DIR not in sys.path:
    sys.path.insert(0, CODE_DIR)

import check_milestones as cm
import wallets_config as wc


class _TagValidator(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []
        self.errs = []

    def handle_starttag(self, tag, attrs):
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1] != tag:
            self.errs.append(f"mismatch </{tag}>")
        else:
            self.stack.pop()


def assert_valid_tg_html(tc: unittest.TestCase, text: str) -> None:
    bad_amp = re.findall(r"&(?!(?:amp|lt|gt|quot|#\d+|#x[0-9a-fA-F]+);)", text)
    bad_lt = re.findall(r"<(?!(?:/?(?:b|i|u|s|code|pre|a\b|blockquote|tg-spoiler)))", text)
    p = _TagValidator()
    p.feed(text)
    tc.assertEqual(bad_amp, [], f"Unescaped '&' in HTML: {bad_amp}")
    tc.assertEqual(bad_lt, [], f"Unescaped '<' in HTML: {bad_lt}")
    tc.assertEqual(p.errs, [], f"Tag errors: {p.errs}")
    tc.assertEqual(p.stack, [], f"Unclosed tags: {p.stack}")


class TestTargetV4AndDataGate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def _make_wave2_db(self, db_name: str, rows: list[tuple]) -> None:
        con = sqlite3.connect(os.path.join(self.tmp.name, db_name))
        con.execute("CREATE TABLE positions (id INTEGER PRIMARY KEY, status TEXT, entry_ts REAL)")
        con.executemany("INSERT INTO positions (status, entry_ts) VALUES (?, ?)", rows)
        con.commit()
        con.close()

    def _make_alpha_db(self, rows: list[tuple]) -> None:
        con = sqlite3.connect(os.path.join(self.tmp.name, "alpha_paper.db"))
        con.execute("CREATE TABLE positions (id INTEGER PRIMARY KEY, wallet TEXT, status TEXT, entry_ts REAL)")
        con.executemany("INSERT INTO positions (wallet, status, entry_ts) VALUES (?, ?, ?)", rows)
        con.commit()
        con.close()

    def _make_memecoins_db(self, tokens: list[tuple], hcp: list[tuple], micro: list[tuple]) -> None:
        con = sqlite3.connect(os.path.join(self.tmp.name, "memecoins.db"))
        con.execute("CREATE TABLE tokens (token_address TEXT PRIMARY KEY, source TEXT, first_seen_utc TEXT)")
        con.execute("CREATE TABLE holder_checkpoints (mint TEXT, checkpoint_sec INTEGER, sampled_at_utc TEXT)")
        con.execute("CREATE TABLE token_microstructure (mint TEXT PRIMARY KEY, sampled_at_utc TEXT)")
        con.executemany("INSERT INTO tokens VALUES (?, ?, ?)", tokens)
        con.executemany("INSERT INTO holder_checkpoints VALUES (?, ?, ?)", hcp)
        con.executemany("INSERT INTO token_microstructure VALUES (?, ?)", micro)
        con.commit()
        con.close()

    def test_targets_cover_exact_16_active_wallets_and_3_data_metrics_with_zero_archived(self):
        self.assertEqual(len(cm.TARGETS), 19)
        by_grp = {}
        for t in cm.TARGETS:
            by_grp.setdefault(t["group"], []).append(t["key"])
        self.assertEqual(by_grp["real"], ["B5_REAL", "K2_REAL"])
        self.assertEqual(by_grp["alpha"], ["W_VERITAS_V3", "W_SNOW_S70_25", "W_SNOW_S70_GH25_VL2", "W_SNOW_T18_CONF"])
        self.assertEqual(by_grp["wave2"], ["B1", "B2", "B5", "B6", "K1", "K2", "K2_CURVE120", "F2", "F2_V4", "W1_WAKE"])
        self.assertEqual(by_grp["data"], ["tokens_v2 (grad)", "holder_cp_3600s", "microstruct"])

        # Zero archived Wave2 or Alpha wallets in TARGETS
        archived_w2 = {w["key"] for w in wc.WALLETS if not w.get("active", True)}
        archived_alpha = {"W_VERITAS_CLEAN", "W_SNOW_S70_20", "W_SNOW_S70_GH25", "W_SNOW_T18_GH25", "W_ALPHA", "W_ALPHA_BE"}
        t_keys = {t["key"] for t in cm.TARGETS}
        self.assertTrue(t_keys.isdisjoint(archived_w2))
        self.assertTrue(t_keys.isdisjoint(archived_alpha))

    def test_cohort_filter_excludes_pre_v4_and_data_gate_excludes_gecko_fallback(self):
        # B1: 2 pre-v4 CLOSED, 1 v4 OPEN, 3 v4 CLOSED -> MUST count 3
        self._make_wave2_db("wave2_w1.db", [
            ("CLOSED", cm.WAVE2_V4_COHORT_TS - 3600),
            ("CLOSED", cm.WAVE2_V4_COHORT_TS - 1),
            ("OPEN", cm.WAVE2_V4_COHORT_TS + 100),
            ("CLOSED", cm.WAVE2_V4_COHORT_TS),
            ("CLOSED", cm.WAVE2_V4_COHORT_TS + 50),
            ("CLOSED", cm.WAVE2_V4_COHORT_TS + 120),
        ])
        # Canonical Sn0wiper v4 cohort cutoff matches deploy 40d0158 (1798493459), not channel v3 cutover (1798381121)
        self.assertEqual(cm.SNOW_V4_COHORT_TS, 1798493459)

        # Alpha: W_SNOW_S70_25 has pre-v4 (including exact channel v3 cutover 1798381121) + 2 post-v4; W_VERITAS_V3 has 1 pre + 1 post
        self._make_alpha_db([
            ("W_SNOW_S70_25", "CLOSED", 1798381121),
            ("W_SNOW_S70_25", "CLOSED", cm.SNOW_V4_COHORT_TS - 10),
            ("W_SNOW_S70_25", "CLOSED", cm.SNOW_V4_COHORT_TS - 500),
            ("W_SNOW_S70_25", "CLOSED", cm.SNOW_V4_COHORT_TS),
            ("W_SNOW_S70_25", "CLOSED", cm.SNOW_V4_COHORT_TS + 100),
            ("W_VERITAS_V3", "CLOSED", cm.VERITAS_V3_COHORT_TS - 5),
            ("W_VERITAS_V3", "CLOSED", cm.VERITAS_V3_COHORT_TS + 60),
        ])
        # memecoins.db: test pumpfun_grad post-cutoff vs pre-cutoff vs gecko_fallback_* + holder_cp 3600s vs 300s + microstruct
        self._make_memecoins_db(
            tokens=[
                ("M_PRE", "pumpfun_grad", "2026-12-29T07:16:46.999999+00:00"),
                ("M_OK1", "pumpfun_grad", "2026-12-29T07:16:47.100000+00:00"),
                ("M_OK2", "pumpfun_grad", "2026-12-29T08:00:00Z"),
                ("M_FB1", "gecko_fallback_pumpswap", "2026-12-29T08:05:00+00:00"),
                ("M_FB2", "gecko_fallback_polluted", "2026-12-29T08:06:00+00:00"),
                ("M_DEX", "dexscreener_profile", "2026-12-29T08:07:00+00:00"),
            ],
            hcp=[
                ("M_OK1", 0, "2026-12-29T07:20:00+00:00"),
                ("M_OK1", 300, "2026-12-29T07:25:00+00:00"),
                ("M_OK1", 3600, "2026-12-29T08:20:00+00:00"),
                ("M_PRE", 3600, "2026-12-29T07:00:00+00:00"),
            ],
            micro=[
                ("M_PRE", "2026-12-29T07:10:00+00:00"),
                ("M_OK1", "2026-12-29T07:25:00+00:00"),
                ("M_OK2", "2026-12-29T08:10:00Z"),
            ],
        )

        with mock.patch.object(cm, "BASE_DIR", self.tmp.name):
            msg = cm.build_target_message()
        assert_valid_tg_html(self, msg)
        self.assertIn("<b>B1</b> · 3/30t", msg)
        self.assertIn("<b>W_SNOW_S70_25</b> · 2/30t", msg)
        self.assertIn("<b>W_VERITAS_V3</b> · 1/15t", msg)
        self.assertIn("<b>tokens_v2 (grad)</b> · 2/100", msg)
        self.assertIn("<b>holder_cp_3600s</b> · 1/100", msg)
        self.assertIn("<b>microstruct</b> · 2/50", msg)
        self.assertIn("Imp&lt;=2.5%", msg)
        self.assertIn("GH&gt;=25 VL&lt;2", msg)
        self.assertNotIn("Gate v4 completo", msg)
        self.assertNotIn("pronti per review v5", msg)
        self.assertIn("🚦 Real: <b>0/2</b> | 🔥 Alpha: <b>0/4</b> | 🌊 Wave2: <b>0/10</b> | 🛰️ Data: <b>0/3</b> | 📌 Tot: <b>0/19</b>", msg)

    def test_banner_dynamic_real_plus_data_and_all_19(self):
        # 1) Real 2/2 and Data 3/3 ready, others pending -> shows Gate Real & Data v2 banner
        statuses_rd = []
        for t in cm.TARGETS:
            hit = t["group"] in ("real", "data")
            statuses_rd.append((t, t["target"] if hit else 0, hit))
        msg_rd = cm.format_message(statuses_rd, [], False, "29/12 10:00")
        assert_valid_tg_html(self, msg_rd)
        self.assertIn("✅ <b>Gate Real &amp; Data v2 pronti per review v5!</b>", msg_rd)
        self.assertIn("🚦 Real: <b>2/2</b>", msg_rd)
        self.assertIn("🛰️ Data: <b>3/3</b>", msg_rd)
        self.assertIn("📌 Tot: <b>5/19</b>", msg_rd)

        # 2) All 19/19 ready -> shows complete review v5 banner
        statuses_all = [(t, t["target"], True) for t in cm.TARGETS]
        msg_all = cm.format_message(statuses_all, [], True, "29/12 10:00")
        assert_valid_tg_html(self, msg_all)
        self.assertIn("19/19", msg_all)
        self.assertIn("pronto per review v5!", msg_all)


if __name__ == "__main__":
    unittest.main()
