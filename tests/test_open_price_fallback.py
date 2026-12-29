import http.client
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

CODE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if CODE_DIR not in sys.path:
    sys.path.insert(0, CODE_DIR)

import http_client
import paper_trader as pt
import wallets_config as wc
import wave2_ui as ui
from tests.test_target_v4 import assert_valid_tg_html


class _FakeResp:
    def __init__(self, payload):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class TestOpenPriceFallbackAndSocketRetry(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        ui._DEX_LIVE_CACHE.clear()

    def tearDown(self):
        ui._DEX_LIVE_CACHE.clear()
        self.tmp.cleanup()

    def _make_ticks_db(self, rows: list[tuple]) -> str:
        p = os.path.join(self.tmp.name, "wave2_ticks.db")
        con = sqlite3.connect(p)
        con.execute(
            "CREATE TABLE ticks (id INTEGER PRIMARY KEY, token TEXT, ts_sec REAL, "
            "price_usd REAL, liq_usd REAL, is_outlier INTEGER)"
        )
        con.executemany(
            "INSERT INTO ticks (token, ts_sec, price_usd, liq_usd, is_outlier) VALUES (?, ?, ?, ?, ?)",
            rows,
        )
        con.commit()
        con.close()
        return p

    def _make_memecoins_db(self, rows: list[tuple]) -> str:
        p = os.path.join(self.tmp.name, "memecoins.db")
        con = sqlite3.connect(p)
        con.execute(
            "CREATE TABLE snapshots (id INTEGER PRIMARY KEY, token_address TEXT, "
            "collected_at_utc TEXT, price_usd REAL, liquidity_usd REAL)"
        )
        con.executemany(
            "INSERT INTO snapshots (token_address, collected_at_utc, price_usd, liquidity_usd) VALUES (?, ?, ?, ?)",
            rows,
        )
        con.commit()
        con.close()
        return p

    def test_open_falls_back_to_ticks_then_memecoins_ignoring_outliers(self):
        now_ts = time.time()
        k2 = next(w for w in wc.WALLETS if w["key"] == "K2")
        pos_tick = {
            "id": 10, "token": "TokTick111", "symbol": "T<1>&A",
            "entry_ts": now_ts - 600, "exit_due_ts": now_ts + 1200,
            "size_eur": 10.0, "token_amount_raw": 10_000_000, "rem_token_raw": 10_000_000,
            "realized_eur": 0.0, "t1_done": 0, "tok_dec": 6, "liq_usd": 20000.0,
        }
        pos_snap = {
            "id": 11, "token": "TokSnap222", "symbol": "SNAP",
            "entry_ts": now_ts - 600, "exit_due_ts": now_ts + 1200,
            "size_eur": 10.0, "token_amount_raw": 10_000_000, "rem_token_raw": 10_000_000,
            "realized_eur": 0.0, "t1_done": 0, "tok_dec": 6, "liq_usd": 15000.0,
        }
        # TokTick111: outlier at 99.0 must be ignored; valid tick at 0.972 USD -> 10 * 0.972 / 1.08 = 9.00 EUR -> -1.00 EUR
        tdb = self._make_ticks_db([
            ("TokTick111", now_ts - 25, 0.972, 22000.0, 0),
            ("TokTick111", now_ts - 5, 99.0, 22000.0, 1),
        ])
        # TokSnap222: only in memecoins.db snapshots at 1.296 USD -> 12.00 EUR -> +2.00 EUR
        snap_iso = datetime.fromtimestamp(now_ts - 90, tz=timezone.utc).isoformat()
        mdb = self._make_memecoins_db([
            ("TokSnap222", snap_iso, 1.296, 18000.0),
        ])
        empty = {"exists": False, "cash": 1000.0, "closed": [], "open": [], "first_ts": None}
        k2_data = {"exists": True, "cash": 980.0, "closed": [], "open": [pos_tick, pos_snap], "first_ts": now_ts}

        with mock.patch.object(ui, "_load_wallet_data", side_effect=lambda db, **_kw: k2_data if db == k2["db"] else empty), \
             mock.patch.object(ui, "_fetch_dex_live", return_value={}), \
             mock.patch.object(ui, "TICKS_DB", tdb), \
             mock.patch.object(ui, "MEMECOINS_DB", mdb):
            msg, _ = ui.build_w2_open_message()

        assert_valid_tg_html(self, msg)
        self.assertIn("T&lt;1&gt;&amp;A", msg)
        self.assertIn("<b>~-1.00€</b>", msg)
        self.assertIn("<b>~+2.00€</b>", msg)
        self.assertIn("<b>~+1.00€</b>", msg)
        self.assertIn("Now: $0.972000 (~25s)", msg)
        self.assertIn("Now: $1.2960 (~1m)", msg)
        self.assertNotIn("Now: $0 |", msg)
        self.assertNotIn("<b>+0.00€</b>", msg)

    def test_open_shows_nd_when_no_price_source_available(self):
        now_ts = time.time()
        k2 = next(w for w in wc.WALLETS if w["key"] == "K2")
        pos = {
            "id": 12, "token": "TokNoPx333", "symbol": "NOPX",
            "entry_ts": now_ts - 300, "exit_due_ts": now_ts + 1500,
            "size_eur": 10.0, "token_amount_raw": 10_000_000, "rem_token_raw": 10_000_000,
            "realized_eur": 0.0, "t1_done": 0, "tok_dec": 6, "liq_usd": 20000.0,
        }
        empty = {"exists": False, "cash": 1000.0, "closed": [], "open": [], "first_ts": None}
        k2_data = {"exists": True, "cash": 990.0, "closed": [], "open": [pos], "first_ts": now_ts}

        with mock.patch.object(ui, "_load_wallet_data", side_effect=lambda db, **_kw: k2_data if db == k2["db"] else empty), \
             mock.patch.object(ui, "_fetch_dex_live", return_value={}), \
             mock.patch.object(ui, "TICKS_DB", os.path.join(self.tmp.name, "missing_ticks.db")), \
             mock.patch.object(ui, "MEMECOINS_DB", os.path.join(self.tmp.name, "missing_meme.db")):
            msg, _ = ui.build_w2_open_message()

        assert_valid_tg_html(self, msg)
        self.assertIn("· <b>n/d</b>", msg)
        self.assertIn("Now: n/d", msg)
        self.assertIn("#12 (10€): <b>n/d</b>", msg)
        self.assertNotIn("Now: $0", msg)
        self.assertNotIn("+0.00€", msg)
        self.assertNotIn("+0.0%", msg)

    def test_fetch_dex_live_retries_on_remote_disconnected_and_caches_3s(self):
        tok = "TokRetryCache111"
        v1_payload = [{"baseToken": {"address": tok}, "priceUsd": "0.1234", "liquidity": {"usd": 45000}}]
        calls = []

        def fake_open_url(req, timeout=None):
            calls.append((req.full_url, timeout))
            if len(calls) == 1:
                raise http.client.RemoteDisconnected("Remote end closed connection without response")
            return _FakeResp(v1_payload)

        with mock.patch.object(http_client, "open_url", side_effect=fake_open_url), \
             mock.patch.object(http_client, "reset_session") as reset_m:
            r1 = ui._fetch_dex_live([tok])
            r2 = ui._fetch_dex_live([tok])  # hits 3s micro-cache

        self.assertEqual(len(calls), 2)
        self.assertIn("/tokens/v1/solana/", calls[0][0])
        self.assertIn("/tokens/v1/solana/", calls[1][0])
        reset_m.assert_called_once()
        self.assertAlmostEqual(r1[tok]["px"], 0.1234)
        self.assertAlmostEqual(r2[tok]["px"], 0.1234)

    def test_fetch_dex_live_falls_back_from_v1_to_latest_endpoint(self):
        tok = "TokFallbackEp222"
        latest_payload = {"pairs": [{"baseToken": {"address": tok}, "priceUsd": "0.55", "liquidity": {"usd": 30000}}]}
        urls = []

        def fake_open_url(req, timeout=None):
            urls.append(req.full_url)
            if "/tokens/v1/solana/" in req.full_url:
                raise TimeoutError("read timeout")
            return _FakeResp(latest_payload)

        with mock.patch.object(http_client, "open_url", side_effect=fake_open_url):
            res = ui._fetch_dex_live([tok])

        self.assertEqual(len(urls), 2)
        self.assertIn("/tokens/v1/solana/", urls[0])
        self.assertIn("/latest/dex/tokens/", urls[1])
        self.assertAlmostEqual(res[tok]["px"], 0.55)

    def test_open_command_sends_typing_action_best_effort(self):
        events = []

        def fake_typing(action="typing", chat_id=None):
            events.append(("typing", action))

        def fake_build():
            events.append(("build_open", None))
            return "⏳ <b>APERTE</b>", {"inline_keyboard": []}

        with mock.patch.object(pt, "TG_CHAT_ID", "12345"), \
             mock.patch.object(pt, "send_chat_action", side_effect=fake_typing), \
             mock.patch.object(ui, "build_w2_open_message", side_effect=fake_build), \
             mock.patch.object(pt, "send_telegram", side_effect=lambda txt, **kw: events.append(("send", txt))), \
             mock.patch.object(pt, "maybe_run_daily_backup"), \
             mock.patch.object(pt, "_tg_get_updates", return_value=[
                 {"update_id": 1, "message": {"chat": {"id": 12345}, "text": "/open"}},
             ]):
            pt.poll_telegram_commands(None, {}, time.time(), 0)

        self.assertEqual(events[0], ("typing", "typing"))
        self.assertEqual(events[1], ("build_open", None))
        self.assertEqual(events[2][0], "send")

        # send_chat_action itself must never raise even on network timeout
        with mock.patch.object(pt, "TG_BOT_TOKEN", "dummy"), \
             mock.patch.object(pt, "TG_CHAT_ID", "12345"), \
             mock.patch.object(http_client, "open_url", side_effect=TimeoutError("tg timeout")):
            pt.send_chat_action("typing")


if __name__ == "__main__":
    unittest.main()
