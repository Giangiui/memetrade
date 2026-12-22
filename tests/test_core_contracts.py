import glob
import importlib
import os
import py_compile
import sqlite3
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)


class TestRepoIntegrity(unittest.TestCase):
    def test_all_root_python_files_compile(self) -> None:
        py_files = sorted(glob.glob(os.path.join(ROOT_DIR, "*.py")))
        self.assertGreater(len(py_files), 10)
        for path in py_files:
            with self.subTest(file=os.path.basename(path)):
                py_compile.compile(path, doraise=True)

    def test_no_sensitive_files_tracked_in_git(self) -> None:
        if not os.path.isdir(os.path.join(ROOT_DIR, ".git")):
            self.skipTest("Not running inside a git working tree")
        out = subprocess.check_output(
            ["git", "-C", ROOT_DIR, "ls-files"],
            text=True,
        )
        forbidden_suffixes = (".env", ".db", ".db-wal", ".db-shm", ".sqlite", ".lock", ".log", ".session")
        bad = [
            line for line in out.splitlines()
            if line.strip().endswith(forbidden_suffixes)
        ]
        self.assertEqual(bad, [], f"Sensitive/runtime files tracked in git: {bad}")

    def test_wallets_config_invariants(self) -> None:
        import wallets_config

        wallets = wallets_config.WALLETS
        self.assertGreater(len(wallets), 0)
        keys = [w["key"] for w in wallets]
        db_names = [os.path.basename(w["db"]) for w in wallets]
        offsets = [w["tick_offset"] for w in wallets]

        self.assertEqual(len(keys), len(set(keys)), "Duplicate wallet keys")
        self.assertEqual(len(db_names), len(set(db_names)), "Duplicate wallet DB filenames")
        self.assertEqual(len(offsets), len(set(offsets)), "Duplicate tick_offset values")
        for w in wallets:
            self.assertIn(w["category"], ("BREAKOUT", "CONFIRM", "BOOST", "FRENZY"))
            self.assertIsInstance(w["active"], bool)


class TestSignalAndParsers(unittest.TestCase):
    def test_check_n1_signal_valid_and_rejections(self) -> None:
        import paper_trader as pt

        now_ts = time.time()
        start_ts = now_ts - 3600.0
        base_series = [
            {"ts": now_ts - 180.0, "px": 1.00, "liq": 30000.0, "vol5": 2000.0, "txns5": 20, "buys5": 12},
            {"ts": now_ts - 120.0, "px": 1.02, "liq": 30000.0, "vol5": 2500.0, "txns5": 25, "buys5": 16},
            {"ts": now_ts - 60.0, "px": 1.04, "liq": 31000.0, "vol5": 3000.0, "txns5": 30, "buys5": 20},
            {"ts": now_ts - 10.0, "px": 1.07, "liq": 32000.0, "vol5": 5000.0, "txns5": 50, "buys5": 40},
        ]
        ok, sig = pt.check_n1_signal(base_series, start_ts, now_ts)
        self.assertTrue(ok)
        self.assertAlmostEqual(sig["buy_ratio"], 0.8)
        self.assertAlmostEqual(sig["avg_trade"], 100.0)

        # Reject short series
        ok_short, _ = pt.check_n1_signal(base_series[:3], start_ts, now_ts)
        self.assertFalse(ok_short)

        # Reject stale latest snapshot (> 180s)
        stale_series = [dict(x) for x in base_series]
        stale_series[-1]["ts"] = now_ts - 200.0
        ok_stale, _ = pt.check_n1_signal(stale_series, start_ts, now_ts)
        self.assertFalse(ok_stale)

        # Reject low buy ratio (< 0.65)
        weak_buy = [dict(x) for x in base_series]
        weak_buy[-1]["buys5"] = 20
        ok_weak, _ = pt.check_n1_signal(weak_buy, start_ts, now_ts)
        self.assertFalse(ok_weak)

    def test_alpha_listener_metadata_parsers(self) -> None:
        injected = {}
        try:
            if "telethon" not in sys.modules:
                try:
                    importlib.import_module("telethon")
                except ModuleNotFoundError:
                    telethon_mod = types.ModuleType("telethon")
                    telethon_mod.TelegramClient = object
                    telethon_mod.events = types.SimpleNamespace(NewMessage=object, MessageEdited=object)
                    sessions_mod = types.ModuleType("telethon.sessions")
                    sessions_mod.StringSession = object
                    injected["telethon"] = telethon_mod
                    injected["telethon.sessions"] = sessions_mod
                    sys.modules.update(injected)

            import alpha_listener

            snow_txt = (
                "SN0WIPER RADAR\n"
                "Score 78/100\n"
                "Top10 21.5% | Dev 1.2% | Smart Wallet 3\n"
                "Pool: PumpSwap"
            )
            sm = alpha_listener.parse_snowiper_meta(snow_txt)
            self.assertEqual(sm["snow_score"], 78.0)
            self.assertEqual(sm["snow_is_bc"], 0)
            self.assertAlmostEqual(sm["snow_top10"], 21.5)
            self.assertAlmostEqual(sm["snow_dev"], 1.2)
            self.assertEqual(sm["snow_sw"], 3)
            self.assertEqual(alpha_listener.parse_snowiper_meta("random message"), {})

            sample_mint = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
            ver_txt = (
                f"MC called at $42K\n"
                f"CA {sample_mint}\n"
                "Top10 19.5% | Bundler 8.0% | Bot 2.0% | Fresh 4.5%\n"
                "Dev-linked wallets 0.0% | Smart 2\n"
                "Image: Original"
            )
            mint_out, vm = alpha_listener.parse_veritas_meta(ver_txt)
            self.assertEqual(mint_out, sample_mint)
            self.assertAlmostEqual(vm["ver_top10"], 19.5)
            self.assertAlmostEqual(vm["ver_bundler"], 8.0)
            self.assertAlmostEqual(vm["ver_dev_linked"], 0.0)
            self.assertEqual(vm["ver_smart"], 2)
            self.assertEqual(vm["ver_tax"], 0)
            self.assertEqual(vm["ver_img_copies"], 0)

            summary_mint, summary_vm = alpha_listener.parse_veritas_meta(
                f"MC called at $50K\nLast 10 calls report feed\nCA {sample_mint}"
            )
            self.assertIsNone(summary_mint)
            self.assertEqual(summary_vm, {})
        finally:
            for k in injected:
                sys.modules.pop(k, None)

    def test_daily_report_parse_arg(self) -> None:
        import daily_report

        d_today, lbl_today, mode_today = daily_report._parse_arg("")
        self.assertIsNotNone(d_today)
        self.assertEqual(lbl_today, "oggi")
        self.assertEqual(mode_today, "all")

        d_grad, _, mode_grad = daily_report._parse_arg("2026-12-20 grad")
        self.assertEqual(d_grad.strftime("%Y-%m-%d"), "2026-12-20")
        self.assertEqual(mode_grad, "grad")

        d_bad, _, _ = daily_report._parse_arg("not-a-date")
        self.assertIsNone(d_bad)

    def test_sys_commands_sql_validation_blocks_writes(self) -> None:
        import sys_commands

        msg_multi = sys_commands.build_sql_message("w1 SELECT 1; DROP TABLE positions")
        self.assertIn("Bloccato", msg_multi)

        msg_del = sys_commands.build_sql_message("w1 DELETE FROM positions")
        self.assertIn("Bloccato", msg_del)

        msg_bad_db = sys_commands.build_sql_message("unknown_db SELECT 1")
        self.assertIn("Uso:", msg_bad_db)


class TestUiReporting(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name

    def test_escaped_fit_never_cuts_entities(self) -> None:
        import html as _html

        import sys_commands

        text = "\n".join(f"line {i} a&b <x>" for i in range(1000))
        out, trimmed = sys_commands._escaped_fit(text, 3400, keep_tail=True)
        self.assertTrue(trimmed)
        self.assertLessEqual(len(out), 3400)
        self.assertTrue(out.endswith("line 999 a&amp;b &lt;x&gt;"))
        self.assertEqual(_html.unescape(out), "\n".join(f"line {i} a&b <x>" for i in range(1000 - len(out.splitlines()), 1000)))

    def test_alpha_room_excludes_snow_and_veritas(self) -> None:
        import sys_commands

        db = os.path.join(self.tmp, "alpha_calls.db")
        c = sqlite3.connect(db)
        c.execute("CREATE TABLE calls (id INTEGER PRIMARY KEY, sender_username TEXT, is_top_caller INTEGER, "
                  "peak_mult REAL, m30_mult REAL)")
        c.executemany("INSERT INTO calls(sender_username, is_top_caller, peak_mult, m30_mult) VALUES (?,?,?,?)",
                      [("alice", 1, 2.5, 1.1), ("veritas", 0, 9.0, 1.0), ("sn0wiper", 0, 9.0, 1.0), ("bob", 0, 1.0, 1.0)])
        c.commit()
        c.close()
        real_connect = sqlite3.connect
        with mock.patch.object(sys_commands.os.path, "exists", return_value=True), \
             mock.patch.object(sys_commands.sqlite3, "connect", side_effect=lambda *a, **k: real_connect(db)):
            msg = sys_commands.build_alpha_top_message()
        self.assertIn("Totale: <b>2</b> call", msg)
        self.assertNotIn("veritas", msg)
        self.assertIn("&gt;=2x", msg)

    def test_tp_hit_rate_counts_every_target_exit(self) -> None:
        import sys_commands

        rows = [{"status": "CLOSED", "pnl_eur": 15.0, "exit_reason": r, "call_id": i}
                for i, r in enumerate(("TP_2_5X", "TP1_TP2_5X", "TP2_TP2_5X", "SL_25"))]
        card, _ = sys_commands._alpha_wallet_card(rows, "S", sys_commands.SNOW_TP_REASONS, "TP2.5x", show_be=False)
        self.assertIn("TP2.5x <b>3/4</b>", "\n".join(card))

    def test_latency_counts_moonbag_sells_and_true_median(self) -> None:
        import sys_commands

        c = sqlite3.connect(os.path.join(self.tmp, "wave2_latency.db"))
        c.execute("CREATE TABLE latency_logs (side TEXT, q0_impact_pct REAL, slippage_3s_pct REAL)")
        c.executemany("INSERT INTO latency_logs VALUES (?,?,?)", [("SELL", 1.0, 1.0), ("MB75", 1.0, 2.0)])
        c.commit()
        c.close()
        with mock.patch.object(sys_commands, "BASE_DIR", self.tmp):
            msg = sys_commands.build_latency_message()
        self.assertIn("<b>SELL</b> (N=2)", msg)
        self.assertIn("med <code>+1.50%</code>", msg)

    def test_rome_day_follows_dst(self) -> None:
        import wave2_ui
        from datetime import datetime, timezone

        july_noon_utc = datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc).timestamp()
        start, end, _ = wave2_ui._today_bounds(july_noon_utc)
        self.assertEqual(start, datetime(2026, 7, 14, 22, 0, tzinfo=timezone.utc).timestamp())  # 00:00 CEST
        self.assertEqual(end - start, 86400)

    def test_wallet_today_counts_active_wallets_only(self) -> None:
        import wallets_config
        import wave2_ui

        now = time.time()
        closed = lambda: {"exists": True, "cash": 1000.0, "open": [], "first_ts": now,
                          "closed": [{"pnl_eur": 1.0, "exit_ts": now - 60}]}
        n_active = sum(1 for w in wallets_config.WALLETS if w.get("active", True))
        with mock.patch.object(wave2_ui, "_load_wallet_data", side_effect=lambda db: closed()):
            msg = wave2_ui.build_w2_wallet_message()
        self.assertIn(f"Oggi: <b>{n_active:+.2f}€</b>", msg)

    def test_unreadable_wallet_db_does_not_break_views(self) -> None:
        import wave2_ui

        bad = os.path.join(self.tmp, "bad.db")
        with open(bad, "wb") as f:
            f.write(b"not a database" * 100)
        self.assertFalse(wave2_ui._load_wallet_data(bad)["exists"])

    def test_disk_skips_vanished_files_and_callbacks_fit(self) -> None:
        import sys_commands

        keep = os.path.join(self.tmp, "a.db")
        open(keep, "wb").close()
        with mock.patch.object(sys_commands.glob, "glob", return_value=[keep, os.path.join(self.tmp, "gone.db-wal")]):
            self.assertIn("a.db", sys_commands.build_disk_message())
        _, mk = sys_commands.build_alpha_view("group", "é" * 30)
        for row in mk["inline_keyboard"]:
            for b in row:
                self.assertLessEqual(len(b["callback_data"].encode("utf-8")), 64)


class TestWave2TransactionsAndResilience(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmpdir.name, "wallet.db")
        import wave2_trader as w2

        self.w2 = w2
        self.conn = w2.init_wallet_db(self.db_path)
        self.wcfg = {"key": "TEST_W", "category": "FRENZY", "moonbag": True}

    def tearDown(self) -> None:
        for k in list(self.w2._CLOSE_RETRY_STATE.keys()):
            if k[0] == "TEST_W":
                self.w2._CLOSE_RETRY_STATE.pop(k, None)
        self.conn.close()
        self._tmpdir.cleanup()

    def test_open_atomic_and_wallet_tx_rollback(self) -> None:
        now_ts = time.time()
        pos_id = self.w2._open_position_atomic(
            self.conn, "MintTest111111111111111111111111111111111111", "TEST",
            now_ts, now_ts + 900, 10.0, 0.001, 10_000_000_000,
            25000.0, 20000.0, 80.0, 0.65, 12.0, 0.5, 10, 15000.0, 2.0,
        )
        self.assertIsNotNone(pos_id)
        self.assertAlmostEqual(self.w2.get_cash(self.conn), 990.0)

        # Duplicate token cannot be opened twice
        dup_id = self.w2._open_position_atomic(
            self.conn, "MintTest111111111111111111111111111111111111", "TEST",
            now_ts, now_ts + 900, 10.0, 0.001, 10_000_000_000,
            25000.0, 20000.0, 80.0, 0.65, 12.0, 0.5, 10, 15000.0, 2.0,
        )
        self.assertIsNone(dup_id)
        self.assertAlmostEqual(self.w2.get_cash(self.conn), 990.0)

        # Simulated failure inside _wallet_tx rolls back both cash and position updates
        with self.assertRaises(RuntimeError):
            with self.w2._wallet_tx(self.conn):
                self.w2.set_cash(self.conn, 123.0, commit=False)
                self.conn.execute("UPDATE positions SET status='CLOSED' WHERE id=?", (pos_id,))
                raise RuntimeError("simulated crash")

        self.assertAlmostEqual(self.w2.get_cash(self.conn), 990.0)
        st = self.conn.execute("SELECT status FROM positions WHERE id=?", (pos_id,)).fetchone()[0]
        self.assertEqual(st, "OPEN")

    def test_commit_close_prevents_double_credit_and_moonbag_75(self) -> None:
        now_ts = time.time()
        pos_id = self.w2._open_position_atomic(
            self.conn, "MintMb11111111111111111111111111111111111111", "MB",
            now_ts, now_ts + 900, 10.0, 0.001, 10_000_000,
            25000.0, 20000.0, 80.0, 0.65, 12.0, 0.5, 10, 15000.0, 2.0,
        )
        self.assertIsNotNone(pos_id)

        ok_mb = self.w2._apply_moonbag_75(self.conn, pos_id, 7_500_000, 12.0, now_ts + 21600)
        self.assertTrue(ok_mb)
        self.assertFalse(self.w2._apply_moonbag_75(self.conn, pos_id, 1_000_000, 1.0, now_ts + 21600))
        self.assertAlmostEqual(self.w2.get_cash(self.conn), 1002.0)

        ok_close = self.w2._commit_position_close(
            self.wcfg, self.conn, pos_id, "MintMb11111111111111111111111111111111111111",
            "MB", 10.0, 12.0, 5.0, 0.002, now_ts + 3600, "TIME_6H",
        )
        self.assertTrue(ok_close)
        # Second close attempt on the already-CLOSED position must fail and not double-credit cash
        self.assertFalse(
            self.w2._commit_position_close(
                self.wcfg, self.conn, pos_id, "MintMb11111111111111111111111111111111111111",
                "MB", 10.0, 12.0, 5.0, 0.002, now_ts + 3601, "TIME_6H",
            )
        )
        self.assertAlmostEqual(self.w2.get_cash(self.conn), 1007.0)
        out_eur, pnl_eur = self.conn.execute(
            "SELECT out_eur, pnl_eur FROM positions WHERE id=?", (pos_id,)
        ).fetchone()
        self.assertAlmostEqual(out_eur, 17.0)
        self.assertAlmostEqual(pnl_eur, 7.0)

    def test_close_full_position_defers_transient_errors_and_closes_confirmed_rug(self) -> None:
        now_ts = time.time()
        tok = "MintTransient1111111111111111111111111111111"
        pos_id = self.w2._open_position_atomic(
            self.conn, tok, "TRNS",
            now_ts - 900, now_ts, 10.0, 0.001, 10_000_000,
            25000.0, 20000.0, 80.0, 0.65, 12.0, 0.5, 10, 15000.0, 2.0,
        )
        row = self.conn.execute(
            "SELECT id, token, symbol, size_eur, entry_px, rem_token_raw, realized_eur FROM positions WHERE id=?",
            (pos_id,),
        ).fetchone()
        lat_conn = mock.MagicMock(spec=sqlite3.Connection)

        # Transient 429 must defer close rather than closing at 0 EUR
        with mock.patch.object(self.w2.pt, "jupiter_quote_ex", return_value=(None, "transient", "http_429")):
            closed = self.w2.close_full_position(self.wcfg, self.conn, lat_conn, row, now_ts, "TIME_15M")
        self.assertFalse(closed)
        status = self.conn.execute("SELECT status FROM positions WHERE id=?", (pos_id,)).fetchone()[0]
        self.assertEqual(status, "OPEN")
        self.assertIn(("TEST_W", pos_id), self.w2._CLOSE_RETRY_STATE)

        # Confirmed no_route with empty DexScreener pool closes cleanly as *_RUG
        self.w2._CLOSE_RETRY_STATE[("TEST_W", pos_id)]["next_retry_ts"] = 0.0
        with mock.patch.object(self.w2.pt, "jupiter_quote_ex", return_value=(None, "no_route", "NO_ROUTE")), \
             mock.patch.object(self.w2, "_fetch_dex_token_status", return_value=("empty", 0.0, 0.0)):
            closed_rug = self.w2.close_full_position(self.wcfg, self.conn, lat_conn, row, now_ts + 10.0, "TIME_15M")
        self.assertTrue(closed_rug)
        status_after, reason_after, out_after = self.conn.execute(
            "SELECT status, exit_reason, out_eur FROM positions WHERE id=?", (pos_id,)
        ).fetchone()
        self.assertEqual(status_after, "CLOSED")
        self.assertEqual(reason_after, "TIME_15M_RUG")
        self.assertAlmostEqual(out_after, 0.0)


if __name__ == "__main__":
    unittest.main()
