from __future__ import annotations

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


class TestWave2V4Transition(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="v4_wave2_")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        import wave2_trader as w2
        self.w2 = w2
        w2._STOP_EVENT.clear()
        w2._NM_DEDUP.clear()
        w2._PENDING_CLOSES.clear()
        w2._CLOSE_RETRY_STATE.clear()
        w2._PEAK_PX.clear()
        with w2._SHADOW_LOCK:
            w2._PENDING_SHADOW_KEYS.clear()
            w2._ACTIVE_SHADOW_BATCHES.clear()
            w2._SHADOW_RESULTS.clear()

    def tearDown(self) -> None:
        self.w2._close_aux_conns()
        with self.w2._SHADOW_LOCK:
            self.w2._PENDING_SHADOW_KEYS.clear()
            self.w2._ACTIVE_SHADOW_BATCHES.clear()
            self.w2._SHADOW_RESULTS.clear()

    def test_wallets_config_active_and_archived_set(self) -> None:
        import wallets_config as wc

        active_keys = {w["key"] for w in wc.WALLETS if w.get("active", True)}
        archived_keys = {w["key"] for w in wc.WALLETS if not w.get("active", True)}
        self.assertEqual(
            active_keys,
            {"B1", "B2", "B5", "B6", "B5_REAL", "K1", "K2", "K2_CURVE120", "K2_REAL", "F2", "F2_V4"},
        )
        self.assertEqual(
            archived_keys,
            {"B3", "B4", "C1", "F1", "F3", "F4", "F5", "F6"},
        )
        # No breakout wallet has a curve_duration_sec filter
        for w in wc.WALLETS:
            if w["category"] == "BREAKOUT":
                self.assertNotIn("min_curve_sec", w)

    def test_wallet_view_hides_archived_behind_button(self) -> None:
        import wave2_ui

        empty = {"exists": True, "cash": 1000.0, "open": [], "closed": [], "first_ts": time.time()}
        with mock.patch.object(wave2_ui, "_load_wallet_data", return_value=empty):
            txt_act, mk_act = wave2_ui.build_w2_wallet_view(show_archived=False)
            txt_arc, mk_arc = wave2_ui.build_w2_wallet_view(show_archived=True)

        self.assertIn("B5_REAL", txt_act)
        self.assertIn("K2_REAL", txt_act)
        self.assertNotIn("ARCHIVIO", txt_act)
        self.assertNotIn("<b>B3</b>", txt_act)
        cbs_act = [b["callback_data"] for row in mk_act["inline_keyboard"] for b in row]
        self.assertIn("w2_wallet:arch", cbs_act)

        self.assertIn("ARCHIVIO PORTAFOGLI", txt_arc)
        self.assertIn("<b>B3</b>", txt_arc)
        self.assertNotIn("B5_REAL", txt_arc)
        cbs_arc = [b["callback_data"] for row in mk_arc["inline_keyboard"] for b in row]
        self.assertIn("w2_wallet:active", cbs_arc)

    def test_b5_real_non_blocking_accept_2_8_and_block_3_2(self) -> None:
        w2 = self.w2
        import wallets_config as wc

        b5_real_cfg = dict(next(w for w in wc.WALLETS if w["key"] == "B5_REAL"))
        b5_real_cfg["shadow_delay_sec"] = 0.25  # fast enough for test, slow enough to verify non-blocking

        db_b5_real = os.path.join(self.tmp, "b5_real.db")
        ticks_db = os.path.join(self.tmp, "ticks.db")
        lat_db = os.path.join(self.tmp, "lat.db")
        conn_r = w2.init_wallet_db(db_b5_real)
        lat_conn = w2.init_latency_db(lat_db)
        self.addCleanup(conn_r.close)
        self.addCleanup(lat_conn.close)

        now_ts = time.time()
        sig = {"liq": 35000.0, "avg_trade": 120.0, "buy_ratio": 0.72}
        last = {"px": 0.01, "vol5": 50000.0, "age": 4.0}
        conns = {"B5_REAL": conn_r}

        # Case 1: +2.8% unfavorable price slippage -> ACCEPTED (px_d / px_q0 = 1.028 => tok_d = tok_0 / 1.028)
        tok_q0 = 1_000_000_000
        tok_d_ok = int(round(tok_q0 / 1.028))  # +2.8% price worsening
        base_usdc_raw = int(round(10.0 * w2.EUR_USD * 1e6))
        call_seq = [
            {"outAmount": str(tok_q0), "priceImpactPct": "0.01"},        # q_buy
            {"outAmount": str(int(base_usdc_raw * 0.98)), "priceImpactPct": "0.01"},  # q_rt
            {"outAmount": str(tok_d_ok), "priceImpactPct": "0.012"},     # q_delayed (+2.8%)
        ]

        def fake_quote(in_m, out_m, amt, use_cache=False):
            return call_seq.pop(0)

        with mock.patch.object(w2, "TICKS_DB", ticks_db), \
             mock.patch.object(w2.pt, "jupiter_quote", side_effect=fake_quote), \
             mock.patch.object(w2, "_fetch_token_decimals", return_value=6), \
             mock.patch.object(w2.pt, "send_telegram") as mock_tg:
            t0 = time.monotonic()
            w2._execute_open_group(
                [b5_real_cfg], conns, lat_conn, "MintOk28", "OK28", sig, last,
                now_ts, w2.HOLD_SECONDS_BREAKOUT, 30, 20000.0,
            )
            elapsed_call = time.monotonic() - t0
            # Must NOT block the 2s loop while waiting for delayed quote
            self.assertLess(elapsed_call, 0.15, f"_execute_open_group blocked for {elapsed_call:.3f}s")
            # Not opened synchronously yet
            self.assertEqual(conn_r.execute("SELECT COUNT(*) FROM positions").fetchone()[0], 0)

            # Wait for async worker to enqueue result
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with w2._SHADOW_LOCK:
                    ready = len(w2._SHADOW_RESULTS)
                if ready:
                    break
                time.sleep(0.02)
            opened = w2._process_shadow_delayed_entries(conns, lat_conn)
            self.assertEqual(len(opened), 1)
            row = conn_r.execute(
                "SELECT token, entry_px, token_amount_raw, shadow_slip_pct, status FROM positions WHERE token='MintOk28'"
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[4], "OPEN")
            self.assertEqual(row[2], tok_d_ok)
            self.assertAlmostEqual(row[3], 2.8, delta=0.05)
            expected_px_d = (10.0 * w2.EUR_USD) / (tok_d_ok / 1e6)
            self.assertAlmostEqual(row[1], expected_px_d, places=9)
            self.assertTrue(mock_tg.called)

        # Case 2: +3.2% unfavorable price slippage -> BLOCKED with near_miss SLIPPAGE_CAP_3PCT
        tok_d_bad = int(round(tok_q0 / 1.032))  # +3.2% price worsening
        call_seq2 = [
            {"outAmount": str(tok_q0), "priceImpactPct": "0.01"},
            {"outAmount": str(int(base_usdc_raw * 0.98)), "priceImpactPct": "0.01"},
            {"outAmount": str(tok_d_bad), "priceImpactPct": "0.015"},
        ]

        def fake_quote2(in_m, out_m, amt, use_cache=False):
            return call_seq2.pop(0)

        with mock.patch.object(w2, "TICKS_DB", ticks_db), \
             mock.patch.object(w2.pt, "jupiter_quote", side_effect=fake_quote2), \
             mock.patch.object(w2, "_fetch_token_decimals", return_value=6), \
             mock.patch.object(w2.pt, "send_telegram") as mock_tg2:
            w2._execute_open_group(
                [b5_real_cfg], conns, lat_conn, "MintBad32", "BAD32", sig, last,
                now_ts, w2.HOLD_SECONDS_BREAKOUT, 30, 20000.0,
            )
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with w2._SHADOW_LOCK:
                    ready = len(w2._SHADOW_RESULTS)
                if ready:
                    break
                time.sleep(0.02)
            opened2 = w2._process_shadow_delayed_entries(conns, lat_conn)
            self.assertEqual(opened2, [])
            self.assertEqual(
                conn_r.execute("SELECT COUNT(*) FROM positions WHERE token='MintBad32'").fetchone()[0], 0
            )
            self.assertFalse(mock_tg2.called)

        tconn = sqlite3.connect(ticks_db)
        nm = tconn.execute(
            "SELECT engine, block_reason, token FROM near_miss WHERE token='MintBad32'"
        ).fetchone()
        tconn.close()
        self.assertEqual(nm, ("BREAKOUT", "SLIPPAGE_CAP_3PCT", "MintBad32"))

    def test_b5_real_and_k2_real_share_single_delayed_quote_and_record_fee_telemetry(self) -> None:
        w2 = self.w2
        import wallets_config as wc

        b5_real = dict(next(w for w in wc.WALLETS if w["key"] == "B5_REAL"))
        k2_real = dict(next(w for w in wc.WALLETS if w["key"] == "K2_REAL"))
        b5_real["shadow_delay_sec"] = 0.25
        k2_real["shadow_delay_sec"] = 0.25

        # Create mock memecoins.db with market_context SOL=$216.0 -> SOL/EUR = 216 / 1.08 = 200.0 EUR
        meme_db = os.path.join(self.tmp, "meme_mc.db")
        mc = sqlite3.connect(meme_db)
        mc.execute("CREATE TABLE market_context (id INTEGER PRIMARY KEY, ts_sec REAL, sol_usd REAL)")
        mc.execute("INSERT INTO market_context VALUES (1, ?, 216.0)", (time.time(),))
        mc.commit()
        mc.close()

        conn_b5 = w2.init_wallet_db(os.path.join(self.tmp, "b5r_sh.db"))
        conn_k2 = w2.init_wallet_db(os.path.join(self.tmp, "k2r_sh.db"))
        lat_conn = w2.init_latency_db(os.path.join(self.tmp, "lat_sh.db"))
        ticks_db = os.path.join(self.tmp, "ticks_sh.db")
        self.addCleanup(conn_b5.close)
        self.addCleanup(conn_k2.close)
        self.addCleanup(lat_conn.close)

        now_ts = time.time()
        sig = {"liq": 35000.0, "avg_trade": 100.0, "buy_ratio": 0.70}
        last = {"px": 0.01, "vol5": 40000.0, "age": 4.0}
        conns = {"B5_REAL": conn_b5, "K2_REAL": conn_k2}

        tok_q0 = 1_000_000_000
        tok_d_ok = int(round(tok_q0 / 1.028))  # +2.8% price slippage
        base_usdc_raw = int(round(10.0 * w2.EUR_USD * 1e6))
        delayed_calls = []

        def fake_quote(in_m, out_m, amt, use_cache=False):
            if in_m == w2.pt.USDC_MINT:
                delayed_calls.append((out_m, amt))
                return {"outAmount": str(tok_d_ok), "priceImpactPct": "0.012"}
            return {"outAmount": str(int(base_usdc_raw * 0.98)), "priceImpactPct": "0.01"}

        with mock.patch.object(w2, "SRC_DB", meme_db), \
             mock.patch.object(w2, "EUR_USD", 1.08), \
             mock.patch.object(w2, "TICKS_DB", ticks_db), \
             mock.patch.object(w2.pt, "jupiter_quote", side_effect=fake_quote), \
             mock.patch.object(w2.pt, "send_telegram"):
            px_q0 = (10.0 * 1.08) / (tok_q0 / 1e6)
            t0 = time.monotonic()
            # Both B5_REAL (BREAKOUT) and K2_REAL (BOOST) trigger on the same token in the same cycle
            ok1 = w2._schedule_shadow_delayed_entry(
                b5_real, "MintShared", "SHR", sig, last, now_ts, w2.HOLD_SECONDS_BREAKOUT,
                30, 15000.0, 10.0, base_usdc_raw, tok_q0, px_q0, 1.0, 2.0, 6,
            )
            ok2 = w2._schedule_shadow_delayed_entry(
                k2_real, "MintShared", "SHR", sig, last, now_ts, w2.HOLD_SECONDS_BREAKOUT,
                30, 15000.0, 10.0, base_usdc_raw, tok_q0, px_q0, 1.0, 2.0, 6,
            )
            self.assertLess(time.monotonic() - t0, 0.10)
            self.assertTrue(ok1 and ok2)

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with w2._SHADOW_LOCK:
                    ready = len(w2._SHADOW_RESULTS)
                if ready >= 2:
                    break
                time.sleep(0.02)

            # Exactly ONE delayed Jupiter quote call served both B5_REAL and K2_REAL!
            self.assertEqual(len(delayed_calls), 1)

            opened = w2._process_shadow_delayed_entries(conns, lat_conn)
            self.assertEqual({x["wk"] for x in opened}, {"B5_REAL", "K2_REAL"})

        # Verify identical entry_px_delayed & exact Base/Stress fee telemetry on both wallets
        # SOL/EUR = 200.0 -> Base = 0.0015 * 200 = 0.3000€, Stress = 0.005039 * 200 = 1.0078€
        for c in (conn_b5, conn_k2):
            row = c.execute(
                "SELECT entry_px, shadow_slip_pct, shadow_fee_base_eur, shadow_fee_stress_eur FROM positions WHERE token='MintShared'"
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertAlmostEqual(row[1], 2.8, delta=0.05)
            self.assertAlmostEqual(row[2], 0.3000, places=4)
            self.assertAlmostEqual(row[3], 1.0078, places=4)

    def test_k2_curve120_filter_boundaries_and_fallback_exclusion(self) -> None:
        w2 = self.w2
        self.assertTrue(w2._passes_curve_filter({"source": "pumpfun_grad", "curve_duration_sec": 120.0}, 120.0))
        self.assertTrue(w2._passes_curve_filter({"source": "pumpfun_grad", "curve_duration_sec": 240.5}, 120.0))
        self.assertFalse(w2._passes_curve_filter({"source": "pumpfun_grad", "curve_duration_sec": 119.9}, 120.0))
        self.assertFalse(w2._passes_curve_filter({"source": "pumpfun_grad", "curve_duration_sec": None}, 120.0))
        self.assertFalse(w2._passes_curve_filter({"source": "pumpfun_grad"}, 120.0))
        # Excluded fallback sources must fail even with high curve_duration_sec
        self.assertFalse(w2._passes_curve_filter({"source": "gecko_fallback_pumpswap", "curve_duration_sec": 300.0}, 120.0))
        self.assertFalse(w2._passes_curve_filter({"source": "gecko_fallback_polluted", "curve_duration_sec": 300.0}, 120.0))

    def test_f2_v4_time15m_no_moonbag_impact_cap_and_snow_dng_filter(self) -> None:
        w2 = self.w2
        import wallets_config as wc

        f2_cfg = next(w for w in wc.WALLETS if w["key"] == "F2")
        f2_v4_cfg = next(w for w in wc.WALLETS if w["key"] == "F2_V4")

        # 1. Config invariants: F2_V4 has moonbag=False, mb_trail=False, max_entry_impact_pct=4.0, block_snow_dng_sec=1800
        self.assertFalse(f2_v4_cfg.get("moonbag"))
        self.assertFalse(f2_v4_cfg.get("mb_trail"))
        self.assertEqual(f2_v4_cfg.get("max_entry_impact_pct"), 4.0)
        self.assertEqual(f2_v4_cfg.get("block_snow_dng_sec"), 1800.0)

        # 2. Impact cap: 4.1% blocks F2_V4 but allows F2; 3.5% allows both
        db_f2 = os.path.join(self.tmp, "f2.db")
        db_f2v4 = os.path.join(self.tmp, "f2v4.db")
        ticks_db = os.path.join(self.tmp, "ticks_f2.db")
        lat_db = os.path.join(self.tmp, "lat_f2.db")
        c_f2 = w2.init_wallet_db(db_f2)
        c_f2v4 = w2.init_wallet_db(db_f2v4)
        lat_conn = w2.init_latency_db(lat_db)
        self.addCleanup(c_f2.close)
        self.addCleanup(c_f2v4.close)
        self.addCleanup(lat_conn.close)

        now_ts = time.time()
        sig = {"liq": 20000.0, "avg_trade": 60.0, "buy_ratio": 0.65, "age": 5.0, "veritas_ok": True}
        last = {"px": 0.01, "vol5": 30000.0, "age": 5.0}
        base_usdc_raw = int(round(10.0 * w2.EUR_USD * 1e6))

        def mk_q(imp_str: str):
            seq = [
                {"outAmount": "1000000000", "priceImpactPct": imp_str},
                {"outAmount": str(int(base_usdc_raw * 0.97)), "priceImpactPct": "0.01"},
            ]
            return lambda *a, **kw: seq.pop(0)

        with mock.patch.object(w2, "TICKS_DB", ticks_db), \
             mock.patch.object(w2, "_fetch_token_decimals", return_value=6), \
             mock.patch.object(w2, "schedule_latency_check"), \
             mock.patch.object(w2.pt, "send_telegram"):
            # Impact 4.1% -> F2 opens, F2_V4 blocked
            with mock.patch.object(w2.pt, "jupiter_quote", side_effect=mk_q("0.041")):
                w2._execute_open_group(
                    [f2_cfg, f2_v4_cfg], {"F2": c_f2, "F2_V4": c_f2v4}, lat_conn,
                    "MintImp41", "IMP41", sig, last, now_ts, w2.HOLD_SECONDS_FRENZY, 30, 15000.0,
                )
            self.assertEqual(c_f2.execute("SELECT COUNT(*) FROM positions WHERE token='MintImp41'").fetchone()[0], 1)
            self.assertEqual(c_f2v4.execute("SELECT COUNT(*) FROM positions WHERE token='MintImp41'").fetchone()[0], 0)

            # Impact 3.5% -> both open
            with mock.patch.object(w2.pt, "jupiter_quote", side_effect=mk_q("0.035")):
                w2._execute_open_group(
                    [f2_cfg, f2_v4_cfg], {"F2": c_f2, "F2_V4": c_f2v4}, lat_conn,
                    "MintImp35", "IMP35", sig, last, now_ts, w2.HOLD_SECONDS_FRENZY, 30, 15000.0,
                )
            self.assertEqual(c_f2v4.execute("SELECT COUNT(*) FROM positions WHERE token='MintImp35'").fetchone()[0], 1)

        # 3. 100% close at TIME_15M on F2_V4 (zero MB75 residual even in strong profit)
        row = c_f2v4.execute(
            "SELECT id, token, symbol, size_eur, entry_px, rem_token_raw, realized_eur FROM positions WHERE token='MintImp35'"
        ).fetchone()
        sell_q = {"outAmount": str(int(base_usdc_raw * 1.5)), "priceImpactPct": "0.01"}
        with mock.patch.object(w2.pt, "jupiter_quote_ex", return_value=(sell_q, "", "")), \
             mock.patch.object(w2, "schedule_latency_check"), \
             mock.patch.object(w2.pt, "send_telegram"):
            # Simulate Step 1 due-exit logic for F2_V4 (moonbag=False -> direct TIME_15M full close)
            self.assertFalse(f2_v4_cfg.get("moonbag"))
            closed_ok = w2.close_full_position(f2_v4_cfg, c_f2v4, lat_conn, row, now_ts + 901.0, "TIME_15M")
        self.assertTrue(closed_ok)
        st = c_f2v4.execute(
            "SELECT status, exit_reason, rem_token_raw, t1_done FROM positions WHERE token='MintImp35'"
        ).fetchone()
        self.assertEqual(st, ("CLOSED", "TIME_15M", 0, 0))

        # 4. Anti-toxic filter SNOW_DNG_30M (read-only alpha_calls.db)
        adb = os.path.join(self.tmp, "alpha_calls.db")
        ac = sqlite3.connect(adb)
        ac.execute(
            "CREATE TABLE calls (id INTEGER PRIMARY KEY, call_ts REAL, sender_username TEXT, "
            "mint TEXT, call_type TEXT, snow_call_type TEXT, snow_is_dangerous INTEGER)"
        )
        # Dangerous call 20m ago -> MUST block
        ac.execute("INSERT INTO calls VALUES (1, ?, 'sn0wiper', 'MintDng20m', 'DANGEROUS', 'DANGEROUS', 1)", (now_ts - 1200.0,))
        # Dangerous call 45m ago -> MUST pass
        ac.execute("INSERT INTO calls VALUES (2, ?, 'sn0wiper', 'MintDng45m', 'DANGEROUS', 'DANGEROUS', 1)", (now_ts - 2700.0,))
        # Non-dangerous CALL 10m ago -> MUST pass
        ac.execute("INSERT INTO calls VALUES (3, ?, 'sn0wiper', 'MintCall10m', 'CALL', 'CALL', 0)", (now_ts - 600.0,))
        # Veritas call -> ignored
        ac.execute("INSERT INTO calls VALUES (4, ?, 'veritas', 'MintVer10m', 'DANGEROUS', NULL, NULL)", (now_ts - 600.0,))
        ac.commit()
        ac.close()

        with mock.patch.object(w2, "ALPHA_CALLS_DB", adb):
            self.assertTrue(w2._has_recent_snow_dangerous("MintDng20m", now_ts, 1800.0))
            self.assertFalse(w2._has_recent_snow_dangerous("MintDng45m", now_ts, 1800.0))
            self.assertFalse(w2._has_recent_snow_dangerous("MintCall10m", now_ts, 1800.0))
            self.assertFalse(w2._has_recent_snow_dangerous("MintVer10m", now_ts, 1800.0))
            self.assertFalse(w2._has_recent_snow_dangerous("MintUnknown", now_ts, 1800.0))

        # Missing DB -> safe fallback False
        with mock.patch.object(w2, "ALPHA_CALLS_DB", os.path.join(self.tmp, "nonexistent.db")):
            self.assertFalse(w2._has_recent_snow_dangerous("MintDng20m", now_ts, 1800.0))


class TestVeritasV3AndSnowUnchanged(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="v4_alpha_")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        import alpha_paper_wallet as apw
        self.apw = apw
        self.calls_db = os.path.join(self.tmp, "alpha_calls.db")
        self.paper_db = os.path.join(self.tmp, "alpha_paper.db")
        self.meme_db = os.path.join(self.tmp, "memecoins.db")
        self.ticks_db = os.path.join(self.tmp, "ticks.db")

        cc = sqlite3.connect(self.calls_db)
        cc.execute(
            "CREATE TABLE calls (id INTEGER PRIMARY KEY, call_ts REAL, sender_id INTEGER, sender_username TEXT, "
            "is_top_caller INTEGER, mint TEXT, symbol TEXT, dex TEXT, entry_jup_ok INTEGER, entry_tok_raw INTEGER, "
            "entry_price_impact REAL, entry_px_dex REAL, entry_liq REAL, entry_mc REAL, entry_vol5 REAL, rc_score REAL, "
            "snow_is_bc INTEGER, snow_top10 REAL, snow_dev REAL, snow_score REAL, "
            "ver_top10 REAL, ver_bundler REAL, ver_dev_linked REAL, ver_tax INTEGER)"
        )
        cc.commit()
        cc.close()

        mc = sqlite3.connect(self.meme_db)
        mc.execute(
            "CREATE TABLE tokens (token_address TEXT PRIMARY KEY, source TEXT, first_seen_utc TEXT, curve_duration_sec REAL)"
        )
        mc.commit()
        mc.close()

        for attr, val in (
            ("CALLS_DB", self.calls_db),
            ("PAPER_DB", self.paper_db),
            ("MEMECOINS_DB", self.meme_db),
            ("TICKS_DB", self.ticks_db),
        ):
            p = mock.patch.object(apw, attr, val)
            p.start()
            self.addCleanup(p.stop)
        p_rt = mock.patch.object(apw, "calc_jup_rt_spread_pct", return_value=1.5)
        p_rt.start()
        self.addCleanup(p_rt.stop)
        p_nt = mock.patch.object(apw, "notify")
        p_nt.start()
        self.addCleanup(p_nt.stop)

        self.pconn = apw.init_paper_db()
        self.addCleanup(self.pconn.close)
        apw.set_meta(self.pconn, "last_call_id", "0")

    def tearDown(self) -> None:
        if self.apw._ALPHA_NM_CONN is not None:
            try:
                self.apw._ALPHA_NM_CONN.close()
            except Exception:
                pass
            self.apw._ALPHA_NM_CONN = None
            self.apw._ALPHA_NM_CONN_PATH = None

    def _insert_token(self, mint: str, source: str, ts_sec: float, curve_sec: float | None) -> None:
        mc = sqlite3.connect(self.meme_db)
        mc.execute(
            "INSERT OR REPLACE INTO tokens VALUES (?, ?, ?, ?)",
            (mint, source, datetime.fromtimestamp(ts_sec, tz=timezone.utc).isoformat(), curve_sec),
        )
        mc.commit()
        mc.close()

    def _insert_veritas_call(
        self, cid: int, call_ts: float, mint: str, dex: str = "raydium",
        imp: float = 2.5, bnd: float | None = 15.0, liq: float = 18000.0,
    ) -> None:
        cc = sqlite3.connect(self.calls_db)
        cc.execute(
            "INSERT INTO calls VALUES (?, ?, 99, 'veritas', 0, ?, ?, ?, 1, 1000000, ?, 0.001, ?, 40000, NULL, 10, "
            "NULL, NULL, NULL, NULL, 18.0, ?, 0.0, 0)",
            (cid, call_ts, mint, f"SYM{cid}", dex, imp, liq, bnd),
        )
        cc.commit()
        cc.close()

    def test_veritas_v3_gating_all_conditions_and_raydium_accepted(self) -> None:
        apw = self.apw
        now_ts = time.time() - 120.0  # older than VER_META_WAIT_SEC so NULL bnd doesn't stall cursor

        # 1. Valid on Raydium: in_DB PIT, curve=90.0, bnd=20.0, VL=3.5, imp=3.0 -> ACCEPTED
        self._insert_token("MintPassRay", "pumpfun_grad", now_ts - 60.0, 90.0)
        self._insert_veritas_call(1, now_ts, "MintPassRay", dex="raydium", imp=3.0, bnd=20.0)

        # 2. Lookahead in_DB (first_seen_utc > call_ts) -> BLOCKED
        self._insert_token("MintLookahead", "pumpfun_grad", now_ts + 30.0, 150.0)
        self._insert_veritas_call(2, now_ts, "MintLookahead", dex="pumpswap", imp=1.5, bnd=10.0)

        # 3. Excluded gecko_fallback_pumpswap -> BLOCKED
        self._insert_token("MintFallback", "gecko_fallback_pumpswap", now_ts - 60.0, 150.0)
        self._insert_veritas_call(3, now_ts, "MintFallback", dex="pumpswap", imp=1.5, bnd=10.0)

        # 4. Curve < 90s -> BLOCKED
        self._insert_token("MintCurve89", "pumpfun_grad", now_ts - 60.0, 89.9)
        self._insert_veritas_call(4, now_ts, "MintCurve89", dex="pumpswap", imp=1.5, bnd=10.0)

        # 5. Curve NULL -> BLOCKED
        self._insert_token("MintCurveNull", "pumpfun_grad", now_ts - 60.0, None)
        self._insert_veritas_call(5, now_ts, "MintCurveNull", dex="pumpswap", imp=1.5, bnd=10.0)

        # 6. Bundler > 20% -> BLOCKED
        self._insert_token("MintBnd21", "pumpfun_grad", now_ts - 60.0, 120.0)
        self._insert_veritas_call(6, now_ts, "MintBnd21", dex="pumpswap", imp=1.5, bnd=20.5)

        # 7. Bundler NULL -> BLOCKED (conservative default)
        self._insert_token("MintBndNull", "pumpfun_grad", now_ts - 60.0, 120.0)
        self._insert_veritas_call(7, now_ts, "MintBndNull", dex="pumpswap", imp=1.5, bnd=None)

        # 8. Imp 3.5% (>3.0%) -> BLOCKED + near_miss IMP_3_TO_5
        self._insert_token("MintImp35", "pumpfun_grad", now_ts - 60.0, 120.0)
        self._insert_veritas_call(8, now_ts, "MintImp35", dex="pumpswap", imp=3.5, bnd=10.0)

        # 9. VL >= 4.0 -> BLOCKED
        self._insert_token("MintVLHigh", "pumpfun_grad", now_ts - 60.0, 120.0)
        self._insert_veritas_call(9, now_ts, "MintVLHigh", dex="pumpswap", imp=1.5, bnd=10.0)

        # 10. Not in memecoins.db -> BLOCKED
        self._insert_veritas_call(10, now_ts, "MintNotInDB", dex="pumpswap", imp=1.5, bnd=10.0)

        def fake_vl(mint: str):
            return 4.2 if mint == "MintVLHigh" else 3.5

        with mock.patch.object(apw, "fetch_live_vl", side_effect=fake_vl):
            apw.poll_new_calls(self.pconn)

        rows = self.pconn.execute("SELECT wallet, mint, dex FROM positions ORDER BY id ASC").fetchall()
        self.assertEqual(rows, [("W_VERITAS_V3", "MintPassRay", "raydium")])

        # Verify IMP_3_TO_5 near_miss was recorded
        tconn = sqlite3.connect(self.ticks_db)
        nm = tconn.execute("SELECT engine, block_reason, token FROM near_miss WHERE token='MintImp35'").fetchone()
        tconn.close()
        self.assertEqual(nm, ("VERITAS", "IMP_3_TO_5", "MintImp35"))

    def test_veritas_v3_exit_state_machine_no_sl25_time30m_and_house_money(self) -> None:
        apw = self.apw
        now_ts = time.time()

        # Position A: drops to -35% (0.65x) at t=10m -> MUST STAY OPEN (no SL_25), then closes TIME_30M at 30m
        self.pconn.execute(
            "INSERT INTO positions (wallet, call_id, entry_ts, caller, mint, symbol, dex, entry_tok_raw, size_eur, last_check_ts) "
            "VALUES ('W_VERITAS_V3', 101, ?, 'veritas', 'MintDrop', 'DROP', 'raydium', 1000, 10.0, 0)",
            (now_ts - 600.0,),
        )
        # Position B: hits 2.0x at t=10m -> 55% HM realized (+5.50€), climbs to 4.0x, retraces -30% to 2.80x -> TP1_HM_TRAIL_30
        self.pconn.execute(
            "INSERT INTO positions (wallet, call_id, entry_ts, caller, mint, symbol, dex, entry_tok_raw, size_eur, last_check_ts) "
            "VALUES ('W_VERITAS_V3', 102, ?, 'veritas', 'MintHM', 'HM', 'pumpswap', 1000, 10.0, 0)",
            (now_ts - 600.0,),
        )
        # Position C: already in HM (tp1_done=1, realized=+5.50€) and reaches 6h without -30% DD -> TP1_HM_TIME_6H
        self.pconn.execute(
            "INSERT INTO positions (wallet, call_id, entry_ts, caller, mint, symbol, dex, entry_tok_raw, size_eur, "
            "peak_mult, last_mult, tp1_done, tp1_mult, realized_eur, last_check_ts) "
            "VALUES ('W_VERITAS_V3', 103, ?, 'veritas', 'Mint6H', 'H6', 'pumpswap', 1000, 10.0, 2.5, 2.2, 1, 2.0, 5.50, 0)",
            (now_ts - 21700.0,),
        )
        self.pconn.commit()

        def q_mult(mult_map):
            def _fn(mint, out_m, amt, use_cache=False):
                m = mult_map[mint]
                out_usdc = int(round(m * apw.ENTRY_USDC * 1_000_000))
                return ({"outAmount": str(out_usdc)}, "", "")
            return _fn

        # Tick 1: Drop=-35% (0.65x), HM=2.0x (triggers 55% partial), 6H=2.2x (within 30% of 2.5x peak, >=6h -> TP1_HM_TIME_6H)
        with mock.patch.object(apw.pt, "jupiter_quote_ex", side_effect=q_mult({"MintDrop": 0.65, "MintHM": 2.0, "Mint6H": 2.2})):
            apw.check_open_positions(self.pconn)

        r_drop = self.pconn.execute("SELECT status, last_mult FROM positions WHERE call_id=101").fetchone()
        self.assertEqual(r_drop, ("OPEN", 0.65))  # NO SL_25!

        r_hm = self.pconn.execute("SELECT status, tp1_done, tp1_mult, realized_eur FROM positions WHERE call_id=102").fetchone()
        self.assertEqual(r_hm, ("OPEN", 1, 2.0, 5.5))

        r_6h = self.pconn.execute("SELECT status, exit_reason, pnl_eur FROM positions WHERE call_id=103").fetchone()
        # pnl = 5.50 + (2.2 - 1.0) * 4.50 = 5.50 + 5.40 = 10.90
        self.assertEqual(r_6h, ("CLOSED", "TP1_HM_TIME_6H", 10.9))

        # Tick 2: HM pumps to 4.0x (peak updates to 4.0x, stays OPEN); Drop reaches 30m at 1.10x -> TIME_30M
        self.pconn.execute("UPDATE positions SET entry_ts=?, last_check_ts=0 WHERE call_id=101", (now_ts - 1810.0,))
        self.pconn.execute("UPDATE positions SET last_check_ts=0 WHERE call_id=102")
        self.pconn.commit()
        with mock.patch.object(apw.pt, "jupiter_quote_ex", side_effect=q_mult({"MintDrop": 1.10, "MintHM": 4.0})):
            apw.check_open_positions(self.pconn)

        r_drop2 = self.pconn.execute("SELECT status, exit_reason, pnl_eur FROM positions WHERE call_id=101").fetchone()
        self.assertEqual(r_drop2, ("CLOSED", "TIME_30M", 1.0))

        r_hm2 = self.pconn.execute("SELECT status, peak_mult FROM positions WHERE call_id=102").fetchone()
        self.assertEqual(r_hm2, ("OPEN", 4.0))

        # Tick 3: HM retraces to 2.80x (-30% from 4.0x peak) -> closes TP1_HM_TRAIL_30
        self.pconn.execute("UPDATE positions SET last_check_ts=0 WHERE call_id=102")
        self.pconn.commit()
        with mock.patch.object(apw.pt, "jupiter_quote_ex", side_effect=q_mult({"MintHM": 2.80})):
            apw.check_open_positions(self.pconn)

        r_hm3 = self.pconn.execute("SELECT status, exit_reason, pnl_eur FROM positions WHERE call_id=102").fetchone()
        # pnl = 5.50 + (2.80 - 1.0) * 4.50 = 5.50 + 8.10 = 13.60
        self.assertEqual(r_hm3, ("CLOSED", "TP1_HM_TRAIL_30", 13.6))

    def test_snow_wallets_untouched_and_veritas_ui_gate_30(self) -> None:
        import sys_commands
        apw = self.apw

        expected_snow = {
            "W_SNOW_PRO", "W_SNOW_PRO25", "W_SNOW_T18", "W_SNOW_T18_SW",
            "W_SNOW_S70_20", "W_SNOW_S70_25", "W_SNOW_S70_GH25", "W_SNOW_S70_GH25_VL2",
            "W_SNOW_T18_GH25", "W_SNOW_T18_CONF",
        }
        self.assertEqual(sys_commands.SNOW_V3_WALLETS, frozenset(expected_snow))
        for wk in ("W_SNOW_S70_25", "W_SNOW_S70_GH25_VL2", "W_SNOW_T18_CONF"):
            self.assertIn(wk, apw.WALLETS)

        # Valid Sn0wiper call opens the 3 active W_SNOW_* wallets (S70_20, S70_GH25, T18_GH25 archived)
        now_ts = time.time()
        cc = sqlite3.connect(self.calls_db)
        cc.execute(
            "INSERT INTO calls VALUES (50, ?, 1, 'sn0wiper', 0, 'MintSnow1', 'SNW', 'pumpswap', 1, 1000, "
            "1.5, 0.001, 12000, 20000, 10000, 10, 0, 20.0, 0.0, 80.0, NULL, NULL, NULL, 0)",
            (now_ts,),
        )
        cc.commit()
        cc.close()
        with mock.patch.object(apw, "get_grads_1h", return_value=30), \
             mock.patch.object(apw, "fetch_live_vl", return_value=1.2):
            apw.poll_new_calls(self.pconn)
        opened_snow = {r[0] for r in self.pconn.execute("SELECT wallet FROM positions WHERE call_id=50")}
        self.assertEqual(
            opened_snow,
            {"W_SNOW_S70_25", "W_SNOW_S70_GH25_VL2", "W_SNOW_T18_CONF"},
        )

        # Verify /alpha veritas UI shows W_VERITAS_V3 with N/30t and archives old Veritas + W_ALPHA/BE
        self.pconn.execute(
            "INSERT INTO positions (wallet, call_id, entry_ts, caller, mint, symbol, entry_tok_raw, size_eur, status, exit_ts, exit_mult, exit_reason, pnl_eur) "
            "VALUES ('W_VERITAS_V3', 201, ?, 'veritas', 'M1', 'V1', 1000, 10.0, 'CLOSED', ?, 1.5, 'TIME_30M', 5.0)",
            (now_ts - 2000, now_ts - 200),
        )
        for idx, arch_wk in enumerate(("W_VERITAS_PTP", "W_VERITAS_CLEAN", "W_VERITAS_BE", "W_VERITAS_FAST", "W_ALPHA", "W_ALPHA_BE"), 210):
            self.pconn.execute(
                "INSERT INTO positions (wallet, call_id, entry_ts, caller, mint, symbol, entry_tok_raw, size_eur, status, exit_ts, exit_mult, exit_reason, pnl_eur) "
                "VALUES (?, ?, ?, 'veritas', 'M2', 'OLD', 1000, 10.0, 'CLOSED', ?, 0.8, 'SL_25', -2.0)",
                (arch_wk, idx, now_ts - 5000, now_ts - 4000),
            )
        self.pconn.commit()

        # Patch alpha_paper.db path in sys_commands via monkeypatching sqlite3.connect or temp symlink?
        # build_alpha_veritas_message uses hardcoded path; test via sqlite3.connect redirect + os.path.exists
        real_exists = sys_commands.os.path.exists
        real_connect = sys_commands.sqlite3.connect

        def fake_exists(p):
            return True if p.endswith("alpha_paper.db") else real_exists(p)

        def fake_connect(dsn, *a, **kw):
            if "alpha_paper.db" in str(dsn):
                return real_connect(f"file:{self.paper_db}?mode=ro", uri=True, timeout=5)
            return real_connect(dsn, *a, **kw)

        with mock.patch.object(sys_commands.os.path, "exists", side_effect=fake_exists), \
             mock.patch.object(sys_commands.sqlite3, "connect", side_effect=fake_connect), \
             mock.patch.object(sys_commands, "LAST_SEEN_FILE", os.path.join(self.tmp, "ls.json")):
            msg = sys_commands.build_alpha_veritas_message()

        self.assertIn("W_VERITAS_V3", msg)
        self.assertIn("1/30t", msg)
        for lbl in ("PTP", "CLEAN", "BE", "FAST", "ALPHA", "ALPHA_BE"):
            self.assertIn(lbl, msg)
        self.assertIn("Archiviati:", msg)


if __name__ == "__main__":
    unittest.main()
