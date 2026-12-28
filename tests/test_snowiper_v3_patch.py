from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime, timezone
from unittest import mock

CODE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if CODE_DIR not in sys.path:
    sys.path.insert(0, CODE_DIR)

if "telethon" not in sys.modules:
    _tl = types.ModuleType("telethon")
    _tl.TelegramClient = object
    _tl.events = types.SimpleNamespace(NewMessage=object, MessageEdited=object, ChatAction=object)
    _ts = types.ModuleType("telethon.sessions")
    _ts.StringSession = object
    sys.modules["telethon"] = _tl
    sys.modules["telethon.sessions"] = _ts


class TestSnowiperChannelTitleAndObservers(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="snow_v3_lis_")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        import alpha_listener as al
        self.al = al
        al._LAST_CHANNEL_TITLE.clear()
        al._INFLIGHT.clear()
        self.db_path = os.path.join(self.tmp, "alpha_calls.db")
        p = mock.patch.object(al, "DB_PATH", self.db_path)
        p.start()
        self.addCleanup(p.stop)
        self.conn = al.init_db()
        self.addCleanup(self.conn.close)

    def tearDown(self) -> None:
        self.al._LAST_CHANNEL_TITLE.clear()
        self.al._INFLIGHT.clear()

    def test_channel_title_persisted_title_change_logged_and_none_safe(self) -> None:
        al = self.al
        chat_id = -100123456
        logs: list[str] = []

        with mock.patch.object(al, "log", side_effect=logs.append):
            # Initial title at startup
            t0 = al.record_channel_title(self.conn, chat_id, "Sn0wiper PRO S 2.0", source="startup", now_ts=1798300000.0)
            self.assertEqual(t0, "Sn0wiper PRO S 2.0")
            self.assertFalse(any("[TITLE CHANGE]" in x for x in logs))

            # None title must be handled safely without raising or wiping previous title
            self.assertIsNone(al.record_channel_title(self.conn, chat_id, None, source="new_msg"))
            self.assertEqual(al._LAST_CHANNEL_TITLE.get(chat_id), "Sn0wiper PRO S 2.0")

            # Title change -> logs [TITLE CHANGE] old -> new and inserts into channel_titles
            t1 = al.record_channel_title(self.conn, chat_id, "Sn0wiper PRO S 3.0 🤖", source="edit_title", now_ts=1798381121.0)
            self.assertEqual(t1, "Sn0wiper PRO S 3.0 🤖")
            self.assertTrue(
                any("[TITLE CHANGE] Sn0wiper PRO S 2.0 -> Sn0wiper PRO S 3.0 🤖" in x for x in logs),
                f"Expected [TITLE CHANGE] in logs: {logs}",
            )

        hist = self.conn.execute("SELECT old_title, new_title, source FROM channel_titles ORDER BY id ASC").fetchall()
        self.assertEqual(
            hist,
            [
                (None, "Sn0wiper PRO S 2.0", "startup"),
                ("Sn0wiper PRO S 2.0", "Sn0wiper PRO S 3.0 🤖", "edit_title"),
            ],
        )

        # Call ingestion saves channel_title on calls (and also succeeds cleanly with channel_title=None)
        with mock.patch.object(al, "LATENCY_DELAY_SEC", 0.0), \
             mock.patch.object(al, "jupiter_quote", return_value={"outAmount": "1000000", "priceImpactPct": "0.01"}), \
             mock.patch.object(al, "fetch_dexscreener", return_value={"symbol": "SNW", "dex": "pumpswap", "px": 0.001, "liq": 15000, "mc": 25000, "vol5": 10000}), \
             mock.patch.object(al, "fetch_rugcheck", return_value=(10.0, "")), \
             mock.patch.object(al, "log"):
            asyncio.run(al.handle_mint(
                self.conn, chat_id, 3701, chat_id, "sn0wiper", "MintTitle1", 1798381121.0,
                snow_meta={"snow_score": 80.0, "snow_call_type": "CALL", "snow_is_top": 0, "snow_is_pack": 0, "snow_is_dangerous": 0},
                raw_text="SN0WIPER RADAR", channel_title="Sn0wiper PRO S 3.0 🤖",
            ))
            asyncio.run(al.handle_mint(
                self.conn, chat_id, 3702, chat_id, "sn0wiper", "MintTitleNone", 1798381200.0,
                snow_meta={"snow_score": 75.0, "snow_call_type": "DANGEROUS", "snow_is_top": 0, "snow_is_pack": 0, "snow_is_dangerous": 1},
                raw_text="SN0WIPER RADAR", channel_title=None,
            ))

        rows = self.conn.execute("SELECT mint, channel_title FROM calls ORDER BY id ASC").fetchall()
        self.assertEqual(rows, [("MintTitle1", "Sn0wiper PRO S 3.0 🤖"), ("MintTitleNone", None)])

    def test_snow_edit_and_chat_action_are_observation_only(self) -> None:
        al = self.al
        chat_id = -100123456
        logs: list[str] = []

        class MessageActionChatEditTitle:
            def __init__(self, title: str):
                self.title = title

        with mock.patch.object(al, "log", side_effect=logs.append):
            al.record_channel_title(self.conn, chat_id, "Sn0wiper PRO S 3.0 🤖", source="startup", now_ts=1798381121.0)
            # Action event changes title during quiet pause without touching calls/call_events
            res = al.observe_snow_chat_action(
                self.conn, chat_id, MessageActionChatEditTitle("Sn0wiper PRO S 3.1 🤖"), now_ts=1798400000.0
            )
            self.assertEqual(res, "Sn0wiper PRO S 3.1 🤖")
            self.assertTrue(any("[TITLE CHANGE] Sn0wiper PRO S 3.0 🤖 -> Sn0wiper PRO S 3.1 🤖" in x for x in logs))

            # MessageEdited event on snow_chat_id logs observation only, zero rows in calls or call_events
            al.observe_snow_edit(
                self.conn, chat_id, 3705, "SN0WIPER RADAR edited text 85/100",
                chat_title="Sn0wiper PRO S 3.1 🤖", now_ts=1798400100.0,
            )
            self.assertTrue(any("[SNOW EDIT OBS]" in x and "msg=3705" in x for x in logs))

        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM call_events").fetchone()[0], 0)


class TestSnowiperV3CutoverWalletAndTelemetry(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="snow_v3_apw_")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        import alpha_paper_wallet as apw
        import sys_commands as sc
        self.apw = apw
        self.sc = sc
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
            "snow_call_type TEXT, call_type TEXT, snow_is_dangerous INTEGER, snow_note TEXT, raw_text TEXT, "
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

    def test_cutover_ts_includes_3_afternoon_27_12_and_excludes_4_morning_tokens(self) -> None:
        sc = self.sc
        self.assertEqual(sc.SNOW_CHANNEL_V3_CUTOVER_TS, 1798381121)
        self.assertEqual(sc.SNOW_CHANNEL_V3_MIN_MSG_ID, 3701)

        def _ts(h: int, m: int, s: int) -> float:
            return datetime(2026, 12, 27, h, m, s, tzinfo=timezone.utc).timestamp()

        # Controlled fixture: 4 morning 27/12 tokens (incl. EcoGPT 07:48:59Z) + 3 afternoon 27/12 tokens
        fixture = [
            # Morning (pre-cutover) -> MUST be excluded
            {"status": "CLOSED", "entry_ts": _ts(5, 10, 0),  "mint": "Mint2027", "symbol": "2027",   "pnl_eur": -5.0, "exit_reason": "SL_25"},
            {"status": "CLOSED", "entry_ts": _ts(6, 20, 0),  "mint": "Mint5CHN", "symbol": "5CHAN",  "pnl_eur": -4.0, "exit_reason": "SL_25"},
            {"status": "CLOSED", "entry_ts": _ts(7, 15, 0),  "mint": "MintALTS", "symbol": "ALTS",   "pnl_eur": -3.0, "exit_reason": "SL_25"},
            {"status": "CLOSED", "entry_ts": _ts(7, 48, 59), "mint": "MintECO",  "symbol": "EcoGPT", "pnl_eur": -7.07, "exit_reason": "SL_25"},
            # Afternoon (post-cutover >= 14:18:41Z) -> MUST be included (3 unique tokens)
            {"status": "CLOSED", "entry_ts": _ts(14, 18, 41), "mint": "B4pbkQGz", "symbol": "HOGWARTS", "pnl_eur": 8.0,  "exit_reason": "TP2_TP2_5X"},
            {"status": "CLOSED", "entry_ts": _ts(15, 10, 0),  "mint": "2bcKjAZC", "symbol": "clark",    "pnl_eur": 10.42, "exit_reason": "TP2_TP2_5X"},
            {"status": "CLOSED", "entry_ts": _ts(16, 45, 0),  "mint": "DRxutXhk", "symbol": "clark",    "pnl_eur": 6.50, "exit_reason": "TP2_TP2_5X"},
        ]

        st = sc._snow_post_cutover_stats(fixture)
        self.assertEqual(st["n"], 3)
        self.assertEqual(st["n_uniq"], 3)
        self.assertAlmostEqual(st["pnl"], 24.92, places=2)
        self.assertEqual(st["tp"], 3)
        self.assertAlmostEqual(st["ex2"], 6.50, places=2)

    def test_w_snow_s70_gh25_vl2_gating_and_no_filter_on_snow_note_or_call_type(self) -> None:
        apw = self.apw
        now_ts = time.time()

        cc = sqlite3.connect(self.calls_db)
        cases = [
            # (cid, mint, imp, sc, gh, vl, call_type, note)
            (1, "MintPass",   2.3, 72.0, 30, 1.5, "DANGEROUS", "still quiet, keeping an eye on it"),
            (2, "MintLowSC",  2.3, 69.0, 30, 1.5, "CALL",      "interesting: watching"),
            (3, "MintHighVL", 2.3, 72.0, 30, 2.0, "CALL",      "waiting for a pullback to enter"),
            (4, "MintLowGH",  2.3, 72.0, 24, 1.5, "CALL",      "still quiet"),
            (5, "MintHighImp", 2.6, 72.0, 30, 1.5, "CALL",     "still quiet"),
            (6, "MintAll3",   1.8, 75.0, 30, 1.2, "DANGEROUS", "waiting for a pullback to enter"),
        ]
        gh_by_ts = {}
        vl_by_mint = {}
        for cid, mint, imp, sc_v, gh_v, vl_v, ct_v, note_v in cases:
            cts = now_ts + cid
            gh_by_ts[cts] = gh_v
            vl_by_mint[mint] = vl_v
            cc.execute(
                "INSERT INTO calls VALUES (?, ?, 1, 'sn0wiper', 0, ?, ?, 'pumpswap', 1, 1000, ?, 0.001, "
                "12000, 20000, 10000, 10, 0, 20.0, 0.0, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, 0)",
                (cid, cts, mint, f"T{cid}", imp, sc_v, ct_v, ct_v, 1 if ct_v == "DANGEROUS" else 0, note_v, note_v),
            )
        cc.commit()
        cc.close()

        with mock.patch.object(apw, "get_grads_1h", side_effect=lambda ts: gh_by_ts[ts]), \
             mock.patch.object(apw, "fetch_live_vl", side_effect=lambda m: vl_by_mint[m]):
            apw.poll_new_calls(self.pconn)

        by_cid: dict[int, set[str]] = {}
        for cid, wk in self.pconn.execute("SELECT call_id, wallet FROM positions").fetchall():
            by_cid.setdefault(cid, set()).add(wk)

        # cid 1 (Imp=2.3, SC=72, GH=30, VL=1.5, DANGEROUS + still quiet): enters S70_25 & S70_GH25_VL2 (not T18_CONF since Imp>2.0)
        self.assertEqual(by_cid.get(1), {"W_SNOW_S70_25", "W_SNOW_S70_GH25_VL2"})
        # cid 2 (SC=69): blocked from S70_25 & S70_GH25_VL2 (also Imp=2.3>2.0 so not T18_CONF)
        self.assertEqual(by_cid.get(2, set()), set())
        # cid 3 (VL=2.0): enters S70_25 only, NOT S70_GH25_VL2
        self.assertEqual(by_cid.get(3), {"W_SNOW_S70_25"})
        # cid 4 (GH=24): enters S70_25 only, NOT S70_GH25_VL2
        self.assertEqual(by_cid.get(4), {"W_SNOW_S70_25"})
        # cid 5 (Imp=2.6): blocked everywhere
        self.assertEqual(by_cid.get(5, set()), set())
        # cid 6 (Imp=1.8, SC=75, GH=30, VL=1.2, DANGEROUS + pullback): enters all 3 active wallets, NEVER archived ones
        self.assertEqual(by_cid.get(6), {"W_SNOW_S70_25", "W_SNOW_S70_GH25_VL2", "W_SNOW_T18_CONF"})

        # Verify PRO25 exit state machine on W_SNOW_S70_GH25_VL2 (40%@1.5x + 30%@2.0x + 30%@2.5x)
        pid = self.pconn.execute(
            "SELECT id FROM positions WHERE wallet='W_SNOW_S70_GH25_VL2' AND call_id=1"
        ).fetchone()[0]
        self.pconn.execute("UPDATE positions SET last_check_ts=0 WHERE id=?", (pid,))
        self.pconn.commit()
        q_16 = {"outAmount": str(int(round(1.6 * apw.ENTRY_USDC * 1_000_000)))}
        with mock.patch.object(apw.pt, "jupiter_quote_ex", return_value=(q_16, "", "")):
            apw.check_open_positions(self.pconn)
        self.assertEqual(
            self.pconn.execute("SELECT tp1_done, realized_eur FROM positions WHERE id=?", (pid,)).fetchone(),
            (1, 2.4),
        )

    def test_snow_note_telemetry_grouping_and_alpha_snow_view(self) -> None:
        sc = self.sc
        self.assertEqual(sc.classify_snow_note("still quiet, keeping an eye on it"), "still_quiet")
        self.assertEqual(sc.classify_snow_note("interesting: watching closely"), "watching")
        self.assertEqual(sc.classify_snow_note("waiting for a pullback to enter"), "pullback")
        self.assertEqual(sc.classify_snow_note("vertical pump, not chasing it"), "other")
        self.assertEqual(sc.classify_snow_note(None), "other")

        post_ts = float(sc.SNOW_CHANNEL_V3_CUTOVER_TS + 600)
        cc = sqlite3.connect(self.calls_db)
        call_rows = [
            (11, post_ts,     "M_SQ",  "CALL",      "still quiet, keeping an eye on it"),
            (12, post_ts + 1, "M_WT",  "DANGEROUS", "interesting: watching"),
            (13, post_ts + 2, "M_PB",  "CALL",      "waiting for a pullback to enter"),
            (14, post_ts + 3, "M_OTH", "DANGEROUS", "vertical pump, not chasing"),
        ]
        for cid, cts, mint, ct, note in call_rows:
            cc.execute(
                "INSERT INTO calls VALUES (?, ?, 1, 'sn0wiper', 0, ?, 'SYM', 'pumpswap', 1, 1000, 1.5, 0.001, "
                "12000, 20000, 10000, 10, 0, 20.0, 0.0, 80.0, ?, ?, ?, ?, ?, NULL, NULL, NULL, 0)",
                (cid, cts, mint, ct, ct, 1 if ct == "DANGEROUS" else 0, note, note),
            )
        cc.commit()
        cc.close()

        pos_rows = [
            ("W_SNOW_S70_25",       11, post_ts,     "M_SQ",  "TP2_TP2_5X", 9.5),
            ("W_SNOW_S70_GH25_VL2", 11, post_ts,     "M_SQ",  "TP2_TP2_5X", 9.5),  # same mint -> deduped to 1 tok
            ("W_SNOW_S70_25",       12, post_ts + 1, "M_WT",  "SL_25",     -3.0),
            ("W_SNOW_S70_25",       13, post_ts + 2, "M_PB",  "TP2_TP2_5X", 8.0),
            ("W_SNOW_S70_25",       14, post_ts + 3, "M_OTH", "TIME_2H",    1.0),
            ("W_SNOW_S70_20",       11, post_ts,     "M_SQ",  "TP2_TP2_5X", 9.5),  # archived wallet
        ]
        for wk, cid, ets, mint, rsn, pnl in pos_rows:
            self.pconn.execute(
                "INSERT INTO positions (wallet, call_id, entry_ts, caller, mint, symbol, entry_tok_raw, size_eur, "
                "status, exit_ts, exit_mult, exit_reason, pnl_eur) "
                "VALUES (?, ?, ?, 'sn0wiper', ?, 'SYM', 1000, 10.0, 'CLOSED', ?, 1.5, ?, ?)",
                (wk, cid, ets, mint, ets + 600, rsn, pnl),
            )
        self.pconn.commit()

        with mock.patch.object(sc, "ALPHA_PAPER_DB", self.paper_db), \
             mock.patch.object(sc, "ALPHA_CALLS_DB", self.calls_db), \
             mock.patch.object(sc, "LAST_SEEN_FILE", os.path.join(self.tmp, "ls.json")):
            msg_main, mk_main = sc.build_snow_view("main")
            msg_all, _ = sc.build_snow_view("all")
            msg_notes, _ = sc.build_snow_view("notes")
            msg_arch, _ = sc.build_snow_view("arch")

        self.assertIn("S70_GH25_VL2", msg_main)
        self.assertIn("Dal 27/12 15:18 IT · msg≥3701", msg_main)
        cbs_main = [b["callback_data"] for row in mk_main["inline_keyboard"] for b in row]
        self.assertIn("snow:all", cbs_main)
        self.assertIn("snow:notes", cbs_main)
        self.assertIn("snow:arch", cbs_main)
        self.assertIn("veritas:main", cbs_main)

        self.assertIn("STORICO COMPLETO", msg_all)
        self.assertIn("still_quiet", msg_notes)
        self.assertIn("watching", msg_notes)
        self.assertIn("pullback", msg_notes)
        self.assertIn("other", msg_notes)
        # Ensure dedup: M_SQ counted as 1 tok under still_quiet, not 2
        self.assertIn("<code>still_quiet</code>: 1 tok", msg_notes)
        self.assertIn("ARCHIVIO", msg_arch)
        self.assertIn("S70_20", msg_arch)

    def test_regression_veritas_v3_and_archives_intact(self) -> None:
        apw = self.apw
        now_ts = time.time() - 120.0
        mc = sqlite3.connect(self.meme_db)
        mc.execute(
            "INSERT INTO tokens VALUES ('MintVerReg', 'pumpfun_grad', ?, 120.0)",
            (datetime.fromtimestamp(now_ts - 60.0, tz=timezone.utc).isoformat(),),
        )
        mc.commit()
        mc.close()

        cc = sqlite3.connect(self.calls_db)
        cc.execute(
            "INSERT INTO calls VALUES (90, ?, 99, 'veritas', 0, 'MintVerReg', 'VREG', 'raydium', 1, 1000, "
            "2.0, 0.001, 15000, 35000, NULL, 10, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, 15.0, 12.0, 0.0, 0)",
            (now_ts,),
        )
        cc.commit()
        cc.close()

        with mock.patch.object(apw, "fetch_live_vl", return_value=2.0):
            apw.poll_new_calls(self.pconn)

        opened_ver = {r[0] for r in self.pconn.execute("SELECT wallet FROM positions WHERE call_id=90")}
        self.assertEqual(opened_ver, {"W_VERITAS_V3"})


if __name__ == "__main__":
    unittest.main()
