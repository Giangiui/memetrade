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


def _import_alpha_listener():
    if "telethon" not in sys.modules:
        try:
            importlib.import_module("telethon")
        except ModuleNotFoundError:
            telethon_mod = types.ModuleType("telethon")
            telethon_mod.TelegramClient = object
            telethon_mod.events = types.SimpleNamespace(NewMessage=object, MessageEdited=object)
            sessions_mod = types.ModuleType("telethon.sessions")
            sessions_mod.StringSession = object
            sys.modules.update({"telethon": telethon_mod, "telethon.sessions": sessions_mod})
    return importlib.import_module("alpha_listener")


class TestAlphaRacesAndExits(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)

    def test_snowiper_decimal_score(self) -> None:
        al = _import_alpha_listener()
        sm = al.parse_snowiper_meta("SN0WIPER RADAR\nScore 78.5/100\nTop10 21.5% | Dev 1.2% | Smart Wallet 3")
        self.assertEqual(sm["snow_score"], 78.5)

    def test_veritas_edit_before_insert_is_merged(self) -> None:
        import asyncio

        al = _import_alpha_listener()
        with mock.patch.object(al, "DB_PATH", os.path.join(self._tmpdir.name, "alpha_calls.db")):
            conn = al.init_db()
        self.addCleanup(conn.close)
        al._PENDING_VER_EDITS[(-100, 42)] = (time.time(), {"ver_top10": 12.0, "ver_dev_linked": 0.0, "ver_tax": 0})
        with mock.patch.object(al, "LATENCY_DELAY_SEC", 0.0), \
             mock.patch.object(al, "jupiter_quote", return_value={"outAmount": "1000", "priceImpactPct": "0.01"}), \
             mock.patch.object(al, "fetch_dexscreener", return_value={"symbol": "V", "dex": "pumpswap", "px": 1.0, "liq": 15000.0, "mc": 30000.0, "vol5": 1.0}), \
             mock.patch.object(al, "fetch_rugcheck", return_value=(5.0, "")):
            asyncio.run(al.handle_mint(conn, -100, 42, 7, "veritas", "MintVer1111111111111111111111111111111111", time.time(),
                                       ver_meta={"ver_top10": None, "ver_dev_linked": None, "ver_bundler": 9.0, "ver_tax": 0}))
        row = conn.execute("SELECT ver_top10, ver_dev_linked, ver_bundler FROM calls WHERE msg_id=42").fetchone()
        self.assertEqual(row, (12.0, 0.0, 9.0))
        self.assertNotIn((-100, 42), al._PENDING_VER_EDITS)

    def _paper(self):
        import alpha_paper_wallet as apw

        for name, val in (("PAPER_DB", "alpha_paper.db"), ("CALLS_DB", "alpha_calls.db")):
            p = mock.patch.object(apw, name, os.path.join(self._tmpdir.name, val))
            p.start()
            self.addCleanup(p.stop)
        for name, val in (("notify", None), ("get_grads_1h", 30), ("calc_jup_rt_spread_pct", 1.0), ("_record_alpha_near_miss", None)):
            p = mock.patch.object(apw, name, return_value=val)
            p.start()
            self.addCleanup(p.stop)
        pconn = apw.init_paper_db()
        self.addCleanup(pconn.close)
        return apw, pconn

    def test_veritas_call_waits_for_metadata(self) -> None:
        apw, pconn = self._paper()
        cconn = sqlite3.connect(apw.CALLS_DB)
        cconn.execute(
            "CREATE TABLE calls (id INTEGER PRIMARY KEY, call_ts REAL, sender_id INTEGER, sender_username TEXT, "
            "is_top_caller INTEGER, mint TEXT, symbol TEXT, dex TEXT, entry_jup_ok INTEGER, entry_tok_raw INTEGER, "
            "entry_price_impact REAL, entry_liq REAL, entry_mc REAL, rc_score REAL, ver_top10 REAL, ver_bundler REAL, "
            "ver_dev_linked REAL, ver_tax INTEGER)"
        )
        cconn.execute(
            "INSERT INTO calls VALUES (1, ?, 7, 'veritas', 0, 'MintV', 'V', 'pumpswap', 1, 1000, 1.0, 15000, 30000, 5, "
            "NULL, NULL, NULL, 0)", (time.time(),)
        )
        cconn.commit()
        apw.set_meta(pconn, "last_call_id", "0")

        apw.poll_new_calls(pconn)
        self.assertEqual(apw.get_meta(pconn, "last_call_id"), "0")
        self.assertEqual(pconn.execute("SELECT COUNT(*) FROM positions").fetchone()[0], 0)

        # Veritas' edit lands: the call qualifies for PTP and the clean wallets
        cconn.execute("UPDATE calls SET ver_top10=10, ver_bundler=5, ver_dev_linked=0 WHERE id=1")
        cconn.commit()
        cconn.close()
        apw.poll_new_calls(pconn)
        self.assertEqual(apw.get_meta(pconn, "last_call_id"), "1")
        wallets = {r[0] for r in pconn.execute("SELECT wallet FROM positions")}
        self.assertEqual(wallets, {"W_VERITAS_PTP", "W_VERITAS_CLEAN", "W_VERITAS_BE", "W_VERITAS_FAST"})

    def _open_snow(self, pconn, age_sec: float, last_mult: float) -> int:
        cur = pconn.execute(
            "INSERT INTO positions (wallet, call_id, entry_ts, caller, mint, symbol, entry_tok_raw, size_eur, "
            "last_mult, last_check_ts) VALUES ('W_SNOW_S70_20', "
            "(SELECT COALESCE(MAX(call_id), 0) + 1 FROM positions), ?, 'sn0wiper', 'MintS', 'S', 1000, 10.0, ?, 0)",
            (time.time() - age_sec, last_mult),
        )
        pconn.commit()
        return cur.lastrowid

    def test_time_exit_without_quote(self) -> None:
        apw, pconn = self._paper()
        rug = self._open_snow(pconn, 7300, 1.2)
        with mock.patch.object(apw.pt, "jupiter_quote_ex", return_value=(None, "no_route", "NO_ROUTE")), \
             mock.patch.object(apw, "_dex_pairs", return_value=[]):
            apw.check_open_positions(pconn)
        self.assertEqual(
            pconn.execute("SELECT status, exit_reason, exit_mult, pnl_eur FROM positions WHERE id=?", (rug,)).fetchone(),
            ("CLOSED", "TIME_2H", 0.0, -10.0),
        )

        # Transient failure: retried within the grace window, then closed at last_mult
        pending = self._open_snow(pconn, 7300, 1.2)
        late = self._open_snow(pconn, 7200 + apw.TIME_EXIT_GRACE_SEC + 60, 1.2)
        with mock.patch.object(apw.pt, "jupiter_quote_ex", return_value=(None, "transient", "HTTP 429")):
            apw.check_open_positions(pconn)
        self.assertEqual(pconn.execute("SELECT status FROM positions WHERE id=?", (pending,)).fetchone()[0], "OPEN")
        self.assertEqual(
            pconn.execute("SELECT status, exit_mult, pnl_eur FROM positions WHERE id=?", (late,)).fetchone(),
            ("CLOSED", 1.2, 2.0),
        )


class TestAlphaVerified(unittest.TestCase):
    MINT = "MintAlpha111111111111111111111111111111111"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.al = _import_alpha_listener()
        p = mock.patch.object(self.al, "DB_PATH", os.path.join(self.tmp, "alpha_calls.db"))
        p.start()
        self.addCleanup(p.stop)
        self.conn = self.al.init_db()
        self.addCleanup(self.conn.close)

    def _quote_mocks(self, delay: float = 0.0):
        def slow_quote(*a):
            time.sleep(delay)
            return {"outAmount": "1000", "priceImpactPct": "0.01"}
        return (
            mock.patch.object(self.al, "LATENCY_DELAY_SEC", 0.0),
            mock.patch.object(self.al, "jupiter_quote", side_effect=slow_quote),
            mock.patch.object(self.al, "fetch_dexscreener", return_value={"symbol": "A", "dex": "pumpswap", "px": 1.0, "liq": 9000.0, "mc": 9000.0, "vol5": 1.0}),
            mock.patch.object(self.al, "fetch_rugcheck", return_value=(1.0, "")),
        )

    def test_concurrent_duplicate_call_is_stored_once(self) -> None:
        import asyncio

        async def both():
            await asyncio.gather(
                self.al.handle_mint(self.conn, -5, 1, 7, "sn0wiper", self.MINT, time.time()),
                self.al.handle_mint(self.conn, -5, 2, 7, "sn0wiper", self.MINT, time.time()),
            )

        a, b, c, d = self._quote_mocks(delay=0.05)
        with a, b, c, d:
            asyncio.run(both())
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 1)
        self.assertEqual(self.al._INFLIGHT, set())

    def test_restart_does_not_reopen_finished_calls(self) -> None:
        self.conn.execute(
            "INSERT INTO calls(call_ts, chat_id, msg_id, sender_username, mint, status) VALUES (?, -5, 1, 'sn0wiper', ?, 'DONE')",
            (time.time() - 3 * 3600, self.MINT),
        )
        self.conn.commit()
        self.al.init_db().close()
        self.assertEqual(self.conn.execute("SELECT status FROM calls").fetchone()[0], "DONE")

    def test_milestones_after_downtime_stay_empty(self) -> None:
        import asyncio

        self.conn.execute(
            "INSERT INTO calls(call_ts, chat_id, msg_id, sender_username, mint, entry_jup_ok, entry_tok_raw, last_check_ts) "
            "VALUES (?, -5, 1, 'someone', ?, 1, 1000, 0)",
            (time.time() - 10 * 3600, self.MINT),
        )
        self.conn.commit()

        class Stop(Exception):
            pass

        with mock.patch.object(self.al, "jupiter_quote", return_value={"outAmount": "43200000"}), \
             mock.patch.object(self.al.asyncio, "sleep", side_effect=Stop()):
            with self.assertRaises(Stop):
                asyncio.run(self.al.tracker_loop(self.conn))
        row = self.conn.execute("SELECT m5_mult, h2_mult, h4_mult, peak_mult FROM calls").fetchone()
        self.assertEqual(row, (None, None, None, 2.0))

    def test_tracker_rugged_pool_is_zero_not_stale_price(self) -> None:
        import asyncio

        for msg_id, dex in ((1, "pumpswap"), (2, "")):
            self.conn.execute(
                "INSERT INTO calls(call_ts, chat_id, msg_id, sender_username, mint, dex, entry_jup_ok, entry_tok_raw, "
                "entry_px_dex, last_check_ts) VALUES (?, -5, ?, 'someone', ?, ?, 1, 1000, 1.0, 0)",
                (time.time() - 600, msg_id, f"{self.MINT[:-1]}{msg_id}", dex),
            )
        self.conn.commit()

        class Stop(Exception):
            pass

        stale = {"symbol": "A", "dex": "pumpswap", "px": 0.8, "liq": 120.0, "mc": 1.0, "vol5": 0.0}
        with mock.patch.object(self.al, "jupiter_quote", return_value=None), \
             mock.patch.object(self.al, "fetch_dexscreener", return_value=stale), \
             mock.patch.object(self.al.asyncio, "sleep", side_effect=Stop()):
            with self.assertRaises(Stop):
                asyncio.run(self.al.tracker_loop(self.conn))
        got = dict(self.conn.execute("SELECT msg_id, last_mult FROM calls").fetchall())
        self.assertEqual(got, {1: 0.0, 2: 0.8})  # pool call -> 0x; bonding-curve call keeps the DexScreener ratio

    def test_dexscreener_uses_pairs_of_the_mint(self) -> None:
        pairs = {"pairs": [
            {"chainId": "solana", "baseToken": {"address": "Other"}, "quoteToken": {"address": self.MINT},
             "priceUsd": "99", "liquidity": {"usd": 1e7}},
            {"chainId": "solana", "baseToken": {"address": self.MINT, "symbol": "A"}, "priceUsd": "0.5",
             "liquidity": {"usd": 5000}, "dexId": "pumpswap"},
        ]}
        with mock.patch.object(self.al, "http_get_json", return_value=pairs):
            self.assertEqual(self.al.fetch_dexscreener(self.MINT)["px"], 0.5)

    def test_paper_failed_quote_keeps_check_due_and_null_last_mult(self) -> None:
        import alpha_paper_wallet as apw

        for name, val in (("PAPER_DB", os.path.join(self.tmp, "alpha_paper.db")),):
            p = mock.patch.object(apw, name, val)
            p.start()
            self.addCleanup(p.stop)
        pconn = apw.init_paper_db()
        self.addCleanup(pconn.close)
        pconn.execute(
            "INSERT INTO positions (wallet, call_id, entry_ts, mint, entry_tok_raw, size_eur, last_mult, last_check_ts) "
            "VALUES ('W_SNOW_S70_20', 1, ?, 'MintS', 1000, 10.0, NULL, 0)", (time.time() - 600,)
        )
        pconn.commit()
        with mock.patch.object(apw.pt, "jupiter_quote_ex", return_value=(None, "transient", "HTTP 429")):
            apw.check_open_positions(pconn)
        self.assertEqual(pconn.execute("SELECT status, last_check_ts, last_mult FROM positions").fetchone(), ("OPEN", 0.0, None))

    def test_paper_near_miss_keeps_entry_price(self) -> None:
        import alpha_paper_wallet as apw

        ticks = os.path.join(self.tmp, "wave2_ticks.db")
        r = {"call_ts": time.time(), "entry_price_impact": 3.0, "entry_liq": 9000.0, "mint": "MintNm",
             "symbol": "N", "entry_px_dex": 0.0042}
        with mock.patch.object(apw, "TICKS_DB", ticks):
            apw._record_alpha_near_miss("SNOW", "IMP_2_5_TO_4", r)
        c = sqlite3.connect(ticks)
        self.assertEqual(c.execute("SELECT entry_px FROM near_miss").fetchone()[0], 0.0042)
        c.close()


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
