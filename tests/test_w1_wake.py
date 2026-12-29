import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock
from zoneinfo import ZoneInfo

CODE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if CODE_DIR not in sys.path:
    sys.path.insert(0, CODE_DIR)

import wallets_config as wc
import wave2_trader as w2
import wave2_ui as w2ui

ROME = ZoneInfo("Europe/Rome")


def _ts_rome(hour: int, minute: int = 0) -> float:
    return datetime(2026, 12, 29, hour, minute, 0, tzinfo=ROME).timestamp()


def _make_series(
    now_ts: float,
    *,
    staleness_sec: float = 15.0,
    prev_txs: tuple[int, int, int] = (10, 15, 18),
    prev_pxs: tuple[float, float, float] = (0.0100, 0.0100, 0.0100),
    prev_liq: float = 25000.0,
    cur_px: float = 0.0105,
    cur_liq: float = 28000.0,
    cur_vol5: float = 5000.0,
    cur_buys5: int = 24,
    cur_sells5: int = 16,
) -> list[dict]:
    t_trig = now_ts - staleness_sec
    return [
        {"ts": t_trig - 1800, "px": prev_pxs[0], "liq": prev_liq, "vol5": 400.0, "buys5": prev_txs[0] // 2, "txns5": prev_txs[0], "age": 210.0},
        {"ts": t_trig - 1200, "px": prev_pxs[1], "liq": prev_liq, "vol5": 500.0, "buys5": prev_txs[1] // 2, "txns5": prev_txs[1], "age": 220.0},
        {"ts": t_trig - 600,  "px": prev_pxs[2], "liq": prev_liq, "vol5": 600.0, "buys5": prev_txs[2] // 2, "txns5": prev_txs[2], "age": 230.0},
        {"ts": t_trig,        "px": cur_px,      "liq": cur_liq,  "vol5": cur_vol5, "buys5": cur_buys5, "txns5": cur_buys5 + cur_sells5, "age": 240.0},
    ]


def _make_meta(now_ts: float, *, age_min: float = 240.0, source: str = "pumpfun_grad") -> dict:
    fs_iso = datetime.fromtimestamp(now_ts - age_min * 60.0, tz=timezone.utc).isoformat()
    return {"symbol": "WAKETOK", "first_seen_utc": fs_iso, "source": source}


class TestW1Wake(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "wave2_w1_wake.db")
        self.lat_path = os.path.join(self.tmp.name, "wave2_latency.db")
        self.conn = w2.init_wallet_db(self.db_path)
        self.lat_conn = w2.init_latency_db(self.lat_path)
        self.w_cfg = dict(next(w for w in wc.WALLETS if w["key"] == "W1_WAKE"))
        self.w_cfg["db"] = self.db_path
        w2._PEAK_PX.clear()
        w2._CONFIRM_GATE.clear()
        w2._CLOSE_RETRY_STATE.clear()
        w2._WAKE_OUTSIDE_SEEN.clear()

    def tearDown(self):
        self.conn.close()
        self.lat_conn.close()
        self.tmp.cleanup()

    def test_valid_entry_inside_06_12_rome(self):
        for h, m in ((6, 0), (8, 30), (11, 59)):
            now_ts = _ts_rome(h, m)
            ser = _make_series(now_ts)
            meta = _make_meta(now_ts, age_min=240.0)
            self.assertTrue(w2._wake_series_prefilter(ser, now_ts))
            ok, sig = w2.check_wake_signal(ser, meta, now_ts)
            self.assertTrue(ok, f"Expected valid at {h:02d}:{m:02d}, got {sig}")
            self.assertAlmostEqual(sig["liq"], 28000.0)
            self.assertAlmostEqual(sig["buy_ratio"], 0.60, places=2)

    def test_outside_06_12_rome_blocks_and_flags_near_miss(self):
        for h, m in ((5, 55), (12, 5), (22, 15)):
            now_ts = _ts_rome(h, m)
            ser = _make_series(now_ts)
            meta = _make_meta(now_ts, age_min=300.0)
            ok, sig = w2.check_wake_signal(ser, meta, now_ts)
            self.assertFalse(ok)
            self.assertEqual(sig["reason"], "WAKE_OUTSIDE_06_12")

    def test_all_critical_entry_guards(self):
        now_ts = _ts_rome(9, 15)
        base_ser = _make_series(now_ts)
        base_meta = _make_meta(now_ts)

        # Age < 120 or > 720
        ok, s = w2.check_wake_signal(base_ser, _make_meta(now_ts, age_min=119.0), now_ts)
        self.assertFalse(ok); self.assertEqual(s["reason"], "age")
        ok, s = w2.check_wake_signal(base_ser, _make_meta(now_ts, age_min=725.0), now_ts)
        self.assertFalse(ok); self.assertEqual(s["reason"], "age")

        # Stale trigger snapshot (> 90s)
        ok, s = w2.check_wake_signal(_make_series(now_ts, staleness_sec=95.0), base_meta, now_ts)
        self.assertFalse(ok); self.assertEqual(s["reason"], "stale")

        # Liq < 15k, Liq > 150k, Liq < prev_liq
        ok, s = w2.check_wake_signal(_make_series(now_ts, cur_liq=14900.0, prev_liq=14000.0), base_meta, now_ts)
        self.assertFalse(ok); self.assertEqual(s["reason"], "liq")
        ok, s = w2.check_wake_signal(_make_series(now_ts, cur_liq=155000.0, prev_liq=150000.0), base_meta, now_ts)
        self.assertFalse(ok); self.assertEqual(s["reason"], "liq")
        ok, s = w2.check_wake_signal(_make_series(now_ts, cur_liq=24000.0, prev_liq=25000.0), base_meta, now_ts)
        self.assertFalse(ok); self.assertEqual(s["reason"], "liq_drop")

        # Quiet avg_tx_m5 > 18
        ok, s = w2.check_wake_signal(_make_series(now_ts, prev_txs=(20, 20, 20)), base_meta, now_ts)
        self.assertFalse(ok); self.assertEqual(s["reason"], "not_quiet")

        # Wake tx_m5 < 35, vol_m5 < 3500, BuyR < 58%, price <= 1.03 * max3
        ok, s = w2.check_wake_signal(_make_series(now_ts, cur_buys5=21, cur_sells5=13), base_meta, now_ts)
        self.assertFalse(ok); self.assertEqual(s["reason"], "tx_low")
        ok, s = w2.check_wake_signal(_make_series(now_ts, cur_vol5=3400.0), base_meta, now_ts)
        self.assertFalse(ok); self.assertEqual(s["reason"], "vol_low")
        ok, s = w2.check_wake_signal(_make_series(now_ts, cur_buys5=22, cur_sells5=18), base_meta, now_ts)
        self.assertFalse(ok); self.assertEqual(s["reason"], "buyr_low")
        ok, s = w2.check_wake_signal(_make_series(now_ts, cur_px=0.0103), base_meta, now_ts)
        self.assertFalse(ok); self.assertEqual(s["reason"], "no_breakout")

        # GeckoTerminal fallback sources excluded
        for bad_src in ("gecko_fallback_pumpswap", "gecko_fallback_polluted"):
            ok, s = w2.check_wake_signal(base_ser, _make_meta(now_ts, source=bad_src), now_ts)
            self.assertFalse(ok); self.assertEqual(s["reason"], "excluded_src")

    def test_jupiter_impact_cap_3pct_and_near_miss_reason(self):
        now_ts = _ts_rome(9, 0)
        sig = {"liq": 28000.0, "avg_trade": 125.0, "buy_ratio": 0.62, "age": 240.0}
        last = {"px": 0.0105, "vol5": 5000.0, "age": 240.0}
        conns = {"W1_WAKE": self.conn}
        q_rt = {"outAmount": str(int(10.0 * w2.EUR_USD * 1e6 * 0.98)), "priceImpactPct": "0.01"}

        # Impact 3.1% -> blocked + WAKE_IMP_GT_3
        q_buy_hi = {"outAmount": "1000000000", "priceImpactPct": "0.031"}
        with mock.patch.object(w2.pt, "jupiter_quote", side_effect=[q_buy_hi, q_rt]), \
             mock.patch.object(w2, "_fetch_token_decimals", return_value=6), \
             mock.patch.object(w2, "_record_near_miss") as rec_nm, \
             mock.patch.object(w2, "schedule_latency_check"), \
             mock.patch.object(w2, "_send_unified_open"):
            w2._execute_open_group([self.w_cfg], conns, self.lat_conn, "MintHiImp", "HIIMP", sig, last, now_ts, w2.HOLD_SECONDS_WAKE, 25, 10000.0)
            self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0], 0)
            rec_nm.assert_called_once()
            self.assertEqual(rec_nm.call_args[0][0], "WAKE")
            self.assertEqual(rec_nm.call_args[0][1], "WAKE_IMP_GT_3")

        # Impact 3.0% (inclusive <= 3.0%) -> accepted and opened with TIME_60M exit_due_ts
        q_buy_ok = {"outAmount": "1000000000", "priceImpactPct": "0.030"}
        with mock.patch.object(w2.pt, "jupiter_quote", side_effect=[q_buy_ok, q_rt]), \
             mock.patch.object(w2, "_fetch_token_decimals", return_value=6), \
             mock.patch.object(w2, "_record_near_miss") as rec_nm, \
             mock.patch.object(w2, "schedule_latency_check"), \
             mock.patch.object(w2, "_send_unified_open"):
            w2._execute_open_group([self.w_cfg], conns, self.lat_conn, "MintOkImp", "OKIMP", sig, last, now_ts, w2.HOLD_SECONDS_WAKE, 25, 10000.0)
            row = self.conn.execute("SELECT status, exit_due_ts - entry_ts, entry_impact_pct FROM positions WHERE token='MintOkImp'").fetchone()
            self.assertEqual(row[0], "OPEN")
            self.assertAlmostEqual(row[1], 3600.0, places=1)
            self.assertAlmostEqual(row[2], 3.0, places=2)
            rec_nm.assert_not_called()

    def test_exit_state_machine_tp3x_sl25_and_no_be50(self):
        now_ts = _ts_rome(9, 0)
        # 1) Open position at entry_px = 0.0100; push to +60% then back to +2%: MUST NOT trigger BE_50!
        pos_id = w2._open_position_atomic(
            self.conn, "MintNoBE", "NOBE", now_ts, now_ts + 3600, 10.0, 0.0100,
            1_000_000_000, 25000.0, 5000.0, 125.0, 0.62, 240.0, 1.0, 20, 10000.0, tok_dec=6,
        )
        with mock.patch.object(w2, "close_full_position") as close_mock, \
             mock.patch.object(w2, "_gated_confirm", return_value=2.0):
            w2.maybe_sl_tp_wake(self.w_cfg, self.conn, self.lat_conn, {"MintNoBE": 0.0160}, now_ts + 60)
            w2.maybe_sl_tp_wake(self.w_cfg, self.conn, self.lat_conn, {"MintNoBE": 0.0102}, now_ts + 120)
            close_mock.assert_not_called()

        # 2) Hit +210% (3.1x) -> TP_3X
        with mock.patch.object(w2, "close_full_position") as close_mock, \
             mock.patch.object(w2, "_gated_confirm", return_value=205.0):
            w2.maybe_sl_tp_wake(self.w_cfg, self.conn, self.lat_conn, {"MintNoBE": 0.0310}, now_ts + 180)
            close_mock.assert_called_once()
            self.assertEqual(close_mock.call_args[0][5], "TP_3X")

        # 3) Hit -27% -> SL_25
        with mock.patch.object(w2, "close_full_position") as close_mock, \
             mock.patch.object(w2, "_gated_confirm", return_value=-26.0):
            w2.maybe_sl_tp_wake(self.w_cfg, self.conn, self.lat_conn, {"MintNoBE": 0.0073}, now_ts + 240)
            close_mock.assert_called_once()
            self.assertEqual(close_mock.call_args[0][5], "SL_25")

    def test_ui_renders_wake_section_with_gate_30(self):
        fake_wallets = [dict(w) for w in wc.WALLETS]
        for w in fake_wallets:
            if w["key"] == "W1_WAKE":
                w["db"] = self.db_path
        with mock.patch.object(w2ui, "WALLETS", fake_wallets), \
             mock.patch.object(w2ui, "_load_wallet_data", return_value={"exists": True, "cash": 1000.0, "closed": [], "open": [], "first_ts": 0}):
            msg = w2ui.build_w2_wallet_message(show_archived=False)
            self.assertIn("WAKE-UP", msg)
            self.assertIn("W1_WAKE", msg)
            self.assertIn("0/30t", msg)

    def test_daily_recap_renders_dedicated_wake_section(self):
        now_ts = _ts_rome(10, 0)
        pid = w2._open_position_atomic(
            self.conn, "MintRecapW1", "RECAPW", now_ts - 3600, now_ts, 10.0, 0.0100,
            1_000_000_000, 25000.0, 5000.0, 125.0, 0.62, 240.0, 1.0, 20, 10000.0, tok_dec=6,
        )
        self.conn.execute(
            "UPDATE positions SET status='CLOSED', exit_ts=?, exit_px=0.031, rem_token_raw='0', "
            "realized_eur=31.0, pnl_eur=21.0, pnl_pct=210.0, exit_reason='TP_3X' WHERE id=?",
            (now_ts - 600, pid),
        )
        self.conn.commit()
        recap = w2.build_daily_recap_message({"W1_WAKE": self.conn}, "2026-12-29")
        self.assertIn("🌅 <b>Wake-Up</b>", recap)
        self.assertIn("W1_WAKE", recap)
        self.assertNotIn("🧩 <b>Altro</b>", recap)

    def test_wake_outside_seen_pruning_24h(self):
        now_ts = _ts_rome(9, 0)
        w2._WAKE_OUTSIDE_SEEN.clear()
        w2._WAKE_OUTSIDE_SEEN["OldMint"] = now_ts - (w2.WAKE_OUTSIDE_TTL_SEC + 120.0)
        w2._WAKE_OUTSIDE_SEEN["FreshMint"] = now_ts - 3600.0
        removed = w2.prune_wake_outside_seen(now_ts)
        self.assertEqual(removed, 1)
        self.assertNotIn("OldMint", w2._WAKE_OUTSIDE_SEEN)
        self.assertIn("FreshMint", w2._WAKE_OUTSIDE_SEEN)


if __name__ == "__main__":
    unittest.main()
