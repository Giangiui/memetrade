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


class TestTelegramUi(unittest.TestCase):
    def test_send_resends_plain_text_when_html_is_rejected(self) -> None:
        import io
        import urllib.error
        import urllib.parse

        import paper_trader as pt

        sent = []

        def fake_urlopen(req, timeout=0):
            sent.append(dict(urllib.parse.parse_qsl(req.data.decode("utf-8"))))
            if len(sent) == 1:
                raise urllib.error.HTTPError(
                    req.full_url, 400, "Bad Request", {},
                    io.BytesIO(b'{"ok":false,"description":"Bad Request: can\'t parse entities: Unsupported start tag"}'),
                )
            return io.BytesIO(b'{"ok":true}')

        with mock.patch.object(pt, "TG_BOT_TOKEN", "t"), mock.patch.object(pt, "TG_CHAT_ID", "1"), \
             mock.patch.object(pt.urllib.request, "urlopen", side_effect=fake_urlopen):
            pt.send_telegram("<b>Errore</b> <code>File <module> &amp; co</code>")
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0]["parse_mode"], "HTML")
        self.assertNotIn("parse_mode", sent[1])
        self.assertEqual(sent[1]["text"], "Errore File  & co")

    def _sql_db(self) -> str:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "w.db")
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE positions (id INTEGER PRIMARY KEY, pnl_eur REAL)")
        conn.execute("INSERT INTO positions VALUES (1, 2.5)")
        conn.commit()
        conn.close()
        return path

    def test_sql_authorizer_allows_reads_only(self) -> None:
        import sys_commands

        path = self._sql_db()
        with mock.patch.dict(sys_commands.DB_MAP, {"b6": path}):
            self.assertIn("2.5", sys_commands.build_sql_message("b6 SELECT pnl_eur FROM positions"))
            self.assertIn("pnl_eur", sys_commands.build_sql_message("b6 PRAGMA table_info(positions)"))
            self.assertIn("pnl_eur", sys_commands.build_sql_message(
                "b6 WITH x AS (SELECT * FROM positions) SELECT * FROM x"))
            for q in ("PRAGMA query_only = OFF", "PRAGMA integrity_check", "PRAGMA journal_mode = DELETE"):
                with self.subTest(q=q):
                    self.assertIn("not authorized", sys_commands.build_sql_message(f"b6 {q}"))

    def test_db_map_has_every_wallet(self) -> None:
        import sys_commands
        import wallets_config

        for w in wallets_config.WALLETS:
            self.assertEqual(sys_commands.DB_MAP[w["key"].lower()], w["db"])

    def test_storico_passes_wallet_argument(self) -> None:
        import paper_trader as pt
        import wave2_ui

        upd = [{"update_id": 5, "message": {"chat": {"id": 1}, "text": "/storico K2"}}]
        with mock.patch.object(pt, "TG_CHAT_ID", "1"), \
             mock.patch.object(pt, "_tg_get_updates", return_value=upd), \
             mock.patch.object(pt, "maybe_run_daily_backup"), \
             mock.patch.object(pt, "send_telegram"), \
             mock.patch.object(wave2_ui, "build_w2_history_page", return_value=("x", {})) as hist:
            pt.poll_telegram_commands(None, {}, time.time(), 0)
        hist.assert_called_once_with("k2", 0)


class TestPaperTraderOps(unittest.TestCase):
    def _http_error(self, code: int, body: bytes):
        import io
        import urllib.error

        return urllib.error.HTTPError("https://x", code, "err", {}, io.BytesIO(body))

    def _quote_kind(self, outcomes) -> str:
        import io

        import paper_trader as pt

        def fake(req, timeout=0):
            o = outcomes.pop(0)
            if isinstance(o, Exception):
                raise o
            return io.BytesIO(o)

        with mock.patch.object(pt, "_jup_cache_conn", return_value=None), \
             mock.patch.object(pt.time, "sleep"), \
             mock.patch.object(pt.urllib.request, "urlopen", side_effect=fake):
            q, kind, _ = pt.jupiter_quote_ex("MintA", pt.USDC_MINT, 1000, use_cache=False)
        self.assertIsNone(q)
        return kind

    def test_quote_no_route_needs_every_endpoint(self) -> None:
        def no_route():
            return self._http_error(400, b'{"error":"Could not find any route","errorCode":"COULD_NOT_FIND_ANY_ROUTE"}')

        # primary rate-limited twice, fallback says no route: transient, not a rug
        self.assertEqual(self._quote_kind([self._http_error(429, b""), self._http_error(429, b""), no_route()]), "transient")
        # both endpoints: no route
        self.assertEqual(self._quote_kind([no_route(), no_route()]), "no_route")
        # HTTP 200 without outAmount (error payload) on both: transient
        self.assertEqual(self._quote_kind([b'{"error":"busy"}', b'{"error":"busy"}']), "transient")

    def test_poll_error_backs_off(self) -> None:
        import paper_trader as pt

        with mock.patch.object(pt, "TG_BOT_TOKEN", "t"), mock.patch.object(pt, "TG_CHAT_ID", "1"), \
             mock.patch.object(pt.urllib.request, "urlopen", side_effect=OSError("network down")), \
             mock.patch.object(pt.time, "sleep") as sl:
            self.assertEqual(pt._tg_get_updates(0, poll_timeout=20), [])
        sl.assert_called_once_with(2)

    def test_restart_button_without_date_is_expired(self) -> None:
        import paper_trader as pt

        upd = [{"update_id": 9, "callback_query": {"id": "c", "data": "restart:confirm",
                                                    "message": {"chat": {"id": 1}, "message_id": 3, "date": 0}}}]
        with mock.patch.object(pt, "TG_CHAT_ID", "1"), mock.patch.object(pt, "_tg_get_updates", return_value=upd), \
             mock.patch.object(pt, "answer_callback_query"), mock.patch.object(pt, "edit_telegram_message"), \
             mock.patch.object(pt, "maybe_run_daily_backup"), mock.patch.object(pt.subprocess, "run") as run:
            pt.poll_telegram_commands(None, {}, time.time(), 0)
        run.assert_not_called()

    def test_failed_backup_releases_lock_and_is_retried(self) -> None:
        import paper_trader as pt

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        marker = os.path.join(tmp.name, ".last_backup_day")
        with mock.patch.object(pt, "BACKUP_STATE_FILE", marker), mock.patch.object(pt, "send_telegram"), \
             mock.patch.object(pt.os, "makedirs", side_effect=OSError("No space left on device")):
            pt.run_backup_task(is_auto=True)
        self.assertTrue(pt._get_backup_lock().acquire(blocking=False))
        pt._get_backup_lock().release()
        self.assertFalse(os.path.exists(marker))

        noon = pt.datetime(2026, 12, 22, 12, 0, tzinfo=pt.LOCAL_TZ)
        with mock.patch.object(pt, "BACKUP_STATE_FILE", marker), mock.patch.object(pt, "_LAST_AUTO_BACKUP_TRY", 0.0), \
             mock.patch.object(pt, "datetime", wraps=pt.datetime) as dt, mock.patch.object(pt.threading, "Thread") as th:
            dt.now.return_value = noon
            pt.maybe_run_daily_backup()
            pt.maybe_run_daily_backup()  # within BACKUP_RETRY_SEC: no second thread
            self.assertEqual(th.call_count, 1)
            with open(marker, "w", encoding="utf-8") as f:
                f.write("2026-12-22")
            pt._LAST_AUTO_BACKUP_TRY = 0.0
            pt.maybe_run_daily_backup()
            self.assertEqual(th.call_count, 1)

    def test_coin_lists_alpha_positions(self) -> None:
        import paper_trader as pt

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = os.path.join(tmp.name, "alpha_paper.db")
        c = sqlite3.connect(db)
        c.execute("CREATE TABLE positions (id INTEGER PRIMARY KEY, wallet TEXT, mint TEXT, status TEXT, last_mult REAL, "
                  "peak_mult REAL, exit_mult REAL, exit_reason TEXT, pnl_eur REAL)")
        c.execute("INSERT INTO positions VALUES (1, 'W_SNOW_S70_20', 'M', 'CLOSED', 2.5, 2.6, 2.5, 'TP_2_5X', 15.0)")
        c.execute("INSERT INTO positions VALUES (2, 'W_VERITAS_PTP', 'M', 'OPEN', 1.3, 1.5, NULL, NULL, NULL)")
        c.commit()
        c.close()
        with mock.patch.object(pt, "ALPHA_PAPER_DB", db):
            lines = pt._alpha_position_lines("M")
        self.assertEqual(lines, [
            "❄️ <b>SNOW_S70_20 #1</b>: <b>+15.00€</b> @ 2.50x [TP_2_5X]",
            "❄️ <b>VERITAS_PTP #2</b>: <b>OPEN</b> 1.30x (pk 1.50x)",
        ])

    def test_status_db_block_lists_every_wallet(self) -> None:
        import paper_trader as pt
        import wallets_config

        out = pt._wave2_dbs_info()
        for w in wallets_config.WALLETS:
            self.assertIn(w["key"], out)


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
