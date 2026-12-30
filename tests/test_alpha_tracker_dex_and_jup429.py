import asyncio
import importlib
import io
import json
import os
import sys
import tempfile
import time
import types
import unittest
import urllib.error
from unittest import mock

CODE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if CODE_DIR not in sys.path:
    sys.path.insert(0, CODE_DIR)

import http_client
import paper_trader as pt


def _import_alpha_listener():
    if "telethon" not in sys.modules:
        fake_tl = types.ModuleType("telethon")
        fake_tl.TelegramClient = object
        fake_tl.events = types.SimpleNamespace(NewMessage=object, MessageEdited=object, ChatAction=object)
        fake_sess = types.ModuleType("telethon.sessions")
        fake_sess.StringSession = object
        sys.modules["telethon"] = fake_tl
        sys.modules["telethon.sessions"] = fake_sess
    return importlib.import_module("alpha_listener")


class _FakeResp:
    def __init__(self, payload):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class TestAlphaTrackerDexBatch(unittest.TestCase):
    def setUp(self):
        self.al = _import_alpha_listener()
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "alpha_calls.db")
        with mock.patch.object(self.al, "DB_PATH", self.db_path):
            self.conn = self.al.init_db()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_fetch_dexscreener_batch_chunks_over_30_selects_highest_liq_and_sleeps(self):
        mints = [f"Mint{i:02d}" + "A" * 28 for i in range(32)]
        urls = []
        sleeps = []

        def fake_open_url(req, timeout=None):
            urls.append(req.full_url)
            batch_part = req.full_url.rsplit("/", 1)[-1].split(",")
            pairs = []
            for m in batch_part:
                # Two Solana pairs + one non-Solana pair: highest Solana liquidity must win
                pairs.append({"chainId": "ethereum", "baseToken": {"address": m}, "priceUsd": "999.0", "liquidity": {"usd": 999999}})
                pairs.append({"chainId": "solana", "baseToken": {"address": m}, "priceUsd": "1.1", "liquidity": {"usd": 5000}})
                pairs.append({"chainId": "solana", "baseToken": {"address": m}, "priceUsd": "2.5", "liquidity": {"usd": 45000}})
            return _FakeResp(pairs)

        with mock.patch.object(http_client, "open_url", side_effect=fake_open_url), \
             mock.patch.object(self.al.time, "sleep", side_effect=lambda s: sleeps.append(s)):
            found, ok_mints = self.al.fetch_dexscreener_batch(mints, chunk_size=25, chunk_sleep=0.25)

        self.assertEqual(len(urls), 2)
        self.assertIn("/tokens/v1/solana/", urls[0])
        self.assertIn("/tokens/v1/solana/", urls[1])
        self.assertEqual(sleeps, [0.25])
        self.assertEqual(ok_mints, set(mints))
        self.assertEqual(len(found), 32)
        self.assertAlmostEqual(found[mints[0]]["px"], 2.5)
        self.assertAlmostEqual(found[mints[0]]["liq"], 45000.0)

    def test_tracker_step_mult_rug_guards_and_zero_entry_px(self):
        now_ts = time.time()
        cases = [
            ("MintOk111111111111111111111111111111", "OK", 0.50),
            ("MintAbsent11111111111111111111111111", "ABS", 0.50),
            ("MintLowLiq11111111111111111111111111", "LOWL", 0.50),
            ("MintZeroPx11111111111111111111111111", "ZPX", 0.50),
            ("MintNoEntryPx11111111111111111111111", "NOEP", 0.0),
        ]
        for idx, (m, sym, epx) in enumerate(cases, 1):
            self.conn.execute(
                "INSERT INTO calls(call_ts, chat_id, msg_id, sender_id, sender_username, is_top_caller, "
                "mint, symbol, entry_jup_ok, entry_tok_raw, entry_px_dex, entry_mc, peak_mult, last_mult, last_check_ts, status) "
                "VALUES (?, 1, ?, 1, 'sn0wiper', 0, ?, ?, 1, 1000000, ?, 20000, 1.0, 1.0, 0, 'TRACKING')",
                (now_ts - 400, idx, m, sym, epx),
            )
        self.conn.commit()

        dex_payload = [
            {"chainId": "solana", "baseToken": {"address": cases[0][0]}, "priceUsd": "1.25", "liquidity": {"usd": 20000}},
            # cases[1] absent -> rug 0.0
            {"chainId": "solana", "baseToken": {"address": cases[2][0]}, "priceUsd": "0.90", "liquidity": {"usd": 350}},
            {"chainId": "solana", "baseToken": {"address": cases[3][0]}, "priceUsd": "0", "liquidity": {"usd": 15000}},
            {"chainId": "solana", "baseToken": {"address": cases[4][0]}, "priceUsd": "1.0", "liquidity": {"usd": 20000}},
        ]

        with mock.patch.object(http_client, "open_url", return_value=_FakeResp(dex_payload)), \
             mock.patch.object(self.al, "jupiter_quote", side_effect=AssertionError("must not call Jupiter")):
            updated = asyncio.run(self.al._tracker_step(self.conn, now_ts=now_ts))

        self.assertEqual(updated, 5)
        rows = {
            r[0]: (r[1], r[2], r[3])
            for r in self.conn.execute("SELECT symbol, peak_mult, last_mult, m5_mult FROM calls")
        }
        # OK: 1.25 / 0.50 = 2.5x
        self.assertAlmostEqual(rows["OK"][0], 2.5)
        self.assertAlmostEqual(rows["OK"][1], 2.5)
        self.assertAlmostEqual(rows["OK"][2], 2.5)
        # Rug guards -> 0.0
        self.assertEqual(rows["ABS"][1], 0.0)
        self.assertEqual(rows["LOWL"][1], 0.0)
        self.assertEqual(rows["ZPX"][1], 0.0)
        # Missing entry_px_dex -> safely skipped (last_mult unchanged at 1.0, m5_mult None)
        self.assertEqual(rows["NOEP"][1], 1.0)
        self.assertIsNone(rows["NOEP"][2])

    def test_tracker_chunk_http_failure_does_not_zero_out_tokens(self):
        now_ts = time.time()
        m = "MintHttpFail111111111111111111111111"
        self.conn.execute(
            "INSERT INTO calls(call_ts, chat_id, msg_id, sender_id, sender_username, is_top_caller, "
            "mint, symbol, entry_jup_ok, entry_tok_raw, entry_px_dex, entry_mc, peak_mult, last_mult, last_check_ts, status) "
            "VALUES (?, 1, 1, 1, 'sn0wiper', 0, ?, 'FAIL', 1, 1000000, 1.0, 20000, 1.5, 1.5, 0, 'TRACKING')",
            (now_ts - 400, m),
        )
        self.conn.commit()

        err_429 = urllib.error.HTTPError("https://api.dexscreener.com", 429, "Too Many Requests", {}, io.BytesIO(b""))
        with mock.patch.object(http_client, "open_url", side_effect=err_429):
            updated = asyncio.run(self.al._tracker_step(self.conn, now_ts=now_ts))

        self.assertEqual(updated, 1)
        row = self.conn.execute("SELECT peak_mult, last_mult FROM calls WHERE symbol='FAIL'").fetchone()
        self.assertAlmostEqual(row[0], 1.5)
        self.assertAlmostEqual(row[1], 1.5)


class TestJupiter429ThrottleAndRateLimitedLog(unittest.TestCase):
    def setUp(self):
        pt._JUP_429_LAST_LOG_TS = 0.0
        pt._JUP_429_SUPPRESSED = 0

    def test_429_max_1_retry_primary_0_fallback_with_wide_backoff_and_rate_limited_log(self):
        calls = []
        sleeps = []
        logs = []

        def fake_open_url(req, timeout=None):
            calls.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(b"rate limited"))

        endpoints = ["https://api.jup.ag/swap/v1/quote", "https://lite-api.jup.ag/swap/v1/quote"]
        with mock.patch.object(pt, "JUP_ENDPOINTS", endpoints), \
             mock.patch.object(pt, "_jup_cache_conn", return_value=None), \
             mock.patch.object(http_client, "open_url", side_effect=fake_open_url), \
             mock.patch.object(pt.time, "sleep", side_effect=lambda s: sleeps.append(s)), \
             mock.patch.object(pt, "log", side_effect=lambda m: logs.append(m)):
            # Even with attempts=3, primary retries at most once on 429 and fallback does 0 retries -> 3 calls total
            q, kind, _ = pt.jupiter_quote_ex("MintA", pt.USDC_MINT, 1000, use_cache=False, attempts=3)

        self.assertIsNone(q)
        self.assertEqual(kind, "transient")
        self.assertEqual(len(calls), 3)
        self.assertIn("api.jup.ag", calls[0])
        self.assertIn("api.jup.ag", calls[1])
        self.assertIn("lite-api.jup.ag", calls[2])
        # Single backoff on primary retry in [1.5, 2.5]s
        self.assertEqual(len(sleeps), 1)
        self.assertGreaterEqual(sleeps[0], 1.5)
        self.assertLessEqual(sleeps[0], 2.5)
        # Rate-limited log: only 1 [JUP 429] emitted within the 60s window, 2 suppressed
        jup_logs = [m for m in logs if "[JUP 429]" in m]
        self.assertEqual(len(jup_logs), 1)
        self.assertIn("endpoint=api.jup.ag", jup_logs[0])
        self.assertEqual(pt._JUP_429_SUPPRESSED, 2)

        # Next log after >=60s reports suppressed count
        with mock.patch.object(pt, "log", side_effect=lambda m: logs.append(m)):
            pt._log_jup_429("https://api.jup.ag/swap/v1/quote", "HTTP 429", now_ts=pt._JUP_429_LAST_LOG_TS + 61.0)
        self.assertIn("(+2 nella finestra)", logs[-1])


if __name__ == "__main__":
    unittest.main()
