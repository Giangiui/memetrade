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


class TestHttpResilience(unittest.TestCase):
    def test_tick_logger_skips_failed_chunk(self) -> None:
        import tick_logger

        toks = [f"T{i:02d}" for i in range(30)]  # 2 chunks: 25 + 5
        pair = lambda t: {"chainId": "solana", "baseToken": {"address": t}, "priceUsd": "1.5",
                          "liquidity": {"usd": 1000}, "volume": {"m5": 10}, "txns": {"m5": {"buys": 1, "sells": 1}}}

        def chunk_ok_second(chunk):
            if chunk[0] == "T00":
                raise TimeoutError("timed out")
            return {"pairs": [pair(t) for t in chunk]}

        with mock.patch.object(tick_logger, "_fetch_chunk", side_effect=chunk_ok_second):
            out = tick_logger.fetch_dexscreener(toks)
        self.assertEqual(sorted(out), toks[25:])
        self.assertAlmostEqual(out["T25"]["price_usd"], 1.5)

        with mock.patch.object(tick_logger, "_fetch_chunk", side_effect=TimeoutError("down")):
            with self.assertRaises(TimeoutError):
                tick_logger.fetch_dexscreener(toks)

    def _collector_db(self):
        import collector

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.object(collector, "DB_PATH", os.path.join(tmp.name, "memecoins.db"))
        patch.start()
        self.addCleanup(patch.stop)
        conn = collector.init_db()
        self.addCleanup(conn.close)
        return collector, conn

    def test_boost_update_without_matches_releases_write_lock(self) -> None:
        collector, conn = self._collector_db()
        resp = mock.Mock(status_code=200)
        resp.json.return_value = [{"chainId": "solana", "tokenAddress": "NotTracked111", "totalAmount": 10}]
        with mock.patch.object(collector.session, "get", return_value=resp):
            self.assertEqual(collector.update_boost_flags(conn, "2026-12-22T00:00:00+00:00"), 0)
        self.assertFalse(conn.in_transaction)

    def test_silent_ws_is_reconnected_with_fallback_until_a_migration(self) -> None:
        collector, conn = self._collector_db()
        app = mock.Mock()
        now = time.time()
        state = {"connected": True, "down_since": now - 3600, "fallback_active": False,
                 "connected_since": now - 700, "last_migration_ts": now - 650, "stalled": False, "app": app}
        with mock.patch.dict(collector._ws_state, state), \
             mock.patch.object(collector, "_notify_tg"), \
             mock.patch.object(collector, "fetch_geckoterminal_pumpswap_fallback", return_value=0) as gecko, \
             mock.patch.object(collector, "fetch_latest_solana_tokens", return_value=[]), \
             mock.patch.object(collector, "update_boost_flags", return_value=0), \
             mock.patch.object(collector, "run_rugcheck_t0", return_value=0):
            collector.collect_cycle(conn)
            app.close.assert_called_once()
            gecko.assert_called_once()
            self.assertTrue(collector._ws_state["stalled"] and collector._ws_state["fallback_active"])
            # reconnected but still no migration: fallback keeps running
            collector._ws_state.update(connected=True, connected_since=time.time())
            collector.collect_cycle(conn)
            self.assertEqual(gecko.call_count, 2)
            # first migration after the stall closes the episode
            collector._note_migration("MintAfterStall111111111111111111111111111")
            self.assertFalse(collector._ws_state["stalled"] or collector._ws_state["fallback_active"])
        while not collector.migration_queue.empty():
            collector.migration_queue.get_nowait()

    def test_rugcheck_429_keeps_attempts(self) -> None:
        collector, conn = self._collector_db()
        conn.execute(
            "INSERT INTO tokens(token_address, first_seen_utc, last_seen_utc, source, status) "
            "VALUES('Tok429', '2026-12-22T00:00:00+00:00', '2026-12-22T00:00:00+00:00', 'pumpfun_grad', 'active')"
        )
        conn.commit()
        with mock.patch.object(collector.session, "get", return_value=mock.Mock(status_code=429)), \
             mock.patch.object(collector.time, "sleep"):
            self.assertEqual(collector.run_rugcheck_t0(conn), 0)
        attempts, checked = conn.execute(
            "SELECT rugcheck_attempts, rugcheck_checked FROM tokens WHERE token_address='Tok429'"
        ).fetchone()
        self.assertEqual((attempts, checked), (0, 0))


class TestCollectorData(unittest.TestCase):
    def setUp(self) -> None:
        import collector

        self.col = collector
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = mock.patch.object(collector, "DB_PATH", os.path.join(tmp.name, "memecoins.db"))
        p.start()
        self.addCleanup(p.stop)
        self.conn = collector.init_db()
        self.addCleanup(self.conn.close)

    def _token(self, addr: str, **cols) -> None:
        base = {"first_seen_utc": "2026-12-22T00:00:00+00:00", "last_seen_utc": "2026-12-22T00:00:00+00:00",
                "source": "dexscreener_profile", "status": "active"}
        base.update(cols)
        keys = ", ".join(["token_address", *base])
        self.conn.execute(f"INSERT INTO tokens({keys}) VALUES ({', '.join('?' * (len(base) + 1))})", (addr, *base.values()))
        self.conn.commit()

    def _row(self, addr: str, cols: str):
        return self.conn.execute(f"SELECT {cols} FROM tokens WHERE token_address=?", (addr,)).fetchone()

    def _rugcheck(self, payload) -> None:
        resp = mock.Mock(status_code=200)
        resp.json.return_value = payload
        with mock.patch.object(self.col.session, "get", return_value=resp), mock.patch.object(self.col.time, "sleep"):
            self.col.run_rugcheck_t0(self.conn)

    def test_rugcheck_partial_report_is_not_revoked(self) -> None:
        self._token("TokRcEmpty")
        self._rugcheck({"score": 1})
        self.assertEqual(self._row("TokRcEmpty", "rugcheck_checked, rugcheck_attempts, mint_revoked"), (0, 1, None))

    def test_rugcheck_full_report_and_all_risks_kept(self) -> None:
        self._token("TokRcFull")
        risks = [{"name": f"r{i}"} for i in range(7)] + [{"name": "Creator history of rugged tokens"}]
        self._rugcheck({"score": 3, "token": {"mintAuthority": None, "freezeAuthority": "Frz111"}, "risks": risks})
        checked, mint, freeze, rs = self._row("TokRcFull", "rugcheck_checked, mint_revoked, freeze_revoked, risks_summary")
        self.assertEqual((checked, mint, freeze), (1, 1, 0))
        self.assertIn("Creator history of rugged tokens", rs)

    def test_graduation_revives_pre_profiled_token(self) -> None:
        self._token("TokGrad", status="dead", next_snapshot_at=9_999_999_999)
        self.col.migration_queue.put("TokGrad")
        self.col.drain_migration_queue(self.conn, "2026-12-22T01:00:00+00:00")
        self.assertEqual(self._row("TokGrad", "source, status, next_snapshot_at, last_seen_utc"),
                         ("pumpfun_grad", "active", 0, "2026-12-22T01:00:00+00:00"))

    def test_first_boost_refreshes_last_seen_and_snapshot(self) -> None:
        self._token("TokBoost", next_snapshot_at=9_999_999_999)
        resp = mock.Mock(status_code=200)
        resp.json.return_value = [{"chainId": "solana", "tokenAddress": "TokBoost", "totalAmount": 50}]
        with mock.patch.object(self.col.session, "get", return_value=resp):
            self.col.update_boost_flags(self.conn, "2026-12-22T06:00:00+00:00")
        self.assertEqual(self._row("TokBoost", "has_boost, first_boost_utc, last_seen_utc, next_snapshot_at"),
                         (1, "2026-12-22T06:00:00+00:00", "2026-12-22T06:00:00+00:00", 0))

    def _snapshot_cycle(self, answer) -> None:
        resp = mock.Mock(status_code=200)
        resp.raise_for_status.return_value = None
        resp.json.return_value = answer
        self.conn.execute("UPDATE tokens SET next_snapshot_at = 0")
        self.conn.commit()
        with mock.patch.dict(self.col._ws_state, {"connected": True}), \
             mock.patch.object(self.col, "fetch_latest_solana_tokens", return_value=[]), \
             mock.patch.object(self.col, "update_boost_flags", return_value=0), \
             mock.patch.object(self.col, "run_rugcheck_t0", return_value=0), \
             mock.patch.object(self.col.session, "get", return_value=resp):
            self.col.collect_cycle(self.conn)

    def test_token_dies_only_after_three_consecutive_misses(self) -> None:
        self._token("TokMiss", first_seen_utc="2026-12-21T00:00:00+00:00")
        self._snapshot_cycle({"error": "rate limited"})  # not a list: no verdict at all
        self.assertEqual(self._row("TokMiss", "status, dex_miss_count"), ("active", 0))
        for n in (1, 2):
            self._snapshot_cycle([])
            self.assertEqual(self._row("TokMiss", "status, dex_miss_count"), ("active", n))
        self._snapshot_cycle([])
        self.assertEqual(self._row("TokMiss", "status, dex_miss_count"), ("dead", 3))

    def test_profiles_outage_does_not_stop_snapshots(self) -> None:
        self._token("TokLive", first_seen_utc="2026-12-21T00:00:00+00:00")
        pair = {"baseToken": {"address": "TokLive", "symbol": "L"}, "priceUsd": "1.0", "liquidity": {"usd": 9000},
                "volume": {"m5": 100, "h1": 1000}, "txns": {"m5": {"buys": 3, "sells": 2}, "h1": {"buys": 9, "sells": 9}}}
        resp = mock.Mock(status_code=200)
        resp.raise_for_status.return_value = None
        resp.json.return_value = [pair]
        with mock.patch.dict(self.col._ws_state, {"connected": True}), \
             mock.patch.object(self.col, "fetch_latest_solana_tokens", side_effect=RuntimeError("HTTP 503")), \
             mock.patch.object(self.col, "update_boost_flags", return_value=0), \
             mock.patch.object(self.col, "run_rugcheck_t0", return_value=0), \
             mock.patch.object(self.col.session, "get", return_value=resp):
            self.col.collect_cycle(self.conn)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM snapshots WHERE token_address='TokLive'").fetchone()[0], 1)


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
