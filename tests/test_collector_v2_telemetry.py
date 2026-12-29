import importlib
import os
import queue
import sys
import tempfile
import types
import unittest
from datetime import datetime, timezone
from unittest import mock

CODE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if CODE_DIR not in sys.path:
    sys.path.insert(0, CODE_DIR)


def _import_collector():
    if "websocket" not in sys.modules:
        try:
            importlib.import_module("websocket")
        except ImportError:
            stub = types.ModuleType("websocket")
            stub.WebSocketApp = object
            sys.modules["websocket"] = stub
    return importlib.import_module("collector")


class TestCollectorV2Telemetry(unittest.TestCase):
    def setUp(self):
        self.col = _import_collector()
        self.tmp = tempfile.TemporaryDirectory()
        self.db_patch = mock.patch.object(
            self.col, "DB_PATH", os.path.join(self.tmp.name, "memecoins.db")
        )
        self.db_patch.start()
        # Drain queues & reset in-flight sets so each test starts clean
        while not self.col._async_task_queue.empty():
            self.col._async_task_queue.get_nowait()
        while not self.col._async_result_queue.empty():
            self.col._async_result_queue.get_nowait()
        while not self.col.migration_queue.empty():
            self.col.migration_queue.get_nowait()
        with self.col._inflight_lock:
            self.col._inflight_rc.clear()
            self.col._inflight_gate_a.clear()
            self.col._inflight_gate_b.clear()
            self.col._gate_b_done.clear()
            self.col._gate_a_retries.clear()
        self.conn = self.col.init_db()

    def tearDown(self):
        self.conn.close()
        self.db_patch.stop()
        self.tmp.cleanup()

    def test_zero_credit_rugcheck_t0_extraction_and_delay_guard(self):
        fs_utc = "2026-12-29T07:00:00+00:00"
        payload = {
            "score_normalised": 12,
            "creator": "DevWallet1111111111111111111111111111111111",
            "creatorBalance": 50_000_000,
            "totalHolders": 412,
            "rugged": False,
            "detectedAt": "2026-12-29T06:57:00+00:00",
            "token": {
                "mintAuthority": None,
                "freezeAuthority": None,
                "supply": 1_000_000_000,
                "decimals": 6,
            },
            "tokenMeta": {"mutable": True},
            "markets": [{"pubkey": "AmmPool111111111111111111111111111111111111", "lp": {"lpLockedPct": 99.5}}],
            "topHolders": [
                {"address": "AmmPool111111111111111111111111111111111111", "owner": "AmmPool111111111111111111111111111111111111", "pct": 35.0},
                {"address": "H1", "owner": "", "pct": 8.5},
                {"address": "H2", "owner": "", "pct": 4.0},
                {"address": "H3", "owner": "", "pct": 2.5},
                {"address": "H4", "owner": "", "pct": 2.0},
                {"address": "H5", "owner": "", "pct": 1.0},
                {"address": "H6", "owner": "", "pct": 0.5},
            ],
            "risks": [{"name": "Mutable metadata"}],
        }
        # Within 180s -> T0 fields populated
        now_t0 = datetime(2026, 12, 29, 7, 1, 30, tzinfo=timezone.utc)
        res_t0 = self.col.parse_rugcheck_report(payload, fs_utc, now_dt=now_t0)
        self.assertIsNotNone(res_t0)
        self.assertEqual(res_t0["deployer_wallet"], "DevWallet1111111111111111111111111111111111")
        self.assertAlmostEqual(res_t0["dev_hold_pct_t0"], 5.0, places=3)
        self.assertEqual(res_t0["rc_total_holders_t0"], 412)
        self.assertAlmostEqual(res_t0["top1_clean_t0"], 8.5, places=2)
        self.assertAlmostEqual(res_t0["top5_clean_t0"], 18.0, places=2)
        self.assertAlmostEqual(res_t0["top10_clean_t0"], 18.5, places=2)
        self.assertEqual(res_t0["rc_rugged_t0"], 0)
        self.assertEqual(res_t0["rc_mutable_meta"], 1)
        self.assertEqual(res_t0["rc_markets_count_t0"], 1)
        self.assertAlmostEqual(res_t0["curve_dur"], 180.0, places=1)

        # Past 180s -> T0 fields guarded to None
        now_late = datetime(2026, 12, 29, 7, 5, 0, tzinfo=timezone.utc)
        res_late = self.col.parse_rugcheck_report(payload, fs_utc, now_dt=now_late)
        self.assertIsNone(res_late["deployer_wallet"])
        self.assertIsNone(res_late["dev_hold_pct_t0"])
        self.assertIsNone(res_late["rc_total_holders_t0"])
        self.assertIsNone(res_late["top1_clean_t0"])
        self.assertIsNone(res_late["top5_clean_t0"])
        self.assertIsNone(res_late["rc_rugged_t0"])
        self.assertIsNone(res_late["rc_mutable_meta"])
        self.assertIsNone(res_late["rc_markets_count_t0"])

    def test_zero_credit_dexscreener_socials_and_pumpportal_nullable(self):
        pair = {
            "info": {
                "socials": [
                    {"type": "twitter", "url": "https://x.com/testcoin"},
                    {"type": "telegram", "url": "https://t.me/testcoin"},
                ],
                "websites": [{"label": "Website", "url": "https://testcoin.xyz"}],
            }
        }
        self.assertEqual(self.col.extract_dex_socials(pair), (1, 1, 1, 3))
        self.assertEqual(self.col.extract_dex_socials({}), (0, 0, 0, 0))

        # PumpPortal with meta & without meta (nullable)
        mint_a = "MintPP1111111111111111111111111111111111111"
        mint_b = "MintPP2222222222222222222222222222222222222"
        self.col._note_migration(mint_a, meta={"pp_pool": "pump-amm", "pp_mc_sol": 385.5})
        self.col._note_migration(mint_b)
        ws_n, fb_n = self.col.drain_migration_queue(self.conn, "2026-12-29T07:00:00+00:00")
        self.assertEqual((ws_n, fb_n), (2, 0))
        row_a = self.conn.execute("SELECT pp_pool, pp_mc_sol FROM tokens WHERE token_address=?", (mint_a,)).fetchone()
        row_b = self.conn.execute("SELECT pp_pool, pp_mc_sol FROM tokens WHERE token_address=?", (mint_b,)).fetchone()
        self.assertEqual(row_a, ("pump-amm", 385.5))
        self.assertEqual(row_b, (None, None))

    def test_single_writer_async_worker_gate_a_gate_b_and_dedup(self):
        now_ts = int(datetime.now(timezone.utc).timestamp())
        fs_5m_ago = datetime.fromtimestamp(now_ts - 360, tz=timezone.utc).isoformat()
        mint_pg = "MintPG1111111111111111111111111111111111111"
        mint_fb = "MintFB1111111111111111111111111111111111111"

        # Insert 1 valid pumpfun_grad (age 6m -> eligible for Gate A +5m AND Gate B 5-10m)
        # and 1 gecko_fallback_pumpswap (must be excluded from BOTH Gate A and Gate B)
        self.conn.execute(
            "INSERT INTO tokens (token_address, first_seen_utc, last_seen_utc, source, status, next_snapshot_at) "
            "VALUES (?, ?, ?, 'pumpfun_grad', 'active', 0)",
            (mint_pg, fs_5m_ago, fs_5m_ago),
        )
        self.conn.execute(
            "INSERT INTO tokens (token_address, first_seen_utc, last_seen_utc, source, status, next_snapshot_at) "
            "VALUES (?, ?, ?, 'gecko_fallback_pumpswap', 'active', 0)",
            (mint_fb, fs_5m_ago, fs_5m_ago),
        )
        self.conn.commit()

        dex_pairs = [
            {
                "baseToken": {"address": mint_pg, "symbol": "PG1", "name": "PumpGrad1"},
                "pairAddress": "PairPG1111111111111111111111111111111111111",
                "dexId": "pumpswap",
                "priceUsd": "0.0012",
                "priceNative": "0.00001",
                "liquidity": {"usd": 22000.0},
                "fdv": 120000.0,
                "marketCap": 120000.0,
                "volume": {"m5": 18000.0, "h1": 40000.0, "h24": 40000.0},
                "txns": {"m5": {"buys": 30, "sells": 20}, "h1": {"buys": 60, "sells": 40}},
                "priceChange": {"m5": 12.5, "h1": 45.0},
                "boosts": {"active": 2},
                "info": {"socials": [{"type": "twitter", "url": "https://x.com/pg1"}], "websites": []},
            },
            {
                "baseToken": {"address": mint_fb, "symbol": "FB1", "name": "Fallback1"},
                "pairAddress": "PairFB1111111111111111111111111111111111111",
                "dexId": "pumpswap",
                "priceUsd": "0.0020",
                "liquidity": {"usd": 25000.0},
                "volume": {"m5": 20000.0, "h1": 20000.0},
                "txns": {"m5": {"buys": 35, "sells": 20}, "h1": {"buys": 35, "sells": 20}},
            },
        ]

        fresh_budget = self.col.HeliusBudgetGuard()
        with mock.patch.object(self.col, "HELIUS_RPC_URL", "https://rpc.example/?api-key=test"), \
             mock.patch.object(self.col, "HELIUS_ENHANCED_TX_URL", "https://api.example/{}/tx?api-key=test"), \
             mock.patch.object(self.col, "_helius_budget", fresh_budget), \
             mock.patch.object(self.col, "fetch_latest_solana_tokens", return_value=[]), \
             mock.patch.object(self.col, "update_boost_flags", return_value=0), \
             mock.patch.object(self.col, "_check_ws_stall"), \
             mock.patch.dict(self.col._ws_state, {"connected": True, "stalled": False, "fallback_active": False}), \
             mock.patch.object(self.col.session, "get", return_value=mock.Mock(status_code=200, json=lambda: dex_pairs, raise_for_status=lambda: None)) as main_get:
            self.col.collect_cycle(self.conn)
            # Main cycle ONLY called DexScreener batch (1 GET), zero RugCheck/Helius blocking!
            self.assertEqual(main_get.call_count, 1)

        # Verify snapshot 0-credit columns + socials saved immediately
        snap_row = self.conn.execute(
            "SELECT price_chg_m5, price_chg_h1, boosts_active FROM snapshots WHERE token_address=?", (mint_pg,)
        ).fetchone()
        self.assertEqual(snap_row, (12.5, 45.0, 2))
        soc_row = self.conn.execute(
            "SELECT has_x, has_tg, has_web, socials_count FROM tokens WHERE token_address=?", (mint_pg,)
        ).fetchone()
        self.assertEqual(soc_row, (1, 0, 0, 1))

        # Drain queued async tasks: expect RC for both tokens, Gate A (+5m=300) ONLY for mint_pg, Gate B ONLY for mint_pg
        tasks = []
        while not self.col._async_task_queue.empty():
            tasks.append(self.col._async_task_queue.get_nowait())
        gate_a_tasks = [t for t in tasks if t[0] == "gate_a"]
        gate_b_tasks = [t for t in tasks if t[0] == "gate_b"]
        self.assertEqual(len(gate_a_tasks), 1)
        self.assertEqual(gate_a_tasks[0][1], mint_pg)
        self.assertEqual(gate_a_tasks[0][2], 300)
        self.assertEqual(len(gate_b_tasks), 1)
        self.assertEqual(gate_b_tasks[0][1], mint_pg)

        # Execute Gate A & Gate B via process_one_async_task with mocked worker HTTP
        fake_ga_resp = mock.Mock(
            status_code=200,
            json=lambda: {
                "result": {
                    "token_accounts": [
                        {"owner": "W1", "amount": 500_000},
                        {"owner": "W2", "amount": 499_990},
                        {"owner": "Dust", "amount": 10},  # < 0.01% of 1M
                    ]
                }
            },
        )
        fake_gb_resp = mock.Mock(
            status_code=200,
            json=lambda: [
                {"feePayer": "BotA"}, {"feePayer": "BotA"}, {"feePayer": "BotA"},
                {"feePayer": "BotA"}, {"feePayer": "BotA"},
                {"feePayer": "UserB"}, {"feePayer": "UserB"},
                {"feePayer": "UserC"}, {"feePayer": "UserD"}, {"feePayer": "UserE"},
                {"noFeePayer": True},  # malformed/missing feePayer handled safely
            ],
        )
        fake_wsess = mock.Mock()
        fake_wsess.post.return_value = fake_ga_resp
        fake_wsess.get.return_value = fake_gb_resp

        with mock.patch.object(self.col, "HELIUS_RPC_URL", "https://rpc.example/?api-key=test"), \
             mock.patch.object(self.col, "HELIUS_ENHANCED_TX_URL", "https://api.example/{}/tx?api-key=test"), \
             mock.patch.object(self.col, "_helius_rate_limit_wait"):
            res_a = self.col.process_one_async_task(gate_a_tasks[0], http_sess=fake_wsess, budget=fresh_budget)
            res_b = self.col.process_one_async_task(gate_b_tasks[0], http_sess=fake_wsess, budget=fresh_budget)
        self.col._put_async_result(res_a)
        self.col._put_async_result(res_b)

        flushed = self.col.flush_async_results(self.conn)
        self.assertEqual(flushed["ha_ok"], 1)
        self.assertEqual(flushed["hb_ok"], 1)

        # Verify holder_checkpoints + retrocompatible snapshots update
        hc_cp = self.conn.execute(
            "SELECT holder_count, real_holder_count, liq_usd FROM holder_checkpoints WHERE mint=? AND checkpoint_sec=300",
            (mint_pg,),
        ).fetchone()
        self.assertEqual(hc_cp, (3, 2, 22000.0))
        snap_hc = self.conn.execute(
            "SELECT holder_count, real_holder_count FROM snapshots WHERE token_address=?", (mint_pg,)
        ).fetchone()
        self.assertEqual(snap_hc, (3, 2))

        # Verify token_microstructure math: 10 valid signers, 5 unique (BotA=5, UserB=2, C=1, D=1, E=1)
        # tx_per_signer = 10/5 = 2.0, repeat_signer_pct = 2/5 = 40.0%, top1_signer_share_pct = 5/10 = 50.0%
        ms = self.conn.execute(
            "SELECT tx_sample_n, unique_signers, tx_per_signer, repeat_signer_pct, top1_signer_share_pct "
            "FROM token_microstructure WHERE mint=?",
            (mint_pg,),
        ).fetchone()
        self.assertEqual(ms, (10, 5, 2.0, 40.0, 50.0))

        # Re-run collect_cycle with next_snapshot_at=0: Gate B must NOT enqueue mint_pg a second time!
        self.conn.execute("UPDATE tokens SET next_snapshot_at = 0 WHERE token_address = ?", (mint_pg,))
        self.conn.commit()
        with mock.patch.object(self.col, "HELIUS_RPC_URL", "https://rpc.example/?api-key=test"), \
             mock.patch.object(self.col, "HELIUS_ENHANCED_TX_URL", "https://api.example/{}/tx?api-key=test"), \
             mock.patch.object(self.col, "_helius_budget", fresh_budget), \
             mock.patch.object(self.col, "fetch_latest_solana_tokens", return_value=[]), \
             mock.patch.object(self.col, "update_boost_flags", return_value=0), \
             mock.patch.object(self.col, "_check_ws_stall"), \
             mock.patch.dict(self.col._ws_state, {"connected": True, "stalled": False, "fallback_active": False}), \
             mock.patch.object(self.col.session, "get", return_value=mock.Mock(status_code=200, json=lambda: dex_pairs, raise_for_status=lambda: None)):
            self.col.collect_cycle(self.conn)
        tasks2 = []
        while not self.col._async_task_queue.empty():
            tasks2.append(self.col._async_task_queue.get_nowait())
        self.assertEqual([t for t in tasks2 if t[0] == "gate_b"], [])

    def test_helius_budget_caps_utc_reset_and_429_circuit_breaker(self):
        day1 = datetime(2026, 12, 29, 10, 0, 0, tzinfo=timezone.utc)
        day2 = datetime(2026, 12, 30, 0, 1, 0, tzinfo=timezone.utc)

        # 1) Gate A & Gate B caps + total hard cap (small custom caps to test exact boundaries)
        g = self.col.HeliusBudgetGuard(gate_a_cap=2, gate_b_cap=1, credit_cap=120, circuit_429_limit=3)
        g.day_utc = "2026-12-29"
        self.assertTrue(g.can_spend("A", day1))
        g.record_call("A", 200, day1)  # 10 cr
        self.assertTrue(g.can_spend("A", day1))
        g.record_call("A", 200, day1)  # 20 cr -> Gate A cap (2/2) reached
        self.assertFalse(g.can_spend("A", day1))
        self.assertTrue(g.can_spend("B", day1))
        g.record_call("B", 200, day1)  # 120 cr -> Gate B cap (1/1) & total cap (120/120) reached
        self.assertFalse(g.can_spend("B", day1))
        self.assertEqual(g.snapshot(day1)["credits_used"], 120)

        # Reset at 00:00 UTC next day
        self.assertTrue(g.can_spend("A", day2))
        self.assertTrue(g.can_spend("B", day2))
        self.assertEqual(g.snapshot(day2)["credits_used"], 0)

        # 2) Circuit breaker on 3 consecutive 429s (200 resets streak)
        g2 = self.col.HeliusBudgetGuard(gate_a_cap=1000, gate_b_cap=100, credit_cap=20000, circuit_429_limit=3)
        g2.day_utc = "2026-12-29"
        with mock.patch.object(self.col, "_alert_helius_error") as alert_mock:
            g2.record_call("A", 429, day1)
            g2.record_call("A", 429, day1)
            g2.record_call("A", 200, day1)  # resets consecutive 429 counter
            self.assertFalse(g2.circuit_open)
            g2.record_call("A", 429, day1)
            g2.record_call("A", 429, day1)
            self.assertFalse(g2.circuit_open)
            g2.record_call("B", 429, day1)  # 3rd consecutive 429 -> OPEN!
            self.assertTrue(g2.circuit_open)
            self.assertFalse(g2.can_spend("A", day1))
            self.assertFalse(g2.can_spend("B", day1))
            self.assertEqual(alert_mock.call_count, 1)

        # Next UTC day closes circuit automatically
        self.assertTrue(g2.can_spend("A", day2))
        self.assertFalse(g2.circuit_open)

    def test_parse_microstructure_empty_and_malformed(self):
        self.assertEqual(self.col.parse_helius_microstructure([]), {
            "tx_sample_n": 0, "unique_signers": 0,
            "tx_per_signer": None, "repeat_signer_pct": None, "top1_signer_share_pct": None,
        })
        self.assertEqual(self.col.parse_helius_microstructure(None)["tx_sample_n"], 0)
        self.assertEqual(self.col.parse_helius_microstructure([{"foo": "bar"}])["tx_sample_n"], 0)

    def test_dev_hold_pct_creator_none_vs_zero_and_decimals_fallback(self):
        fs_utc = "2026-12-29T07:00:00+00:00"
        now_t0 = datetime(2026, 12, 29, 7, 1, 0, tzinfo=timezone.utc)
        base = {
            "score_normalised": 10,
            "token": {"mintAuthority": None, "freezeAuthority": None, "supply": 1_000_000_000, "decimals": 6},
        }
        # 1) creator=None + creatorBalance=0 -> dev_hold_pct_t0 MUST be None (not 0.0)
        p_none = dict(base, creator=None, creatorBalance=0)
        r_none = self.col.parse_rugcheck_report(p_none, fs_utc, now_dt=now_t0)
        self.assertIsNone(r_none["deployer_wallet"])
        self.assertIsNone(r_none["dev_hold_pct_t0"])

        # 2) creator present + creatorBalance=0 -> 0.0
        p_zero = dict(base, creator="DevZero111111111111111111111111111111111111", creatorBalance=0)
        r_zero = self.col.parse_rugcheck_report(p_zero, fs_utc, now_dt=now_t0)
        self.assertEqual(r_zero["deployer_wallet"], "DevZero111111111111111111111111111111111111")
        self.assertEqual(r_zero["dev_hold_pct_t0"], 0.0)

        # 3) Fallback when raw_pct > 100.0 (creatorBalance raw-scaled 6 decs, supply human-scaled): 50M / 1B = 5.0%
        p_scaled = dict(base, creator="DevScale11111111111111111111111111111111111", creatorBalance=50_000_000 * (10 ** 6))
        r_scaled = self.col.parse_rugcheck_report(p_scaled, fs_utc, now_dt=now_t0)
        self.assertAlmostEqual(r_scaled["dev_hold_pct_t0"], 5.0, places=4)

        # 4) Still out of [0, 100] even after decimal division -> None
        p_huge = dict(base, creator="DevHuge111111111111111111111111111111111111", creatorBalance=5_000_000_000 * (10 ** 6))
        r_huge = self.col.parse_rugcheck_report(p_huge, fs_utc, now_dt=now_t0)
        self.assertIsNone(r_huge["dev_hold_pct_t0"])

    def test_helius_budget_persistence_reload_and_db_floor(self):
        dt = datetime(2026, 12, 29, 10, 0, 0, tzinfo=timezone.utc)
        # Seed today's DB rows: 3 holder_checkpoints (30 cr) + 1 token_microstructure (100 cr) = 130 cr floor
        for i, cp in enumerate((0, 300, 900)):
            self.conn.execute(
                "INSERT INTO holder_checkpoints (mint, checkpoint_sec, sampled_at_utc, holder_count, real_holder_count, liq_usd) "
                "VALUES (?, ?, ?, 50, 40, 15000.0)",
                (f"MintFloor{i}", cp, "2026-12-29T08:00:00+00:00"),
            )
        self.conn.execute(
            "INSERT INTO token_microstructure (mint, pair_address, sampled_at_utc, age_sec, liq_usd, tx_m5, tx_sample_n, unique_signers) "
            "VALUES ('MintFloorB', 'PairB', '2026-12-29T08:30:00+00:00', 400, 20000.0, 40, 20, 10)"
        )
        self.conn.commit()

        # First load with no saved state -> floored from DB (3 A, 1 B, 130 cr)
        g1 = self.col.HeliusBudgetGuard()
        snap1 = self.col.load_helius_budget_state(self.conn, budget=g1, now_dt=dt)
        self.assertEqual(snap1["gate_a_calls"], 3)
        self.assertEqual(snap1["gate_b_calls"], 1)
        self.assertEqual(snap1["credits_used"], 130)
        self.assertFalse(snap1["circuit_open"])

        # Trip circuit breaker (3x429) and persist
        with mock.patch.object(self.col, "_alert_helius_error"):
            g1.record_call("A", 429, dt)
            g1.record_call("A", 429, dt)
            g1.record_call("A", 429, dt)
        self.assertTrue(g1.circuit_open)
        self.assertTrue(self.col.save_helius_budget_state(self.conn, budget=g1, now_dt=dt))

        # Simulated restart with brand-new guard -> keeps 160 cr AND circuit_open=True!
        g2 = self.col.HeliusBudgetGuard()
        snap2 = self.col.load_helius_budget_state(self.conn, budget=g2, now_dt=dt)
        self.assertEqual(snap2["gate_a_calls"], 6)
        self.assertEqual(snap2["credits_used"], 160)
        self.assertTrue(snap2["circuit_open"])
        self.assertFalse(g2.can_spend("A", dt))

    def test_gate_a_retry_on_transient_miss_and_stop_after_3(self):
        mint = "MintRetryA111111111111111111111111111111111"
        fs = "2026-12-29T07:00:00+00:00"
        self.conn.execute(
            "INSERT INTO tokens (token_address, first_seen_utc, last_seen_utc, source, status, next_snapshot_at, next_holder_cp_idx) "
            "VALUES (?, ?, ?, 'pumpfun_grad', 'active', 0, 0)",
            (mint, fs, fs),
        )
        self.conn.commit()

        # Miss 1 & 2 -> next_holder_cp_idx stays 0 (eligible to retry)
        for attempt in (1, 2):
            self.col._put_async_result(("gate_a_miss", mint, 0))
            self.col.flush_async_results(self.conn)
            idx = self.conn.execute("SELECT next_holder_cp_idx FROM tokens WHERE token_address=?", (mint,)).fetchone()[0]
            self.assertEqual(idx, 0, f"Should not advance on attempt {attempt}")

        # Miss 3 -> reaches HELIUS_GATE_A_MAX_RETRIES (3) -> advances to 1 and clears retry counter
        self.col._put_async_result(("gate_a_miss", mint, 0))
        self.col.flush_async_results(self.conn)
        idx = self.conn.execute("SELECT next_holder_cp_idx FROM tokens WHERE token_address=?", (mint,)).fetchone()[0]
        self.assertEqual(idx, 1)
        self.assertNotIn((mint, 0), self.col._gate_a_retries)

        # Now on cp_sec=300 (idx 1), a single miss followed by ok advances to 2 and clears retries
        self.col._put_async_result(("gate_a_miss", mint, 300))
        self.col.flush_async_results(self.conn)
        self.assertEqual(self.col._gate_a_retries.get((mint, 300)), 1)
        self.col._put_async_result(("gate_a_ok", mint, 300, fs, 42, 30, 18000.0))
        self.col.flush_async_results(self.conn)
        idx2 = self.conn.execute("SELECT next_holder_cp_idx FROM tokens WHERE token_address=?", (mint,)).fetchone()[0]
        self.assertEqual(idx2, 2)
        self.assertNotIn((mint, 300), self.col._gate_a_retries)

    def test_put_async_result_releases_inflight_on_queue_full(self):
        tiny_q = queue.Queue(maxsize=1)
        tiny_q.put_nowait(("dummy",))
        with self.col._inflight_lock:
            self.col._inflight_rc.add("MintRC")
            self.col._inflight_gate_a.add(("MintGA", 300))
            self.col._inflight_gate_b.add("MintGB")
        with mock.patch.object(self.col, "_async_result_queue", tiny_q):
            self.assertFalse(self.col._put_async_result(("rc_ok", "MintRC", {})))
            self.assertFalse(self.col._put_async_result(("gate_a_miss", "MintGA", 300)))
            self.assertFalse(self.col._put_async_result(("gate_b_miss", "MintGB")))
        self.assertNotIn("MintRC", self.col._inflight_rc)
        self.assertNotIn(("MintGA", 300), self.col._inflight_gate_a)
        self.assertNotIn("MintGB", self.col._inflight_gate_b)

    def test_prune_gate_b_done_ttl_and_max_size(self):
        now_ts = 2_000_000_000.0
        with self.col._inflight_lock:
            self.col._gate_b_done["OldMint"] = now_ts - (self.col.GATE_B_DONE_TTL_SEC + 60)
            self.col._gate_b_done["Fresh1"] = now_ts - 120
            self.col._gate_b_done["Fresh2"] = now_ts - 60
            self.col._gate_b_done["Fresh3"] = now_ts - 10
        with mock.patch.object(self.col, "GATE_B_DONE_MAX_SIZE", 2):
            removed = self.col.prune_gate_b_done(now_ts=now_ts)
        self.assertEqual(removed, 2)
        self.assertEqual(set(self.col._gate_b_done.keys()), {"Fresh2", "Fresh3"})

    def test_notify_tg_thread_local_session_isolation(self):
        import threading
        self.assertIs(self.col._get_tg_session(), self.col.session)
        bg_sess = []
        t = threading.Thread(target=lambda: bg_sess.append(self.col._get_tg_session()))
        t.start()
        t.join(timeout=5.0)
        self.assertEqual(len(bg_sess), 1)
        self.assertIsNot(bg_sess[0], self.col.session)

    def test_gate_a_retries_pruned_when_token_leaves_active(self):
        now_ts = int(datetime.now(timezone.utc).timestamp())
        fs_3m_ago = datetime.fromtimestamp(now_ts - 180, tz=timezone.utc).isoformat()
        mint_dead = "MintDeadA1111111111111111111111111111111111"
        mint_alive = "MintAlive1111111111111111111111111111111111"
        self.conn.execute(
            "INSERT INTO tokens (token_address, first_seen_utc, last_seen_utc, source, status, next_snapshot_at) "
            "VALUES (?, ?, ?, 'pumpfun_grad', 'active', 0)",
            (mint_dead, fs_3m_ago, fs_3m_ago),
        )
        self.conn.commit()
        with self.col._inflight_lock:
            self.col._gate_a_retries[(mint_dead, 0)] = 2
            self.col._gate_a_retries[(mint_alive, 0)] = 1

        # DexScreener reports liq=100 (<500 at age>=2m -> status='dead')
        dex_pairs = [{
            "baseToken": {"address": mint_dead, "symbol": "DEAD", "name": "DeadCoin"},
            "pairAddress": "PairDead11111111111111111111111111111111111",
            "dexId": "pumpswap",
            "priceUsd": "0.00001",
            "liquidity": {"usd": 100.0},
            "volume": {"m5": 0.0, "h1": 0.0, "h24": 0.0},
            "txns": {"m5": {"buys": 0, "sells": 0}, "h1": {"buys": 0, "sells": 0}},
        }]
        with mock.patch.object(self.col, "fetch_latest_solana_tokens", return_value=[]), \
             mock.patch.object(self.col, "update_boost_flags", return_value=0), \
             mock.patch.object(self.col, "_check_ws_stall"), \
             mock.patch.dict(self.col._ws_state, {"connected": True, "stalled": False, "fallback_active": False}), \
             mock.patch.object(self.col.session, "get", return_value=mock.Mock(status_code=200, json=lambda: dex_pairs, raise_for_status=lambda: None)):
            self.col.collect_cycle(self.conn)

        st = self.conn.execute("SELECT status FROM tokens WHERE token_address=?", (mint_dead,)).fetchone()[0]
        self.assertEqual(st, "dead")
        self.assertNotIn((mint_dead, 0), self.col._gate_a_retries)
        self.assertEqual(self.col._gate_a_retries.get((mint_alive, 0)), 1)


if __name__ == "__main__":
    unittest.main()
