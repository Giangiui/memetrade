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

import paper_trader as pt
import sys_commands as sc
import wallets_config as wc
import wave2_trader as w2
import wave2_ui as ui
from tests.test_target_v4 import assert_valid_tg_html


class TestUiCommandsCleanup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_stats_places_w1_wake_under_wakeup_not_altro(self):
        now_ts = time.time()
        wake_data = {
            "exists": True, "cash": 1021.0, "first_ts": now_ts - 3600, "open": [],
            "closed": [{"id": 1, "token": "TokW", "pnl_eur": 21.0, "pnl_pct": 210.0, "exit_ts": now_ts - 600, "t1_done": 0}],
        }
        empty_data = {"exists": True, "cash": 1000.0, "first_ts": 0, "open": [], "closed": []}
        wake_db = next(w["db"] for w in wc.WALLETS if w["key"] == "W1_WAKE")

        with mock.patch.object(ui, "_load_wallet_data", side_effect=lambda db: wake_data if db == wake_db else empty_data):
            msg, _ = ui.build_w2_stats_message()
        assert_valid_tg_html(self, msg)
        self.assertIn("🌅 <b>Wake-Up</b>", msg)
        self.assertIn("<b>W1_WAKE</b>", msg)
        self.assertNotIn("🧩 <b>Altro</b>", msg)

    def test_storico_keyboard_active_only_and_archived_text_lookup_works(self):
        empty_data = {"exists": True, "cash": 1000.0, "first_ts": 0, "open": [], "closed": []}
        with mock.patch.object(ui, "_load_wallet_data", return_value=empty_data):
            msg_b1, mk = ui.build_w2_history_page("B1", 0)
            msg_arch, _ = ui.build_w2_history_page("B3", 0)

        assert_valid_tg_html(self, msg_b1)
        assert_valid_tg_html(self, msg_arch)
        self.assertIn("B3 [Breakout BE35 · Arch]", msg_arch)

        active_keys = [w["key"] for w in wc.WALLETS if w.get("active", True)]
        archived_keys = {w["key"] for w in wc.WALLETS if not w.get("active", True)}
        wallet_cbs = [
            btn["callback_data"]
            for row in mk["inline_keyboard"]
            for btn in row
            if btn["callback_data"].startswith("w2_hist:") and btn["callback_data"].endswith(":0")
            and "Aggiorna" not in btn["text"] and "Prec" not in btn["text"] and "Succ" not in btn["text"]
        ]
        btn_keys = [cb.split(":")[1] for cb in wallet_cbs]
        self.assertEqual(len(btn_keys), len(active_keys))
        self.assertEqual(set(btn_keys), set(active_keys))
        self.assertTrue(set(btn_keys).isdisjoint(archived_keys))

    def test_status_wave2_dbs_info_lists_only_12_active_plus_archived_count(self):
        fake_wallets = []
        for w in wc.WALLETS:
            dbp = os.path.join(self.tmp.name, os.path.basename(w["db"]))
            c = w2.init_wallet_db(dbp)
            c.close()
            fake_wallets.append(dict(w, db=dbp))

        with mock.patch.object(pt, "WALLETS", fake_wallets):
            out = pt._wave2_dbs_info()
        assert_valid_tg_html(self, out)
        for w in fake_wallets:
            if w.get("active", True):
                self.assertIn(f"<b>{w['key']}</b>", out)
            else:
                self.assertNotIn(f"<b>{w['key']}</b>", out)
        self.assertIn("Archiviati: 8 DB", out)

    def test_coin_does_not_duplicate_b1_as_v1(self):
        w1_db = os.path.join(self.tmp.name, "wave2_w1.db")
        src_db = os.path.join(self.tmp.name, "memecoins.db")
        now_ts = time.time() - 300.0
        now_iso = datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat()
        tok = "MintNoDup1111111111111111111111111111111111"

        wc_conn = w2.init_wallet_db(w1_db)
        pid = w2._open_position_atomic(
            wc_conn, tok, "NODUP", now_ts, now_ts + 1800, 10.0, 0.01,
            1_000_000_000, 30000.0, 15000.0, 120.0, 0.65, 3.0, 1.0, 25, 10000.0, tok_dec=6,
        )
        wc_conn.execute(
            "UPDATE positions SET status='CLOSED', exit_ts=?, exit_px=0.012, pnl_eur=2.0, pnl_pct=20.0, exit_reason='TIME_30M' WHERE id=?",
            (now_ts + 1800, pid),
        )
        wc_conn.commit()

        sc_conn = sqlite3.connect(src_db)
        sc_conn.execute(
            "CREATE TABLE tokens (token_address TEXT PRIMARY KEY, symbol TEXT, name TEXT, source TEXT, "
            "rugcheck_score REAL, mint_revoked INTEGER, freeze_revoked INTEGER, top10_holders_pct REAL, "
            "lp_locked_pct REAL, risks_summary TEXT, has_boost INTEGER, boost_total_amount REAL, "
            "latest_holder_count INTEGER, dex_paid INTEGER)"
        )
        sc_conn.execute(
            "CREATE TABLE snapshots (id INTEGER PRIMARY KEY, token_address TEXT, collected_at_utc TEXT, "
            "price_usd REAL, liquidity_usd REAL, market_cap REAL, volume_m5 REAL, buys_m5 INTEGER, "
            "sells_m5 INTEGER, age_minutes REAL, dex_id TEXT)"
        )
        sc_conn.execute(
            "INSERT INTO tokens VALUES (?, 'NODUP', 'NoDup', 'pumpfun_grad', 10.0, 1, 1, 15.0, 100.0, '', 0, 0.0, 120, 0)",
            (tok,),
        )
        sc_conn.execute(
            "INSERT INTO snapshots VALUES (1, ?, ?, 0.01, 30000, 60000, 15000, 40, 20, 3.0, 'pumpswap')",
            (tok, now_iso),
        )
        sc_conn.commit()
        sc_conn.close()

        fake_wallets = [dict(next(w for w in wc.WALLETS if w["key"] == "B1"), db=w1_db)]
        try:
            with mock.patch.object(pt, "SOURCE_DB", src_db), \
                 mock.patch.object(pt, "WALLETS", fake_wallets), \
                 mock.patch.object(pt, "ALPHA_PAPER_DB", os.path.join(self.tmp.name, "missing_ap.db")):
                msg = pt.build_coin_track_message(wc_conn, tok)
        finally:
            wc_conn.close()

        assert_valid_tg_html(self, msg)
        self.assertIn("💎 <b>B1 #1</b>", msg)
        self.assertNotIn("🤖 <b>V1 #1</b>", msg)

    def test_compare_f2_no_34_and_wake_tag_with_gate_15t(self):
        empty_data = {"exists": True, "cash": 1000.0, "first_ts": 0, "open": [], "closed": []}
        with mock.patch.object(ui, "_load_wallet_data", return_value=empty_data):
            msg, _ = ui.build_w2_compare_message()
        assert_valid_tg_html(self, msg)
        self.assertNotIn("3.4 NoAge", msg)
        self.assertIn("<b>F2</b> NoAge", msg)
        self.assertIn("<b>W1_WAKE</b> 06-12 CET", msg)
        self.assertIn("Gate 0/15t", msg)
        f2_cfg = next(w for w in wc.WALLETS if w["key"] == "F2")
        self.assertNotIn("3.4", f2_cfg["label"])

    def test_stato_disk_and_market_html_escape_ampersand(self):
        with mock.patch.object(sc, "BASE_DIR", self.tmp.name):
            disk_msg = sc.build_disk_message()
        assert_valid_tg_html(self, disk_msg)
        self.assertIn("DISCO &amp; DATABASE", disk_msg)

        with mock.patch.object(sc.subprocess, "run", return_value=mock.Mock(stdout="active\n", stderr="")):
            stato_msg = sc.build_status_message()
        assert_valid_tg_html(self, stato_msg)
        self.assertIn("SERVIZI &amp; VM", stato_msg)

        mdb = os.path.join(self.tmp.name, "memecoins.db")
        con = sqlite3.connect(mdb)
        con.execute(
            "CREATE TABLE market_context (ts_sec REAL, ts_utc TEXT, btc_usd REAL, sol_usd REAL, "
            "btc_chg_15m REAL, btc_chg_1h REAL, btc_chg_24h REAL, "
            "sol_chg_15m REAL, sol_chg_1h REAL, sol_chg_24h REAL, "
            "fng_value INTEGER, fng_class TEXT)"
        )
        con.execute("CREATE TABLE tokens (token_address TEXT PRIMARY KEY, source TEXT, first_seen_utc TEXT)")
        ts_now = time.time() - 60
        con.execute(
            "INSERT INTO market_context VALUES (?, ?, 95000.0, 210.0, 0.2, 0.5, 1.5, 0.4, 1.0, 3.0, 62, 'Greed')",
            (ts_now, datetime.fromtimestamp(ts_now, tz=timezone.utc).isoformat()),
        )
        con.commit()
        con.close()
        with mock.patch.object(pt, "SOURCE_DB", mdb):
            mkt_msg = pt.build_market_context_message()
        assert_valid_tg_html(self, mkt_msg)
        self.assertIn("Fear &amp; Greed:", mkt_msg)

    def _make_alpha_paper_fixture(self) -> str:
        apdb = os.path.join(self.tmp.name, "alpha_paper.db")
        now_ts = time.time()
        con = sqlite3.connect(apdb)
        con.execute(
            "CREATE TABLE positions (id INTEGER PRIMARY KEY, wallet TEXT, call_id INTEGER, "
            "entry_ts REAL, mint TEXT, symbol TEXT, size_eur REAL, status TEXT, exit_ts REAL, "
            "exit_mult REAL, exit_reason TEXT, pnl_eur REAL, last_mult REAL, peak_mult REAL, "
            "trough_mult REAL, tp1_done INTEGER, tp2_done INTEGER, realized_eur REAL)"
        )
        rows = [
            # 4 active wallets (closed + 1 open on W_VERITAS_V3)
            (1, "W_VERITAS_V3", 101, now_ts - 900, "MintV1", "VERV3", 10.0, "CLOSED", now_ts - 300, 2.2, "TP1_HM_TIME_6H", 8.5, 2.2, 2.5, 0.9, 1, 0, 5.5),
            (2, "W_VERITAS_V3", 102, now_ts - 120, "MintV2", "VEROP", 10.0, "OPEN", None, None, None, None, 1.4, 1.6, 0.95, 0, 0, 0.0),
            (3, "W_SNOW_S70_25", 103, now_ts - 1200, "MintS1", "SN25", 10.0, "CLOSED", now_ts - 600, 2.5, "TP2_TP2_5X", 10.2, 2.5, 2.6, 0.9, 1, 1, 6.0),
            (4, "W_SNOW_S70_GH25_VL2", 104, now_ts - 1100, "MintS2", "SGH2", 10.0, "CLOSED", now_ts - 700, 0.75, "SL_25", -3.1, 0.75, 1.05, 0.75, 0, 0, 0.0),
            (5, "W_SNOW_T18_CONF", 105, now_ts - 1000, "MintS3", "TCNF", 10.0, "CLOSED", now_ts - 500, 0.75, "SL_25", -3.0, 0.75, 1.0, 0.75, 0, 0, 0.0),
            # Archived wallets (must NEVER appear in default /alpha)
            (6, "W_ALPHA", 106, now_ts - 9000, "MintA1", "ALOLD", 10.0, "CLOSED", now_ts - 8000, 0.0, "SL", -9.5, 0.0, 1.1, 0.0, 0, 0, 0.0),
            (7, "W_ALPHA_BE", 107, now_ts - 9000, "MintA2", "BEOLD", 10.0, "CLOSED", now_ts - 8000, 0.0, "SL", -9.0, 0.0, 1.2, 0.0, 0, 0, 0.0),
            (8, "W_SNOW_S70_20", 108, now_ts - 8000, "MintSA", "S20ARCH", 10.0, "CLOSED", now_ts - 7000, 0.75, "SL_25", -3.0, 0.75, 1.0, 0.75, 0, 0, 0.0),
            (9, "W_VERITAS_CLEAN", 109, now_ts - 8000, "MintVA", "VCARCH", 10.0, "CLOSED", now_ts - 7000, 0.75, "SL_25", -3.0, 0.75, 1.0, 0.75, 0, 0, 0.0),
        ]
        con.executemany(
            "INSERT INTO positions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        con.commit()
        con.close()
        return apdb

    def _make_alpha_calls_fixture(self) -> str:
        acdb = os.path.join(self.tmp.name, "alpha_calls.db")
        now_ts = time.time()
        con = sqlite3.connect(acdb)
        con.execute(
            "CREATE TABLE calls (id INTEGER PRIMARY KEY, call_ts REAL, sender_username TEXT, "
            "is_top_caller INTEGER, mint TEXT, symbol TEXT, dex TEXT, entry_jup_ok INTEGER, "
            "entry_liq REAL, m30_mult REAL, h2_mult REAL, peak_mult REAL, last_mult REAL, status TEXT)"
        )
        con.executemany(
            "INSERT INTO calls VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (1, now_ts - 300, "alice", 1, "MintRoom1111", "ALICE", "pumpswap", 1, 25000.0, 1.4, 2.0, 2.5, 1.2, "TRACKING"),
                (2, now_ts - 200, "sn0wiper", 0, "MintSnow9999", "SNWX", "pumpswap", 1, 30000.0, 3.0, 4.0, 5.0, 4.0, "TRACKING"),
                (3, now_ts - 100, "Veritas", 0, "MintVer9999", "VERX", "raydium", 1, 30000.0, 3.0, 4.0, 6.0, 5.0, "TRACKING"),
            ],
        )
        con.commit()
        con.close()
        return acdb

    def test_alpha_default_shows_only_4_active_and_arch_shows_archived_with_valid_html(self):
        apdb = self._make_alpha_paper_fixture()
        acdb = self._make_alpha_calls_fixture()
        with mock.patch.object(sc, "ALPHA_PAPER_DB", apdb), \
             mock.patch.object(sc, "ALPHA_CALLS_DB", acdb):
            txt_main, mk_main = sc.build_alpha_view()
            txt_arch, mk_arch = sc.build_alpha_view("arch")
            txt_trades, _ = sc.build_alpha_view("trades")
            txt_room, _ = sc.build_alpha_view("room")
            txt_top, _ = sc.build_alpha_view("top")

        for msg in (txt_main, txt_arch, txt_trades, txt_room, txt_top):
            assert_valid_tg_html(self, msg)
            self.assertLess(len(msg), 4096)

        # Default /alpha strictly shows ONLY the 4 active wallets + ROI/PnL + open/closed + /snow & /veritas links
        for wk in ("W_VERITAS_V3", "W_SNOW_S70_25", "W_SNOW_S70_GH25_VL2", "W_SNOW_T18_CONF"):
            self.assertIn(wk, txt_main)
        self.assertIn("ROI", txt_main)
        self.assertIn("/snow", txt_main)
        self.assertIn("/veritas", txt_main)
        self.assertIn("VEROP", txt_main)
        for arch_wk in ("W_ALPHA", "W_ALPHA_BE", "W_SNOW_S70_20", "W_VERITAS_CLEAN", "ALOLD", "S20ARCH", "VCARCH"):
            self.assertNotIn(arch_wk, txt_main)
        cbs_main = {b["callback_data"] for row in mk_main["inline_keyboard"] for b in row}
        self.assertIn("snow:main", cbs_main)
        self.assertIn("veritas:main", cbs_main)
        self.assertIn("alpha:arch:", cbs_main)

        # /alpha arch clearly displays W_ALPHA, W_ALPHA_BE and other archived wallets labeled [Arch]
        self.assertIn("W_ALPHA [Puro · Arch]", txt_arch)
        self.assertIn("W_ALPHA_BE [BE 2x→+5% · Arch]", txt_arch)
        self.assertIn("W_SNOW_S70_20 [Arch]", txt_arch)
        self.assertIn("W_VERITAS_CLEAN [Arch]", txt_arch)
        for wk in ("W_VERITAS_V3", "W_SNOW_S70_25", "W_SNOW_S70_GH25_VL2", "W_SNOW_T18_CONF"):
            self.assertNotIn(wk, txt_arch)
        cbs_arch = {b["callback_data"] for row in mk_arch["inline_keyboard"] for b in row}
        self.assertIn("alpha:main:", cbs_arch)

        # /alpha trades labeled archived
        self.assertIn("STORICO ARCHIVIATO", txt_trades)
        self.assertIn("W_ALPHA [Arch", txt_trades)

        # Passive Alpha Room excludes sn0wiper/veritas and has no obsolete pause notes
        self.assertIn("FEED PASSIVO", txt_room)
        self.assertIn("ALICE", txt_room)
        self.assertNotIn("SNWX", txt_room)
        self.assertNotIn("VERX", txt_room)
        self.assertNotIn("in pausa", txt_top)
        self.assertNotIn("W_ALPHA", txt_top)
        self.assertNotIn("sn0wiper", txt_top.lower())
        self.assertNotIn("veritas", txt_top.lower())

    def test_alpha_command_routing_and_help_line(self):
        apdb = self._make_alpha_paper_fixture()
        acdb = self._make_alpha_calls_fixture()
        sent = []
        with mock.patch.object(sc, "ALPHA_PAPER_DB", apdb), \
             mock.patch.object(sc, "ALPHA_CALLS_DB", acdb), \
             mock.patch.object(pt, "TG_CHAT_ID", "12345"), \
             mock.patch.object(pt, "send_telegram", side_effect=lambda txt, **kw: sent.append(txt)), \
             mock.patch.object(pt, "maybe_run_daily_backup"), \
             mock.patch.object(pt, "_tg_get_updates", return_value=[
                 {"update_id": 1, "message": {"chat": {"id": 12345}, "text": "/alpha"}},
                 {"update_id": 2, "message": {"chat": {"id": 12345}, "text": "/alpha arch"}},
                 {"update_id": 3, "message": {"chat": {"id": 12345}, "text": "/alpha room"}},
                 {"update_id": 4, "message": {"chat": {"id": 12345}, "text": "/alpha top"}},
                 {"update_id": 5, "message": {"chat": {"id": 12345}, "text": "/help"}},
             ]):
            pt.poll_telegram_commands(None, {}, time.time(), 0)

        self.assertEqual(len(sent), 5)
        for msg in sent:
            assert_valid_tg_html(self, msg)
        self.assertIn("ALPHA · WALLET ATTIVI (4)", sent[0])
        self.assertIn("ALPHA · ARCHIVIO WALLET", sent[1])
        self.assertIn("FEED PASSIVO", sent[2])
        self.assertIn("CLASSIFICA CALLER", sent[3])
        self.assertIn("/alpha", sent[4])


if __name__ == "__main__":
    unittest.main()
