import glob
import importlib
import json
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
            self.assertIn(w["category"], ("BREAKOUT", "CONFIRM", "BOOST", "FRENZY", "WAKE"))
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


class TestPnlAndSignalMath(unittest.TestCase):
    def _frenzy_series(self, now_ts: float) -> list[dict]:
        snap = {"px": 1.0, "liq": 20000.0, "mc": 60000.0, "vol5": 20000.0, "txns5": 250, "buys5": 160, "age": 12.0}
        return [dict(snap, ts=now_ts - 40.0), dict(snap, ts=now_ts - 10.0, px=1.05)]

    def test_frenzy_signal_rejects_missing_mc_and_single_snapshot(self) -> None:
        import wave2_trader as w2

        now_ts = time.time()
        tmeta = {"source": "pumpfun_grad", "rc": 5.0, "mint_revoked": 1, "freeze_revoked": 1, "risks": ""}
        kw = dict(req_dp=False, dp_max_sec=0.0, br_min=0.55, br_max=0.75, vl_min=0.0, mc_max=100000.0)
        series = self._frenzy_series(now_ts)
        ok, _ = w2.check_frenzy_signal(series, tmeta, now_ts - 3600, now_ts, **kw)
        self.assertTrue(ok)

        no_mc = [dict(s, mc=0.0) for s in series]
        ok_mc, sig_mc = w2.check_frenzy_signal(no_mc, tmeta, now_ts - 3600, now_ts, **kw)
        self.assertFalse(ok_mc)
        self.assertEqual(sig_mc["reason"], "mc_na")

        ok_one, sig_one = w2.check_frenzy_signal(series[-1:], tmeta, now_ts - 3600, now_ts, **kw)
        self.assertFalse(ok_one)
        self.assertEqual(sig_one["reason"], "not_up")

    def test_wave2_open_live_pnl_uses_decimals_and_cost_basis(self) -> None:
        import wallets_config
        import wave2_ui

        f2 = next(w for w in wallets_config.WALLETS if w["key"] == "F2")
        now_ts = time.time()
        base = {"symbol": "T", "entry_ts": now_ts - 600, "exit_due_ts": now_ts + 300, "size_eur": 10.0,
                "token_amount_raw": 10_000_000_000, "tok_dec": 9, "liq_usd": 20000.0}
        # 9-decimal token, untouched: 10 tokens at 1.296 USD = 12 EUR -> +2.00
        live_pos = dict(base, id=1, token="TokLive", rem_token_raw=10_000_000_000, realized_eur=0.0, t1_done=0)
        # Moonbag after MB75 (15 EUR cashed), no live price: 25% held at cost basis -> +7.50
        mb_pos = dict(base, id=2, token="TokMoon", rem_token_raw=2_500_000_000, realized_eur=15.0, t1_done=1)
        empty = {"exists": False, "cash": 1000.0, "closed": [], "open": [], "first_ts": None}
        data = {"exists": True, "cash": 1000.0, "closed": [], "open": [live_pos, mb_pos], "first_ts": now_ts}
        with mock.patch.object(wave2_ui, "_load_wallet_data", side_effect=lambda db, **_kw: data if db == f2["db"] else empty), \
             mock.patch.object(wave2_ui, "_fetch_dex_live", return_value={"TokLive": {"px": 1.296, "liq": 20000.0}}):
            msg, _ = wave2_ui.build_w2_open_message()
            msg_mb, _ = wave2_ui.build_w2_open_message(only_moonbag=True)
        self.assertIn("#1 (10€): <b>+2.00€</b>", msg)
        self.assertIn("#2 (10€): <b>+7.50€</b>", msg_mb)

    def test_alpha_open_pnl_uses_wallet_remaining_fraction(self) -> None:
        import sys_commands

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE positions (id INTEGER, wallet TEXT, symbol TEXT, mint TEXT, status TEXT, last_mult REAL, "
            "peak_mult REAL, trough_mult REAL, size_eur REAL, tp1_done INTEGER, tp2_done INTEGER, "
            "realized_eur REAL, entry_ts REAL)"
        )
        now_ts = time.time()
        # S70_20 after TP1 (40% @ 1.5x = +2.00) and TP2 (30% @ 2.0x = +3.00): 30% left, now at 2.0x -> +8.00
        conn.execute("INSERT INTO positions VALUES (1,'W_SNOW_S70_20','SNW','m1','OPEN',2.0,2.1,1.0,10.0,1,1,5.0,?)", (now_ts,))
        # Veritas after TP1 (50% @ 2.0x = +5.00): 50% left, now at 2.0x -> +10.00
        conn.execute("INSERT INTO positions VALUES (2,'W_VERITAS_PTP','VER','m2','OPEN',2.0,2.1,1.0,10.0,1,0,5.0,?)", (now_ts,))
        rows = conn.execute("SELECT * FROM positions ORDER BY id").fetchall()
        out = "\n".join(sys_commands._render_open_only(
            rows, {"W_SNOW_S70_20": "S70_20", "W_VERITAS_PTP": "PTP"}, True, True,
            {"W_SNOW_S70_20", "W_VERITAS_PTP"}, now_ts,
        ))
        self.assertIn("[S70_20] <b>SNW</b> · <b>2.00x</b> (+8.0€) · TP2✅", out)
        self.assertIn("[PTP] <b>VER</b> · <b>2.00x</b> (+10.0€)", out)


class TestWave2MarketDataCache(unittest.TestCase):
    def setUp(self) -> None:
        import wave2_trader as w2

        self.w2 = w2
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmpdir.name, "memecoins.db")
        conn = sqlite3.connect(self.db)
        conn.execute(
            "CREATE TABLE snapshots (id INTEGER PRIMARY KEY AUTOINCREMENT, collected_at_utc TEXT, token_address TEXT, "
            "dex_id TEXT, price_usd REAL, liquidity_usd REAL, market_cap REAL, volume_m5 REAL, buys_m5 REAL, "
            "sells_m5 REAL, age_minutes REAL)"
        )
        conn.execute(
            "CREATE TABLE tokens (token_address TEXT PRIMARY KEY, symbol TEXT, first_seen_utc TEXT, last_seen_utc TEXT, "
            "source TEXT, rugcheck_score REAL, mint_revoked INTEGER, freeze_revoked INTEGER, risks_summary TEXT, "
            "dex_paid INTEGER, first_dex_paid_utc TEXT, has_boost INTEGER, first_boost_utc TEXT, "
            "top10_clean_pct REAL, insider_pct REAL)"
        )
        conn.commit()
        conn.close()
        self._patch = mock.patch.object(w2, "SRC_DB", self.db)
        self._patch.start()
        self._reset()

    def tearDown(self) -> None:
        self._patch.stop()
        self._reset()
        self._tmpdir.cleanup()

    def _reset(self) -> None:
        self.w2._MD_SNAPS.clear()
        self.w2._MD_LAST_SNAP_ID = 0

    def _insert(self, rows: list[tuple[float, str, float]]) -> None:
        from datetime import datetime, timezone

        conn = sqlite3.connect(self.db)
        for ts, tok, px in rows:
            iso = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
            conn.execute(
                "INSERT INTO snapshots(collected_at_utc, token_address, dex_id, price_usd, liquidity_usd, market_cap, "
                "volume_m5, buys_m5, sells_m5, age_minutes) VALUES(?,?,'pumpswap',?,20000,60000,15000,100,50,12)",
                (iso, tok, px),
            )
            conn.execute(
                "INSERT OR REPLACE INTO tokens(token_address, symbol, first_seen_utc, last_seen_utc, source) "
                "VALUES(?,?,?,?,'pumpfun_grad')",
                (tok, tok, iso, iso),
            )
        conn.commit()
        conn.close()

    def _full_reload(self, now_ts: float):
        self._reset()
        by_token, meta, grads, avg = self.w2.fetch_market_data(now_ts)
        return {k: list(v) for k, v in by_token.items()}, meta, grads, avg

    def test_incremental_matches_full_reload(self) -> None:
        t0 = 1_800_000_000.0
        window = self.w2.MARKET_WINDOW_SEC
        self._insert([(t0 - window - 60, "A", 1.0), (t0 - 600, "A", 1.1), (t0 - 300, "B", 2.0), (t0 - 10, "A", 0.0)])
        by_token, *_ = self.w2.fetch_market_data(t0)
        self.assertEqual({k: [x["px"] for x in v] for k, v in by_token.items()}, {"A": [1.1], "B": [2.0]})

        # New rows arrive and time moves on: A's only point leaves the window
        self._insert([(t0 + 30, "B", 2.2), (t0 + 40, "C", 3.0)])
        t1 = t0 - 600 + window + 1
        inc = self.w2.fetch_market_data(t1)
        inc = ({k: list(v) for k, v in inc[0].items()}, *inc[1:])
        self.assertEqual({k: [x["px"] for x in v] for k, v in inc[0].items()}, {"B": [2.0, 2.2], "C": [3.0]})
        self.assertEqual(inc, self._full_reload(t1))

    def test_replaced_db_restarts_cache(self) -> None:
        t0 = 1_800_000_000.0
        self._insert([(t0 - 60, "A", 1.0), (t0 - 30, "A", 1.1)])
        self.w2.fetch_market_data(t0)
        conn = sqlite3.connect(self.db)
        conn.execute("DELETE FROM snapshots")
        conn.execute("DELETE FROM sqlite_sequence")
        conn.commit()
        conn.close()
        self._insert([(t0 - 5, "Z", 9.0)])
        by_token, *_ = self.w2.fetch_market_data(t0)
        self.assertEqual({k: [x["px"] for x in v] for k, v in by_token.items()}, {"Z": [9.0]})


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
                 "connected_since": now - 1300, "last_migration_ts": now - 1250, "stalled": False, "app": app,
                 "stall_alert_sent": False, "last_stall_alert_ts": 0.0}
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
        from datetime import datetime, timezone
        apw, pconn = self._paper()
        now_ts = time.time()
        meme_db = os.path.join(os.path.dirname(apw.CALLS_DB), "meme_ver_meta.db")
        mconn = sqlite3.connect(meme_db)
        mconn.execute("CREATE TABLE tokens (token_address TEXT PRIMARY KEY, source TEXT, first_seen_utc TEXT, curve_duration_sec REAL)")
        mconn.execute(
            "INSERT INTO tokens VALUES ('MintV', 'pumpfun_grad', ?, 120.0)",
            (datetime.fromtimestamp(now_ts - 60.0, tz=timezone.utc).isoformat(),),
        )
        mconn.commit()
        mconn.close()

        cconn = sqlite3.connect(apw.CALLS_DB)
        cconn.execute(
            "CREATE TABLE calls (id INTEGER PRIMARY KEY, call_ts REAL, sender_id INTEGER, sender_username TEXT, "
            "is_top_caller INTEGER, mint TEXT, symbol TEXT, dex TEXT, entry_jup_ok INTEGER, entry_tok_raw INTEGER, "
            "entry_price_impact REAL, entry_liq REAL, entry_mc REAL, rc_score REAL, ver_top10 REAL, ver_bundler REAL, "
            "ver_dev_linked REAL, ver_tax INTEGER)"
        )
        cconn.execute(
            "INSERT INTO calls VALUES (1, ?, 7, 'veritas', 0, 'MintV', 'V', 'pumpswap', 1, 1000, 1.0, 15000, 30000, 5, "
            "NULL, NULL, NULL, 0)", (now_ts,)
        )
        cconn.commit()
        apw.set_meta(pconn, "last_call_id", "0")

        with mock.patch.object(apw, "MEMECOINS_DB", meme_db), \
             mock.patch.object(apw, "fetch_live_vl", return_value=1.5):
            apw.poll_new_calls(pconn)
            self.assertEqual(apw.get_meta(pconn, "last_call_id"), "0")
            self.assertEqual(pconn.execute("SELECT COUNT(*) FROM positions").fetchone()[0], 0)

            # Veritas' edit lands: only W_VERITAS_V3 opens (old Veritas wallets are archived)
            cconn.execute("UPDATE calls SET ver_top10=10, ver_bundler=5, ver_dev_linked=0 WHERE id=1")
            cconn.commit()
            cconn.close()
            apw.poll_new_calls(pconn)
        self.assertEqual(apw.get_meta(pconn, "last_call_id"), "1")
        wallets = {r[0] for r in pconn.execute("SELECT wallet FROM positions")}
        self.assertEqual(wallets, {"W_VERITAS_V3"})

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


class TestOpsAlerts(unittest.TestCase):
    def setUp(self) -> None:
        import tg_alerts

        self.tga = tg_alerts
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state_file = os.path.join(tmp.name, "bot_alert_state.json")
        for p in (
            mock.patch.object(tg_alerts, "STATE_FILE", self.state_file),
            mock.patch.object(tg_alerts, "_load_tg_creds", return_value=("tok", "chat")),
            mock.patch.object(tg_alerts.time, "sleep"),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_cooldown_and_recovery_persist_in_state_file(self) -> None:
        ok = mock.Mock(ok=True, status_code=200, text="{}")
        with mock.patch.object(self.tga.requests, "post", return_value=ok) as post:
            self.assertTrue(self.tga.send_alert("svc_x", "down", cooldown_sec=900))
            self.assertFalse(self.tga.send_alert("svc_x", "down", cooldown_sec=900))
            self.assertEqual(post.call_count, 1)
            with open(self.state_file, encoding="utf-8") as f:
                self.assertTrue(json.load(f)["svc_x"]["active"])
            self.tga.clear_alert("svc_x", "up")
            self.assertEqual(post.call_count, 2)
            self.assertEqual(post.call_args.kwargs["json"]["text"], "up")
        with open(self.state_file, encoding="utf-8") as f:
            self.assertFalse(json.load(f)["svc_x"]["active"])
        self.assertEqual([n for n in os.listdir(os.path.dirname(self.state_file)) if n.endswith(".tmp")], [])

    def test_alert_with_bad_html_is_sent_as_text(self) -> None:
        bad = mock.Mock(ok=False, status_code=400, text='{"description":"Bad Request: can\'t parse entities"}')
        ok = mock.Mock(ok=True, status_code=200, text="{}")
        with mock.patch.object(self.tga.requests, "post", side_effect=[bad, ok]) as post:
            self.assertTrue(self.tga.send_alert("db_err", "<b>ERRORE</b> <code>File <stdin> &amp;</code>"))
        second = post.call_args_list[1].kwargs["json"]
        self.assertNotIn("parse_mode", second)
        self.assertEqual(second["text"], "ERRORE File  &")

    def test_top_callers_parsing(self) -> None:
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
        al = importlib.import_module("alpha_listener")
        self.assertEqual(al.parse_top_callers('"123:alice, 456:bob,bad,x:y"'), {123: "alice", 456: "bob"})
        self.assertEqual(al.parse_top_callers(""), {})

    def test_watchdog_market_context_freshness(self) -> None:
        db = os.path.join(os.path.dirname(self.state_file), "memecoins.db")
        c = sqlite3.connect(db)
        c.execute("CREATE TABLE market_context (id INTEGER PRIMARY KEY, ts_sec REAL)")
        c.execute("INSERT INTO market_context(ts_sec) VALUES (?)", (time.time() - 20 * 60,))
        c.commit()
        c.close()
        with mock.patch("subprocess.run"), mock.patch.object(self.tga, "send_alert"), mock.patch.object(self.tga, "clear_alert"):
            sys.modules.pop("bot_watchdog", None)
            bw = importlib.import_module("bot_watchdog")
        with mock.patch.object(bw, "MEMECOINS_DB", db), mock.patch.object(bw, "send_alert") as alert, \
             mock.patch.object(bw, "clear_alert") as clear:
            bw.check_market_context()
            self.assertEqual(alert.call_args.args[0], "market_ctx_stale")
            c = sqlite3.connect(db)
            c.execute("INSERT INTO market_context(ts_sec) VALUES (?)", (time.time() - 60,))
            c.commit()
            c.close()
            bw.check_market_context()
            clear.assert_called_once()
        self.assertIn("alpha-paper.service", bw.SERVICES)

    def test_watchdog_import_has_no_side_effects(self) -> None:
        sys.modules.pop("bot_watchdog", None)
        with mock.patch("subprocess.run") as run, mock.patch.object(self.tga, "send_alert") as alert:
            importlib.import_module("bot_watchdog")
        run.assert_not_called()
        alert.assert_not_called()


class TestSecondaryScripts(unittest.TestCase):
    def test_every_root_module_imports(self) -> None:
        # py_compile does not catch a broken "from x import y"; importing does.
        import tg_alerts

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
        names = sorted(os.path.basename(p)[:-3] for p in glob.glob(os.path.join(ROOT_DIR, "*.py")))
        with mock.patch("subprocess.run", return_value=mock.Mock(stdout="active", returncode=0)), \
             mock.patch.object(tg_alerts, "send_alert"), mock.patch.object(tg_alerts, "clear_alert"):
            for name in names:
                with self.subTest(module=name):
                    importlib.import_module(name)

    def test_daily_counts_tokens_of_the_rome_day(self) -> None:
        import daily_report

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = os.path.join(tmp.name, "memecoins.db")
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE tokens (token_address TEXT, symbol TEXT, source TEXT, first_seen_utc TEXT)")
        conn.execute("CREATE INDEX idx_tokens_first_seen ON tokens(first_seen_utc)")
        conn.execute("CREATE TABLE snapshots (token_address TEXT, collected_at_utc TEXT, price_usd REAL, liquidity_usd REAL)")
        # 22/12 in Europe/Rome (UTC+1) is [2026-12-21T23:00Z, 2026-12-22T23:00Z)
        for addr, fs in (("Prev", "2026-12-21T22:59:59.999999+00:00"), ("In1", "2026-12-21T23:00:00+00:00"),
                         ("In2", "2026-12-22T22:59:59.500000+00:00"), ("Next", "2026-12-22T23:00:00+00:00")):
            conn.execute("INSERT INTO tokens VALUES (?, ?, 'pumpfun_grad', ?)", (addr, addr, fs))
        conn.commit()
        plan = conn.execute(
            "EXPLAIN QUERY PLAN SELECT token_address FROM tokens WHERE first_seen_utc >= ? AND first_seen_utc < ?",
            ("a", "b"),
        ).fetchall()
        conn.close()
        self.assertIn("idx_tokens_first_seen", str(plan))
        with mock.patch.object(daily_report, "MEME_DB", db), mock.patch.object(daily_report, "WALLETS", []):
            msg, _ = daily_report.build_daily_view("2026-12-22")
        self.assertIn("Entrate: <b>2</b>", msg)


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

    def test_gecko_fallback_filters_only_pumpswap_and_tags_source(self) -> None:
        def _pool(dex_id: str, mint: str) -> dict:
            return {"relationships": {"dex": {"data": {"id": dex_id}}, "base_token": {"data": {"id": f"solana_{mint}"}}}}

        m_pf = "MintPumpFunCurve111111111111111111111111111"
        m_md = "MintMeteoraDbc11111111111111111111111111111"
        m_bonk = "MintExternalBonk11111111111111111111111bonk"
        m_ps = "MintPumpSwapReal111111111111111111111111111"
        m_existing = "MintExistingGrad111111111111111111111111111"
        self._token(m_existing, source="pumpfun_grad")

        payload = {
            "data": [
                _pool("pump-fun", m_pf),
                _pool("pumpfun", m_pf),
                _pool("meteoradbc", m_md),
                _pool("raydium-clmm", m_md),
                _pool("pumpswap", m_bonk),
                _pool("pumpswap", m_ps),
                _pool("pumpswap", m_existing),
            ]
        }
        self.assertEqual(self.col.parse_geckoterminal_pumpswap_mints(payload), [m_ps, m_existing])

        resp = mock.Mock(status_code=200)
        resp.json.return_value = payload
        # Drain any stale queue items first
        while not self.col.migration_queue.empty():
            self.col.migration_queue.get_nowait()
        self.col._gecko_fb_state.update(next_ts=0.0, fails=0)
        with mock.patch.object(self.col.session, "get", return_value=resp) as get_m, \
             mock.patch("tg_alerts.clear_alert"):
            queued = self.col.fetch_geckoterminal_pumpswap_fallback(now_ts=1000.0)
            # Immediate second call within GECKO_FB_MIN_INTERVAL_SEC must be skipped by backoff
            queued2 = self.col.fetch_geckoterminal_pumpswap_fallback(now_ts=1010.0)
        self.assertEqual((queued, queued2, get_m.call_count), (2, 0, 1))
        ws_added, fb_added = self.col.drain_migration_queue(self.conn, "2026-12-23T10:00:00+00:00")
        self.assertEqual((ws_added, fb_added), (0, 1))
        self.assertEqual(self._row(m_ps, "source"), (self.col.GECKO_FALLBACK_SOURCE,))
        self.assertEqual(self._row(m_existing, "source"), ("pumpfun_grad",))
        self.assertIsNone(self._row(m_pf, "source"))
        self.assertIsNone(self._row(m_md, "source"))

    def test_ws_stall_adaptive_threshold_cooldown_and_disconnect_bypass(self) -> None:
        now = time.time()
        # 1) Adaptive threshold: 900s when grads_1h >= 20, 1200s when grads_1h < 20
        self.assertEqual(self.col._effective_ws_stall_sec(25), 900)
        self.assertEqual(self.col._effective_ws_stall_sec(15), 1200)

        # At 1000s quiet: low-activity (0 grads/h in empty DB) must NOT trigger stall yet
        with mock.patch.dict(self.col._ws_state, {
            "connected": True, "stalled": False, "fallback_active": False,
            "connected_since": now - 1000, "last_migration_ts": now - 1000, "down_since": now, "app": None,
            "stall_alert_sent": False, "last_stall_alert_ts": 0.0,
        }), \
             mock.patch.object(self.col, "_notify_tg") as notify, \
             mock.patch.object(self.col, "fetch_geckoterminal_pumpswap_fallback", return_value=0), \
             mock.patch.object(self.col, "fetch_latest_solana_tokens", return_value=[]), \
             mock.patch.object(self.col, "update_boost_flags", return_value=0), \
             mock.patch.object(self.col, "run_rugcheck_t0", return_value=0):
            self.col.collect_cycle(self.conn)
            self.assertFalse(self.col._ws_state["stalled"])
            notify.assert_not_called()

        # At 1250s quiet: triggers stall, sends TG alert (>1200s) and recovery when migration arrives
        with mock.patch.dict(self.col._ws_state, {
            "connected": True, "stalled": False, "fallback_active": False,
            "connected_since": now - 1250, "last_migration_ts": now - 1250, "down_since": now, "app": None,
            "stall_alert_sent": False, "last_stall_alert_ts": 0.0,
        }), \
             mock.patch.object(self.col, "_notify_tg") as notify, \
             mock.patch.object(self.col, "fetch_geckoterminal_pumpswap_fallback", return_value=0), \
             mock.patch.object(self.col, "fetch_latest_solana_tokens", return_value=[]), \
             mock.patch.object(self.col, "update_boost_flags", return_value=0), \
             mock.patch.object(self.col, "run_rugcheck_t0", return_value=0):
            self.col.collect_cycle(self.conn)
            self.assertTrue(self.col._ws_state["stalled"])
            self.assertTrue(self.col._ws_state["stall_alert_sent"])
            self.assertIn("silenzioso (&gt;1200s)", notify.call_args.args[0])
            self.assertNotIn("502/disconnesso", notify.call_args.args[0])
            # Recovery sends green alert because warning was sent
            self.col._note_migration("MintRecover1111111111111111111111111111111")
            self.assertEqual(notify.call_count, 2)
            self.assertIn("ripristinato", notify.call_args.args[0])

            # 2) Second stall within 7200s cooldown: still activates fallback, but suppresses both ⚠️ and 🟢 TG alerts
            self.col._ws_state.update(
                connected=True, stalled=False, fallback_active=False,
                connected_since=now - 1300, last_migration_ts=now - 1300,
            )
            self.col.collect_cycle(self.conn)
            self.assertTrue(self.col._ws_state["stalled"] and self.col._ws_state["fallback_active"])
            self.assertFalse(self.col._ws_state["stall_alert_sent"])
            self.assertEqual(notify.call_count, 2)  # suppressed
            self.col._note_migration("MintRecover2222222222222222222222222222222")
            self.assertEqual(notify.call_count, 2)  # no orphan recovery alert

            # 3) Real disconnect/502 bypasses the silence cooldown and notifies immediately
            self.col._ws_state.update(
                connected=False, stalled=False, fallback_active=False,
                down_since=now - 120,
            )
            self.col.collect_cycle(self.conn)
            self.assertEqual(notify.call_count, 3)
            self.assertIn("502/disconnesso", notify.call_args.args[0])
        while not self.col.migration_queue.empty():
            self.col.migration_queue.get_nowait()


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

    def test_status_db_block_lists_active_wallets_and_archived_summary(self) -> None:
        import paper_trader as pt
        import wallets_config

        out = pt._wave2_dbs_info()
        archived_n = 0
        for w in wallets_config.WALLETS:
            if w.get("active", True):
                self.assertIn(w["key"], out)
            else:
                archived_n += 1
                self.assertNotIn(f"<b>{w['key']}</b>", out)
        if archived_n:
            self.assertIn(f"Archiviati: {archived_n} DB", out)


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
            "INSERT INTO calls(call_ts, chat_id, msg_id, sender_username, mint, entry_jup_ok, entry_tok_raw, "
            "entry_px_dex, last_check_ts) VALUES (?, -5, 1, 'someone', ?, 1, 1000, 1.0, 0)",
            (time.time() - 10 * 3600, self.MINT),
        )
        self.conn.commit()

        class Stop(Exception):
            pass

        dex_map = {self.MINT: {"symbol": "A", "dex": "pumpswap", "px": 2.0, "liq": 10000.0, "mc": 1.0, "vol5": 0.0}}
        with mock.patch.object(self.al, "fetch_dexscreener_batch", return_value=(dex_map, {self.MINT})), \
             mock.patch.object(self.al.asyncio, "sleep", side_effect=Stop()):
            with self.assertRaises(Stop):
                asyncio.run(self.al.tracker_loop(self.conn))
        row = self.conn.execute("SELECT m5_mult, h2_mult, h4_mult, peak_mult FROM calls").fetchone()
        self.assertEqual(row, (None, None, None, 2.0))

    def test_tracker_rugged_pool_is_zero_not_stale_price(self) -> None:
        import asyncio

        m1 = f"{self.MINT[:-1]}1"
        m2 = f"{self.MINT[:-1]}2"
        for msg_id, mint, dex in ((1, m1, "pumpswap"), (2, m2, "pumpswap")):
            self.conn.execute(
                "INSERT INTO calls(call_ts, chat_id, msg_id, sender_username, mint, dex, entry_jup_ok, entry_tok_raw, "
                "entry_px_dex, last_check_ts) VALUES (?, -5, ?, 'someone', ?, ?, 1, 1000, 1.0, 0)",
                (time.time() - 600, msg_id, mint, dex),
            )
        self.conn.commit()

        class Stop(Exception):
            pass

        dex_map = {
            m1: {"symbol": "A", "dex": "pumpswap", "px": 0.8, "liq": 120.0, "mc": 1.0, "vol5": 0.0},
            m2: {"symbol": "B", "dex": "pumpswap", "px": 0.8, "liq": 5000.0, "mc": 1.0, "vol5": 0.0},
        }
        with mock.patch.object(self.al, "fetch_dexscreener_batch", return_value=(dex_map, {m1, m2})), \
             mock.patch.object(self.al.asyncio, "sleep", side_effect=Stop()):
            with self.assertRaises(Stop):
                asyncio.run(self.al.tracker_loop(self.conn))
        got = dict(self.conn.execute("SELECT msg_id, last_mult FROM calls").fetchall())
        self.assertEqual(got, {1: 0.0, 2: 0.8})  # low-liq rugged pool -> 0x; liquid pool keeps DexScreener ratio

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


class TestTicksAndMilestones(unittest.TestCase):
    def setUp(self) -> None:
        import tick_logger

        self.tl = tick_logger
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        for cache in (tick_logger._LAST_VALID_PX, tick_logger._PENDING_JUMP):
            cache.clear()

    def test_real_rug_becomes_the_new_baseline(self) -> None:
        flags = [self.tl._is_price_outlier("T", 1.0, px, 9000.0) for px in (1.0, 1.1, 0.01, 0.011, 0.012)]
        self.assertEqual(flags, [0, 0, 1, 0, 0])
        # an isolated spike stays an outlier and does not move the baseline
        flags = [self.tl._is_price_outlier("S", 1.0, px, 9000.0) for px in (1.0, 20.0, 1.05)]
        self.assertEqual(flags, [0, 1, 0])
        self.assertAlmostEqual(self.tl._LAST_VALID_PX["S"], 1.05)
        self.tl._forget_untracked({"S"})
        self.assertNotIn("T", self.tl._LAST_VALID_PX)

    def _wallet_db(self, name: str, rows) -> str:
        path = os.path.join(self.tmp, name)
        c = sqlite3.connect(path)
        c.execute("CREATE TABLE positions (id INTEGER PRIMARY KEY, token TEXT, entry_px REAL, status TEXT, exit_ts REAL)")
        c.executemany("INSERT INTO positions VALUES (?,?,?,?,?)", rows)
        c.commit()
        c.close()
        return path

    def test_open_position_wins_and_bad_db_is_skipped(self) -> None:
        now = time.time()
        a = self._wallet_db("a.db", [(1, "T", 1.0, "CLOSED", now - 60)])
        b = self._wallet_db("b.db", [(7, "T", 1.2, "OPEN", None), (8, "U", 2.0, "OPEN", None)])
        bad = os.path.join(self.tmp, "bad.db")
        sqlite3.connect(bad).close()  # no positions table
        with mock.patch.object(self.tl, "PAPER_DBS", [(0, a), (1000, bad), (2000, b)]), \
             mock.patch.object(self.tl, "_WALLET_KEY_BY_DB", {a: "B1", bad: "X", b: "B2"}):
            out = self.tl.get_open_positions()
        self.assertEqual(sorted(out), [(2007, "T", 1.2, "B2"), (2008, "U", 2.0, "B2")])

    def test_milestones_survive_bad_dbs_and_test_mode_uses_b2(self) -> None:
        import check_milestones as cm

        empty = os.path.join(self.tmp, "empty.db")
        sqlite3.connect(empty).close()
        with open(os.path.join(self.tmp, "corrupt.db"), "wb") as f:
            f.write(b"x" * 4096)
        with mock.patch.object(cm, "BASE_DIR", self.tmp):
            self.assertEqual(cm.count_closed("empty.db", "W_X"), 0)
            self.assertEqual(cm.count_closed("corrupt.db"), 0)
        with mock.patch.object(cm, "count_closed", return_value=0), mock.patch.object(cm, "send_tg") as send, \
             mock.patch.object(sys, "argv", ["check_milestones.py", "--test-tg"]):
            cm.main()
        self.assertIn("Breakout Clean", send.call_args.args[0])


class TestWave2TransactionsAndResilience(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmpdir.name, "wallet.db")
        import wave2_trader as w2

        self.w2 = w2
        self.conn = w2.init_wallet_db(self.db_path)
        self.wcfg = {"key": "TEST_W", "category": "FRENZY", "moonbag": True}

    def tearDown(self) -> None:
        for state in (self.w2._CLOSE_RETRY_STATE, self.w2._PEAK_PX, self.w2._CONFIRM_GATE):
            for k in list(state.keys()):
                if k[0] == "TEST_W":
                    state.pop(k, None)
        self.conn.close()
        self._tmpdir.cleanup()

    def _open_9dec(self, tok: str, entry_ts: float, exit_due_ts: float) -> tuple:
        # 10 EUR -> 10.8 USDC buys 10 tokens of a 9-decimal mint: entry_px = 1.08 USD
        pos_id = self.w2._open_position_atomic(
            self.conn, tok, "DEC9", entry_ts, exit_due_ts, 10.0, 1.08, 10_000_000_000,
            25000.0, 20000.0, 80.0, 0.65, 12.0, 0.5, 10, 15000.0, 2.0, tok_dec=9,
        )
        self.assertIsNotNone(pos_id)
        return self.conn.execute(
            "SELECT id, token, symbol, size_eur, entry_px, rem_token_raw, realized_eur FROM positions WHERE id=?",
            (pos_id,),
        ).fetchone()

    def test_exit_prices_use_position_decimals(self) -> None:
        now_ts = time.time()
        row = self._open_9dec("MintDec9Jup1111111111111111111111111111111", now_ts - 900, now_ts)
        lat_conn = mock.MagicMock(spec=sqlite3.Connection)

        # Jupiter exit: 12.96 USDC for 10 tokens -> exit_px 1.296 USD
        with mock.patch.object(self.w2.pt, "jupiter_quote_ex", return_value=({"outAmount": "12960000"}, "", "")), \
             mock.patch.object(self.w2, "schedule_latency_check"):
            self.assertTrue(self.w2.close_full_position(self.wcfg, self.conn, lat_conn, row, now_ts, "TIME_15M"))
        exit_px, out_eur = self.conn.execute("SELECT exit_px, out_eur FROM positions WHERE id=?", (row[0],)).fetchone()
        self.assertAlmostEqual(exit_px, 1.296)
        self.assertAlmostEqual(out_eur, 12.0)

        # SL confirmation: 8.1 USDC for 10 tokens at entry 1.08 -> -25%
        with mock.patch.object(self.w2.pt, "jupiter_quote_ex", return_value=({"outAmount": "8100000"}, "", "")):
            self.assertAlmostEqual(self.w2._confirm_jup_sl_pct("x", 10_000_000_000, 1.08, 9), -25.0)

    def test_dexfb_fallback_uses_position_decimals(self) -> None:
        now_ts = time.time()
        row = self._open_9dec("MintDec9Dexfb111111111111111111111111111111", now_ts - 900, now_ts)
        lat_conn = mock.MagicMock(spec=sqlite3.Connection)
        self.w2._CLOSE_RETRY_STATE[("TEST_W", row[0])] = {
            "first_fail_ts": now_ts - 400.0, "attempts": 3, "next_retry_ts": 0.0,
            "reason": "TIME_15M", "alerted": False,
        }
        with mock.patch.object(self.w2.pt, "jupiter_quote_ex", return_value=(None, "transient", "http_429")), \
             mock.patch.object(self.w2, "_fetch_dex_token_status", return_value=("ok", 1.08, 10000.0)):
            self.assertTrue(self.w2.close_full_position(self.wcfg, self.conn, lat_conn, row, now_ts, "TIME_15M"))
        reason, out_eur = self.conn.execute("SELECT exit_reason, out_eur FROM positions WHERE id=?", (row[0],)).fetchone()
        self.assertEqual(reason, "TIME_15M_DEXFB")
        # 10 tokens * 1.08 USD / 1.08 EUR_USD * (1 - 6% friction)
        self.assertAlmostEqual(out_eur, 10.0 * (1.0 - self.w2.pt.FALLBACK_FRICTION))
        self.assertAlmostEqual(self.w2.get_cash(self.conn), 990.0 + out_eur)

    def test_moonbag_on_close_retry_keeps_the_25pct(self) -> None:
        now_ts = time.time()
        row = self._open_9dec("MintDec9Moon111111111111111111111111111111", now_ts - 900, now_ts)
        lat_conn = mock.MagicMock(spec=sqlite3.Connection)
        rkey = ("TEST_W", row[0])
        self.w2._CLOSE_RETRY_STATE[rkey] = {
            "first_fail_ts": now_ts - 30.0, "attempts": 2, "next_retry_ts": 0.0,
            "reason": "TIME_15M", "alerted": False,
        }
        self.w2._PEAK_PX[rkey] = row[4] * 1.5
        # 7.5 tokens sold at 2x entry (2.16 USD) = 16.2 USDC
        with mock.patch.object(self.w2.pt, "jupiter_quote_ex", return_value=({"outAmount": "16200000"}, "", "")), \
             mock.patch.object(self.w2.pt, "send_telegram"), \
             mock.patch.object(self.w2, "schedule_latency_check"):
            self.assertTrue(self.w2._try_moonbag_75(self.wcfg, self.conn, lat_conn, row, now_ts, "TIME_15M"))
        self.assertNotIn(rkey, self.w2._CLOSE_RETRY_STATE)
        self.assertNotIn(rkey, self.w2._PEAK_PX)
        status, t1_done, rem_raw, due = self.conn.execute(
            "SELECT status, t1_done, rem_token_raw, exit_due_ts FROM positions WHERE id=?", (row[0],)
        ).fetchone()
        self.assertEqual((status, t1_done, rem_raw), ("OPEN", 1, 2_500_000_000))
        self.assertGreater(due, now_ts + 3600)

    def test_moonbag_defers_on_transient_quote_then_hands_over(self) -> None:
        now_ts = time.time()
        row = self._open_9dec("MintDec9MbDefer11111111111111111111111111", now_ts - 900, now_ts)
        lat_conn = mock.MagicMock(spec=sqlite3.Connection)
        rkey = ("TEST_W", row[0])
        with mock.patch.object(self.w2.pt, "jupiter_quote_ex", return_value=(None, "transient", "HTTP 429")):
            # first failure: deferred with the original trigger, nothing sold
            self.assertTrue(self.w2._try_moonbag_75(self.wcfg, self.conn, lat_conn, row, now_ts, "TRAIL_25"))
            self.assertEqual(self.w2._CLOSE_RETRY_STATE[rkey]["reason"], "TRAIL_25")
            self.assertEqual(self.conn.execute("SELECT t1_done FROM positions WHERE id=?", (row[0],)).fetchone()[0], 0)
            # still failing after CLOSE_TRANSIENT_MAX_SEC: hand over to close_full_position
            later = now_ts + self.w2.CLOSE_TRANSIENT_MAX_SEC + 1
            self.assertFalse(self.w2._try_moonbag_75(self.wcfg, self.conn, lat_conn, row, later, "TRAIL_25"))
        # no route is not deferred either
        self.w2._CLOSE_RETRY_STATE.pop(rkey, None)
        with mock.patch.object(self.w2.pt, "jupiter_quote_ex", return_value=(None, "no_route", "NO_ROUTE")):
            self.assertFalse(self.w2._try_moonbag_75(self.wcfg, self.conn, lat_conn, row, now_ts, "TIME_15M"))

    def test_token_decimals_fall_back_to_the_next_rpc(self) -> None:
        import io

        calls = []

        def fake(req, timeout=0):
            calls.append(req.full_url)
            if len(calls) == 1:
                raise OSError("429 Too Many Requests")
            return io.BytesIO(b'{"result": {"value": {"decimals": 9}}}')

        self.w2._TOK_DEC_CACHE.pop("MintRpcFallback", None)
        with mock.patch.object(self.w2, "RPC_URLS", ["https://a.example", "https://b.example"]), \
             mock.patch.object(self.w2.urllib.request, "urlopen", side_effect=fake):
            self.assertEqual(self.w2._fetch_token_decimals("MintRpcFallback"), 9)
        self.assertEqual(calls, ["https://a.example", "https://b.example"])
        self.w2._TOK_DEC_CACHE.pop("MintRpcFallback", None)

    def test_armed_peak_survives_restart(self) -> None:
        now_ts = time.time()
        row = self._open_9dec("MintDec9Peak111111111111111111111111111111", now_ts, now_ts + 1800)
        pos_id, tok, entry_px = row[0], row[1], row[4]
        w_cfg = {"key": "TEST_W", "category": "BREAKOUT", "be_arm": 1.5, "be_floor": 1.05, "be_tag": "BE_50"}
        lat_conn = mock.MagicMock(spec=sqlite3.Connection)

        # Price reaches +60% and Jupiter confirms: BE arms and the peak is stored
        with mock.patch.object(self.w2, "_confirm_jup_sl_pct", return_value=60.0):
            self.w2.maybe_sl_breakout(w_cfg, self.conn, lat_conn, {tok: entry_px * 1.6}, now_ts)
        stored = self.conn.execute("SELECT peak_px FROM positions WHERE id=?", (pos_id,)).fetchone()[0]
        self.assertAlmostEqual(stored, entry_px * 1.6)

        # Restart: in-memory peaks are gone, then reloaded from the wallet DB
        self.w2._PEAK_PX.pop(("TEST_W", pos_id), None)
        self.w2._load_peaks({"TEST_W": self.conn})
        self.assertAlmostEqual(self.w2._PEAK_PX[("TEST_W", pos_id)], entry_px * 1.6)

        # Price falls back to +4%: BE still fires
        with mock.patch.object(self.w2, "_confirm_jup_sl_pct", return_value=4.0), \
             mock.patch.object(self.w2, "close_full_position") as close_mock:
            self.w2.maybe_sl_breakout(w_cfg, self.conn, lat_conn, {tok: entry_px * 1.04}, now_ts + 60)
        close_mock.assert_called_once()
        self.assertEqual(close_mock.call_args[0][5], "BE_50")

    def test_failed_sl_confirmations_back_off(self) -> None:
        now_ts = time.time()
        row = self._open_9dec("MintDec9Rug1111111111111111111111111111111", now_ts, now_ts + 1800)
        tok, entry_px = row[1], row[4]
        w_cfg = {"key": "TEST_W", "category": "BREAKOUT"}
        lat_conn = mock.MagicMock(spec=sqlite3.Connection)
        # Rugged: DexScreener shows -60%, Jupiter has no route; the loop runs every 2s for 20s
        with mock.patch.object(self.w2, "_confirm_jup_sl_pct", return_value=None) as conf:
            for i in range(11):
                self.w2.maybe_sl_breakout(w_cfg, self.conn, lat_conn, {tok: entry_px * 0.4}, now_ts + 2 * i)
        # t=0 (then wait 5s), t=6 (wait 10s), t=16 (wait 20s): 3 quotes instead of 11
        self.assertEqual(conf.call_count, 3)

    def test_jupiter_breaker_pauses_confirmations(self) -> None:
        self.w2._JUP_BREAKER.update(fails=0, open_until=0.0)
        self.addCleanup(self.w2._JUP_BREAKER.update, fails=0, open_until=0.0)
        with mock.patch.object(self.w2.pt, "jupiter_quote_ex", return_value=(None, "transient", "timed out")) as q:
            for _ in range(3):
                self.assertIsNone(self.w2._confirm_jup_sl_pct("x", 1000, 1.0, 6))
            self.assertEqual(q.call_args.kwargs["timeout"], self.w2.CONFIRM_QUOTE_TIMEOUT_SEC)
            self.assertEqual(q.call_args.kwargs["attempts"], 1)
            self.assertGreater(self.w2._JUP_BREAKER["open_until"], time.time())
            # while open, gated confirmations do not call Jupiter at all
            self.assertIsNone(self.w2._gated_confirm("TEST_W", 99, "exit", time.time(), "x", 1000, 1.0, 6))
            self.assertEqual(q.call_count, 3)

    def test_quote_attempts_are_configurable(self) -> None:
        import io
        import urllib.error

        calls = []

        def fake(req, timeout=0):
            calls.append(timeout)
            raise urllib.error.HTTPError(req.full_url, 429, "x", {}, io.BytesIO(b""))

        with mock.patch.object(self.w2.pt, "_jup_cache_conn", return_value=None), \
             mock.patch.object(self.w2.pt.time, "sleep") as sl, \
             mock.patch.object(self.w2.pt.urllib.request, "urlopen", side_effect=fake):
            self.w2.pt.jupiter_quote_ex("A", self.w2.pt.USDC_MINT, 10, use_cache=False, timeout=3.0, attempts=1)
        self.assertEqual(calls, [3.0] * len(self.w2.pt.JUP_ENDPOINTS))
        sl.assert_not_called()

    def test_trail_peak_reconfirmation_is_paced(self) -> None:
        now_ts = time.time()
        row = self._open_9dec("MintDec9Win1111111111111111111111111111111", now_ts, now_ts + 900)
        tok, entry_px = row[1], row[4]
        w_cfg = {"key": "TEST_W", "category": "FRENZY"}
        lat_conn = mock.MagicMock(spec=sqlite3.Connection)
        # Price keeps rising above +35%; Jupiter (sell impact) always confirms a bit lower than DexScreener
        with mock.patch.object(self.w2, "_confirm_jup_sl_pct", side_effect=lambda *a: 40.0) as conf:
            for i in range(10):
                self.w2.maybe_sl_frenzy(w_cfg, self.conn, lat_conn, {tok: entry_px * (1.5 + 0.01 * i)}, now_ts + 2 * i)
        self.assertEqual(conf.call_count, 2)  # t=0 and t=10 (PEAK_RECONFIRM_GAP_SEC), not every 2s
        self.assertAlmostEqual(self.w2._PEAK_PX[("TEST_W", row[0])], entry_px * 1.4)

    def test_open_group_shares_latency_quote_between_siblings(self) -> None:
        now_ts = time.time()
        tok = "MintSiblings11111111111111111111111111111"
        conn2 = self.w2.init_wallet_db(os.path.join(self._tmpdir.name, "wallet2.db"))
        self.addCleanup(conn2.close)
        eligible = [{"key": "TEST_W", "category": "FRENZY"}, {"key": "TEST_W2", "category": "FRENZY"}]
        sig = {"liq": 20000.0, "avg_trade": 80.0, "buy_ratio": 0.65}
        last = {"px": 1.08, "vol5": 20000.0, "age": 12.0}
        with mock.patch.object(self.w2.pt, "jupiter_quote", side_effect=[{"outAmount": "10000000000"}, {"outAmount": "10500000"}]), \
             mock.patch.object(self.w2, "_fetch_token_decimals", return_value=9), \
             mock.patch.object(self.w2, "_send_unified_open"), \
             mock.patch.object(self.w2, "schedule_latency_check") as lat:
            self.w2._execute_open_group(eligible, {"TEST_W": self.conn, "TEST_W2": conn2}, mock.MagicMock(), tok, "S", sig, last, now_ts, 900, 10, 0.0)
        lat.assert_called_once()
        self.assertEqual(lat.call_args.args[1:3], ("TEST_W", 1))
        self.assertEqual(lat.call_args.kwargs["also"], [("TEST_W2", 1)])

    def test_near_miss_dedup_only_after_stored_row(self) -> None:
        key = ("BREAKOUT", "TEST_NM", "MintNm")
        self.w2._NM_DEDUP.pop(key, None)
        with mock.patch.object(self.w2, "TICKS_DB", os.path.join(self._tmpdir.name, "missing_dir", "t.db")):
            self.w2._record_near_miss("BREAKOUT", "TEST_NM", "MintNm", "S", time.time())
        self.assertNotIn(key, self.w2._NM_DEDUP)
        with mock.patch.object(self.w2, "TICKS_DB", os.path.join(self._tmpdir.name, "ticks.db")):
            self.w2._record_near_miss("BREAKOUT", "TEST_NM", "MintNm", "S", time.time())
        self.assertIn(key, self.w2._NM_DEDUP)
        self.w2._NM_DEDUP.pop(key, None)

    def test_dex_prices_skip_malformed_pair(self) -> None:
        import io
        import json

        body = json.dumps({"pairs": [
            {"baseToken": {"address": "Bad"}, "priceUsd": "n/a", "liquidity": {"usd": 1}},
            {"baseToken": {"address": "Good"}, "priceUsd": "0.5", "liquidity": {"usd": 1000}},
        ]}).encode()
        with mock.patch.object(self.w2.urllib.request, "urlopen", return_value=io.BytesIO(body)):
            self.assertEqual(self.w2.fetch_dex_prices(["Bad", "Good"]), {"Good": 0.5})

    def test_open_group_stores_decimals_and_skips_when_unknown(self) -> None:
        now_ts = time.time()
        tok = "MintDec9Open111111111111111111111111111111"
        eligible = [{"key": "TEST_W", "category": "FRENZY"}]
        sig = {"liq": 20000.0, "avg_trade": 80.0, "buy_ratio": 0.65}
        last = {"px": 1.08, "vol5": 20000.0, "age": 12.0}
        lat_conn = mock.MagicMock(spec=sqlite3.Connection)
        # buy: 10.8 USDC -> 10 tokens (9 decimals); round trip back: 10.5 USDC
        quotes = [{"outAmount": "10000000000"}, {"outAmount": "10500000"}] * 2
        patches = (
            mock.patch.object(self.w2.pt, "jupiter_quote", side_effect=quotes),
            mock.patch.object(self.w2, "_record_near_miss"),
            mock.patch.object(self.w2, "schedule_latency_check"),
            mock.patch.object(self.w2, "_send_unified_open"),
        )
        with patches[0], patches[1] as nm_mock, patches[2], patches[3]:
            with mock.patch.object(self.w2, "_fetch_token_decimals", return_value=None):
                self.w2._execute_open_group(eligible, {"TEST_W": self.conn}, lat_conn, tok, "DEC9", sig, last, now_ts, 900, 10, 0.0)
            self.assertIsNone(self.conn.execute("SELECT 1 FROM positions WHERE token=?", (tok,)).fetchone())
            self.assertEqual(nm_mock.call_args[0][1], "DEC_FAIL")

            with mock.patch.object(self.w2, "_fetch_token_decimals", return_value=9):
                self.w2._execute_open_group(eligible, {"TEST_W": self.conn}, lat_conn, tok, "DEC9", sig, last, now_ts, 900, 10, 0.0)
        entry_px, tok_dec = self.conn.execute("SELECT entry_px, tok_dec FROM positions WHERE token=?", (tok,)).fetchone()
        self.assertAlmostEqual(entry_px, 1.08)
        self.assertEqual(tok_dec, 9)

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

    def test_cycle_quote_reuses_confirm_in_close_single_call(self) -> None:
        now_ts = time.time()
        row = self._open_9dec("MintCycle1x1111111111111111111111111111111", now_ts, now_ts + 1800)
        tok, entry_px = row[1], row[4]
        w_cfg = {"key": "TEST_W", "category": "BREAKOUT", "be_arm": 1.5, "be_floor": 1.05, "be_tag": "BE_50"}
        lat_conn = mock.MagicMock(spec=sqlite3.Connection)
        # -30% sell quote: 10 tokens @ 0.756 USD = 7.56 USDC -> triggers SL_25 (-25%)
        q = {"outAmount": "7560000", "priceImpactPct": "0.01"}
        cycle_q: dict = {}
        with mock.patch.object(self.w2.pt, "jupiter_quote_ex", return_value=(q, "", "")) as q_mock, \
             mock.patch.object(self.w2, "schedule_latency_check") as lat_mock:
            self.w2.maybe_sl_breakout(w_cfg, self.conn, lat_conn, {tok: entry_px * 0.70}, now_ts, cycle_sell_quotes=cycle_q)
        self.assertEqual(q_mock.call_count, 1)
        lat_mock.assert_called_once()
        st, reason, exit_px = self.conn.execute(
            "SELECT status, exit_reason, exit_px FROM positions WHERE id=?", (row[0],)
        ).fetchone()
        self.assertEqual((st, reason), ("CLOSED", "SL_25"))
        self.assertAlmostEqual(exit_px, 0.756)

    def test_cycle_quote_shares_across_three_sibling_wallets_and_confirm_gate(self) -> None:
        now_ts = time.time()
        tok = "MintCycleSib111111111111111111111111111111"
        conns = []
        cfgs = []
        for idx in range(3):
            wk = f"SIB_{idx}"
            dbp = os.path.join(self._tmpdir.name, f"sib_{idx}.db")
            c = self.w2.init_wallet_db(dbp)
            self.w2._open_position_atomic(
                c, tok, "SIB", now_ts, now_ts + 1800, 10.0, 1.08, 10_000_000_000,
                25000.0, 20000.0, 80.0, 0.65, 12.0, 0.5, 10, 15000.0, 2.0, tok_dec=9,
            )
            conns.append(c)
            cfgs.append({"key": wk, "category": "BREAKOUT", "be_arm": 1.5, "be_floor": 1.05, "be_tag": "BE_50"})
        self.addCleanup(lambda: [c.close() for c in conns])
        lat_conn = mock.MagicMock(spec=sqlite3.Connection)

        # Peak backoff on SIB_0 must not block exit; exit backoff on SIB_2 must still reuse sibling valid cache
        self.w2._CONFIRM_GATE[("SIB_0", 1, "peak")] = {"fails": 2, "next_ts": now_ts + 30.0}
        self.w2._CONFIRM_GATE[("SIB_2", 1, "exit")] = {"fails": 1, "next_ts": now_ts + 30.0}

        q = {"outAmount": "7560000", "priceImpactPct": "0.01"}
        cycle_q: dict = {}
        with mock.patch.object(self.w2.pt, "jupiter_quote_ex", return_value=(q, "", "")) as q_mock, \
             mock.patch.object(self.w2, "schedule_latency_check"):
            for cfg, c in zip(cfgs, conns):
                self.w2.maybe_sl_breakout(cfg, c, lat_conn, {tok: 1.08 * 0.70}, now_ts, cycle_sell_quotes=cycle_q)
        self.assertEqual(q_mock.call_count, 1)
        results = [c.execute("SELECT status, exit_px, pnl_eur FROM positions WHERE id=1").fetchone() for c in conns]
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[1], results[2])
        self.assertEqual(results[0][0], "CLOSED")

    def test_cycle_quote_isolates_different_sizes_and_moonbag_75(self) -> None:
        now_ts = time.time()
        tok = "MintCycleSz1111111111111111111111111111111"
        # Wallet A: 10 EUR (10 tokens, 9 dec), Wallet B: 15 EUR (15 tokens, 9 dec), Wallet C: moonbag 75% (7.5 tokens)
        c_a = self.w2.init_wallet_db(os.path.join(self._tmpdir.name, "sz_a.db"))
        c_b = self.w2.init_wallet_db(os.path.join(self._tmpdir.name, "sz_b.db"))
        c_c = self.w2.init_wallet_db(os.path.join(self._tmpdir.name, "sz_c.db"))
        c_d = self.w2.init_wallet_db(os.path.join(self._tmpdir.name, "sz_d.db"))
        self.addCleanup(lambda: [c.close() for c in (c_a, c_b, c_c, c_d)])
        for c, sz, raw in ((c_a, 10.0, 10_000_000_000), (c_b, 15.0, 15_000_000_000), (c_c, 10.0, 10_000_000_000), (c_d, 10.0, 10_000_000_000)):
            self.w2._open_position_atomic(
                c, tok, "SZ", now_ts - 900, now_ts, sz, 1.08, raw,
                25000.0, 20000.0, 80.0, 0.65, 12.0, 0.5, 10, 15000.0, 2.0, tok_dec=9,
            )
        rows = [
            c.execute("SELECT id, token, symbol, size_eur, entry_px, rem_token_raw, realized_eur FROM positions WHERE id=1").fetchone()
            for c in (c_a, c_b, c_c, c_d)
        ]
        lat_conn = mock.MagicMock(spec=sqlite3.Connection)
        seen_amounts = []

        def fake_quote(_in, _out, amt, **_kw):
            seen_amounts.append(amt)
            # 2x price (2.16 USD/token) -> USDC raw = amt / 1e9 * 2.16 * 1e6
            out_usdc = int(round((amt / 1e9) * 2.16 * 1e6))
            return ({"outAmount": str(out_usdc), "priceImpactPct": "0.01"}, "", "")

        cycle_q: dict = {}
        with mock.patch.object(self.w2.pt, "jupiter_quote_ex", side_effect=fake_quote), \
             mock.patch.object(self.w2.pt, "send_telegram"), \
             mock.patch.object(self.w2, "schedule_latency_check"):
            self.w2.close_full_position({"key": "SZ_A", "category": "BREAKOUT"}, c_a, lat_conn, rows[0], now_ts, "TIME_30M", cycle_sell_quotes=cycle_q)
            self.w2.close_full_position({"key": "SZ_B", "category": "BREAKOUT"}, c_b, lat_conn, rows[1], now_ts, "TIME_30M", cycle_sell_quotes=cycle_q)
            # Two sibling moonbag wallets with same sell_raw (7.5 tokens) share ONE 75% quote (separate from 100% quote)
            self.assertTrue(self.w2._try_moonbag_75({"key": "SZ_C", "category": "FRENZY"}, c_c, lat_conn, rows[2], now_ts, "TIME_15M", cycle_sell_quotes=cycle_q))
            self.assertTrue(self.w2._try_moonbag_75({"key": "SZ_D", "category": "FRENZY"}, c_d, lat_conn, rows[3], now_ts, "TIME_15M", cycle_sell_quotes=cycle_q))
        self.assertEqual(seen_amounts, [10_000_000_000, 15_000_000_000, 7_500_000_000])


if __name__ == "__main__":
    unittest.main()
