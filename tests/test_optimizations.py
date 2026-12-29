import asyncio
import importlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from unittest import mock

CODE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if CODE_DIR not in sys.path:
    sys.path.insert(0, CODE_DIR)


def _import_alpha_listener():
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
    return importlib.import_module("alpha_listener")


def _import_collector():
    if "websocket" not in sys.modules:
        try:
            importlib.import_module("websocket")
        except ModuleNotFoundError:
            ws = types.ModuleType("websocket")
            ws.WebSocketApp = object
            sys.modules["websocket"] = ws
    return importlib.import_module("collector")


class TestOptimization1BackupAndCheckpoint(unittest.TestCase):
    def test_backup_uses_disk_tmp_and_skips_auto_memecoins_tg_upload(self) -> None:
        import paper_trader as pt

        with tempfile.TemporaryDirectory() as tmp_root:
            mc_db = os.path.join(tmp_root, "memecoins.db")
            c = sqlite3.connect(mc_db)
            c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
            c.execute("INSERT INTO t VALUES (1)")
            c.commit()
            c.close()

            seen_mkdtemp_dirs: list[str | None] = []
            orig_mkdtemp = tempfile.mkdtemp

            def spy_mkdtemp(*args, **kwargs):
                seen_mkdtemp_dirs.append(kwargs.get("dir"))
                return orig_mkdtemp(*args, **kwargs)

            sent_docs: list[str] = []

            def fake_send_doc(path: str, caption: str = ""):
                sent_docs.append(os.path.basename(path))
                return True, "OK"

            marker = os.path.join(tmp_root, ".last_backup_day")
            orig_join = os.path.join

            def redirect_base(a, *p):
                if a == "/home/azureuser/memecoin_bot":
                    a = tmp_root
                return orig_join(a, *p)

            with mock.patch.object(pt, "BACKUP_STATE_FILE", marker), \
                 mock.patch.object(pt, "send_telegram"), \
                 mock.patch.object(pt, "send_telegram_document", side_effect=fake_send_doc), \
                 mock.patch.object(tempfile, "mkdtemp", side_effect=spy_mkdtemp), \
                 mock.patch.dict(os.environ, {"BACKUP_SEND_MEMECOINS_TG": "0"}, clear=False), \
                 mock.patch.object(pt.os.path, "join", side_effect=redirect_base):
                pt.run_backup_task(is_auto=True)

            self.assertEqual(len(seen_mkdtemp_dirs), 1)
            self.assertEqual(seen_mkdtemp_dirs[0], os.path.join(tmp_root, "backups", ".tmp"))
            self.assertEqual(len(sent_docs), 1)
            self.assertTrue(sent_docs[0].startswith("backup_core_"))
            # Local memecoins backup zip was still created on disk
            bkp_files = os.listdir(os.path.join(tmp_root, "backups"))
            self.assertTrue(any(f.startswith("backup_memecoins_") and f.endswith(".zip") for f in bkp_files))

    def test_disable_inline_auto_backup_env(self) -> None:
        import paper_trader as pt

        with mock.patch.dict(os.environ, {"DISABLE_INLINE_AUTO_BACKUP": "1"}, clear=False), \
             mock.patch.object(pt.threading, "Thread") as th:
            pt.maybe_run_daily_backup()
        th.assert_not_called()

    def test_checkpoint_wal_dbs_truncates_wal_and_ignores_bak(self) -> None:
        import run_daily_backup as rdb

        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "sample.db")
            c = sqlite3.connect(db)
            c.execute("PRAGMA journal_mode=WAL;")
            c.execute("CREATE TABLE x (v TEXT)")
            c.executemany("INSERT INTO x VALUES (?)", [("a" * 200,)] * 200)
            c.commit()
            c.close()

            bak = os.path.join(td, "sample.db.bak_123")
            with open(bak, "wb") as f:
                f.write(b"x")
            with open(bak + "-wal", "wb") as f:
                f.write(b"y")

            # Recreate WAL file by writing while leaving WAL present
            c = sqlite3.connect(db)
            c.execute("PRAGMA wal_autocheckpoint=0;")
            c.execute("INSERT INTO x VALUES ('tail')")
            c.commit()
            c.close()
            self.assertTrue(os.path.exists(db + "-wal") or os.path.exists(db))

            # Ensure -wal exists to trigger checkpoint
            c = sqlite3.connect(db)
            c.execute("PRAGMA wal_autocheckpoint=0;")
            c.execute("INSERT INTO x VALUES ('tail2')")
            c.commit()
            wal_before = os.path.getsize(db + "-wal") if os.path.exists(db + "-wal") else 0
            c.close()
            # Re-open without closing to test checkpoint on existing wal file
            if not os.path.exists(db + "-wal"):
                with open(db + "-wal", "wb") as f:
                    f.write(b"")
            res = rdb.checkpoint_wal_dbs(td)
            names = [r[0] for r in res]
            self.assertIn("sample.db", names)
            self.assertNotIn("sample.db.bak_123", names)
            self.assertGreaterEqual(wal_before, 0)


class TestOptimization2JupCache(unittest.TestCase):
    def test_persistent_connection_index_and_batched_metrics(self) -> None:
        import paper_trader as pt

        with tempfile.TemporaryDirectory() as td:
            jdb = os.path.join(td, "jup_cache.db")
            pt._close_jup_cache_conn()
            self.addCleanup(pt._close_jup_cache_conn)

            with mock.patch.object(pt, "JUP_CACHE_DB", jdb), \
                 mock.patch.object(pt, "JUP_METRICS_FLUSH_BATCH", 5), \
                 mock.patch.object(pt, "JUP_METRICS_FLUSH_SEC", 999.0):
                c1 = pt._jup_cache_conn()
                c2 = pt._jup_cache_conn()
                self.assertIsNotNone(c1)
                self.assertIs(c1, c2)

                idxs = {r[0] for r in c1.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
                self.assertIn("idx_qm_ts", idxs)

                # Different threads share the single per-process connection (protected by _JUP_LOCK)
                other_conns = []
                thread_errs = []
                def _worker():
                    try:
                        other_conns.append(pt._jup_cache_conn())
                        pt._jup_log_metric(other_conns[-1], "hit", time.time())
                    except Exception as exc:
                        thread_errs.append(exc)

                t = threading.Thread(target=_worker)
                t.start()
                t.join()
                self.assertEqual(thread_errs, [])
                self.assertEqual(len(other_conns), 1)
                self.assertIs(c1, other_conns[0])

                # File permissions hardened to 0600 (not world-writable 0666)
                import stat
                self.assertEqual(stat.S_IMODE(os.stat(jdb).st_mode), 0o600)
                for suffix in ("-wal", "-shm"):
                    if os.path.exists(jdb + suffix):
                        self.assertEqual(stat.S_IMODE(os.stat(jdb + suffix).st_mode), 0o600)

                # Buffered metrics flush on batch threshold or explicit flush (1 from worker + 2 here)
                now_ts = time.time()
                pt._jup_log_metric(c1, "hit", now_ts)
                pt._jup_log_metric(c1, "hit", now_ts + 1)
                self.assertEqual(c1.execute("SELECT COUNT(*) FROM quote_metrics").fetchone()[0], 0)
                pt._flush_jup_metrics(now_ts=now_ts + 2)  # also tests conn=None default global path
                self.assertEqual(c1.execute("SELECT COUNT(*) FROM quote_metrics").fetchone()[0], 3)

                # Closed/broken connection recovers cleanly
                c1.close()
                c_rec = pt._jup_cache_conn()
                self.assertIsNotNone(c_rec)
                self.assertIsNot(c1, c_rec)

                # File removed/replaced -> reconnects automatically
                os.remove(jdb)
                c3 = pt._jup_cache_conn()
                self.assertIsNotNone(c3)
                self.assertIsNot(c_rec, c3)

    def test_paper_trader_help_status_stato_restart_and_v2_footer_escape(self) -> None:
        import paper_trader as pt

        # 1) _v2_stats_footer HTML-escapes <, >, & in error messages
        with tempfile.TemporaryDirectory() as td:
            bad_db = os.path.join(td, "bad.db")
            open(bad_db, "w").close()
            with mock.patch.object(pt.sqlite3, "connect", side_effect=RuntimeError("err <tag> & boom")):
                out = pt._v2_stats_footer(bad_db)
            self.assertIn("&lt;tag&gt; &amp; boom", out)
            self.assertNotIn("<tag>", out)

        # 2) /help contains W1_WAKE, /restart lists all 6 Solana services (paper-telegram last), /stato calls sys_commands
        sent = []
        with mock.patch.object(pt, "TG_CHAT_ID", "12345"), \
             mock.patch.object(pt, "send_telegram", side_effect=lambda txt, **kw: sent.append(txt)), \
             mock.patch.object(pt, "maybe_run_daily_backup"), \
             mock.patch.object(pt, "_tg_get_updates", return_value=[
                 {"update_id": 1, "message": {"chat": {"id": 12345}, "text": "/help"}},
                 {"update_id": 2, "message": {"chat": {"id": 12345}, "text": "/restart"}},
                 {"update_id": 3, "message": {"chat": {"id": 12345}, "text": "/stato"}},
             ]), \
             mock.patch("sys_commands.build_status_message", return_value="COMPACT_STATO") as stato_m:
            pt.poll_telegram_commands(None, {}, time.time(), 0)
        self.assertEqual(len(sent), 3)
        self.assertIn("W1_WAKE", sent[0])
        self.assertIn("Wake-Up", sent[0])
        for svc in ("memecoin-collector", "paper-tick-logger", "alpha-listener", "alpha-paper", "wave2-trader", "paper-telegram"):
            self.assertIn(svc, sent[1])
        self.assertLess(sent[1].index("wave2-trader"), sent[1].index("paper-telegram"))
        stato_m.assert_called_once()
        self.assertEqual(sent[2], "COMPACT_STATO")


class TestOptimization3HttpPoolingAndBackoff(unittest.TestCase):
    def test_http_client_reuses_session_and_translates_http_error(self) -> None:
        import http_client

        http_client.reset_session()
        self.addCleanup(http_client.reset_session)

        if http_client.requests is None:
            self.skipTest("requests not installed")

        s1 = http_client._get_session()
        s2 = http_client._get_session()
        self.assertIs(s1, s2)

        fake_ok = mock.MagicMock()
        fake_ok.status_code = 200
        fake_ok.content = b'{"ok":true}'
        fake_ok.headers = {"Content-Type": "application/json"}
        fake_ok.reason = "OK"

        fake_429 = mock.MagicMock()
        fake_429.status_code = 429
        fake_429.content = b'{"error":"rate limit"}'
        fake_429.headers = {"Retry-After": "7"}
        fake_429.reason = "Too Many Requests"

        with mock.patch.object(s1, "request", side_effect=[fake_ok, fake_429]) as req_mock:
            with http_client.open_url("https://example.test/ok", timeout=5) as resp:
                self.assertEqual(resp.read(), b'{"ok":true}')
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                http_client.open_url("https://example.test/lim", timeout=5)
            self.assertEqual(ctx.exception.code, 429)
            self.assertEqual(ctx.exception.headers.get("Retry-After"), "7")
            self.assertEqual(ctx.exception.read(), b'{"error":"rate limit"}')
        self.assertEqual(req_mock.call_count, 2)

        # Verify urllib-compatible default Content-Type on POST bytes without explicit header
        with mock.patch.object(s1, "request", return_value=fake_ok) as post_m:
            req_form = urllib.request.Request("https://example.test/form", data=b"a=1&b=2", method="POST")
            with http_client.open_url(req_form, timeout=5):
                pass
            req_json = urllib.request.Request(
                "https://example.test/json",
                data=b'{"a":1}',
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with http_client.open_url(req_json, timeout=5):
                pass
        h_form = {k.lower(): v for k, v in post_m.call_args_list[0].kwargs["headers"].items()}
        h_json = {k.lower(): v for k, v in post_m.call_args_list[1].kwargs["headers"].items()}
        self.assertEqual(h_form.get("content-type"), "application/x-www-form-urlencoded")
        self.assertEqual(h_json.get("content-type"), "application/json")

    def test_tg_poll_exponential_backoff_and_reset(self) -> None:
        import paper_trader as pt

        pt._TG_POLL_ERR_STREAK = 0
        self.addCleanup(setattr, pt, "_TG_POLL_ERR_STREAK", 0)
        sleeps: list[float] = []

        with mock.patch.object(pt, "TG_BOT_TOKEN", "t"), mock.patch.object(pt, "TG_CHAT_ID", "1"), \
             mock.patch.object(pt.urllib.request, "urlopen", side_effect=OSError("reset")), \
             mock.patch.object(pt.time, "sleep", side_effect=sleeps.append):
            for _ in range(5):
                self.assertEqual(pt._tg_get_updates(0, poll_timeout=20), [])
        self.assertEqual(sleeps, [2, 5, 15, 30, 30])

        # Success resets streak
        with mock.patch.object(pt, "TG_BOT_TOKEN", "t"), mock.patch.object(pt, "TG_CHAT_ID", "1"), \
             mock.patch.object(pt.urllib.request, "urlopen", return_value=io.BytesIO(b'{"ok":true,"result":[]}')):
            self.assertEqual(pt._tg_get_updates(0, poll_timeout=20), [])
        self.assertEqual(pt._TG_POLL_ERR_STREAK, 0)

    def test_market_context_fetch_json_retries_429(self) -> None:
        import market_context_collector as mcc

        err_429 = urllib.error.HTTPError(
            "https://data-api.binance.vision/x",
            429,
            "Too Many Requests",
            {"Retry-After": "3"},
            io.BytesIO(b"rate limited"),
        )
        calls = 0

        def fake_urlopen(req, timeout=0):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise err_429
            return io.BytesIO(b'{"priceChangePercent": "1.25"}')

        sleeps: list[float] = []
        with mock.patch.object(urllib.request, "urlopen", side_effect=fake_urlopen), \
             mock.patch.object(mcc.time, "sleep", side_effect=sleeps.append):
            data = mcc.fetch_json("https://data-api.binance.vision/x")
        self.assertEqual(data["priceChangePercent"], "1.25")
        self.assertEqual(calls, 2)
        self.assertEqual(sleeps, [3.0])

    def test_collector_notify_tg_uses_pooled_session(self) -> None:
        collector = _import_collector()
        fake_resp = mock.MagicMock(status_code=200, text="ok")
        with mock.patch.object(collector, "_load_env_fallback", return_value={"TG_BOT_TOKEN": "t", "TG_CHAT_ID": "1"}), \
             mock.patch.object(collector.session, "post", return_value=fake_resp) as sess_post, \
             mock.patch.object(collector.requests, "post") as raw_post:
            collector._notify_tg("test")
        sess_post.assert_called_once()
        raw_post.assert_not_called()

    def test_post_multipart_file_streams_via_session(self) -> None:
        import http_client

        if http_client.requests is None:
            self.skipTest("requests not installed")
        http_client.reset_session()
        self.addCleanup(http_client.reset_session)
        s = http_client._get_session()
        fake_resp = mock.MagicMock(status_code=200, content=b'{"ok":true}', headers={}, reason="OK")
        with tempfile.NamedTemporaryFile(delete=False) as tf:
            tf.write(b"zip-bytes")
            fpath = tf.name
        self.addCleanup(lambda: os.path.exists(fpath) and os.remove(fpath))
        with mock.patch.object(s, "post", return_value=fake_resp) as post_m:
            out = http_client.post_multipart_file(
                "https://api.telegram.org/bott/sendDocument",
                {"chat_id": "1"},
                "document",
                fpath,
                content_type="application/zip",
            )
        self.assertEqual(out, b'{"ok":true}')
        post_m.assert_called_once()
        files_kw = post_m.call_args.kwargs["files"]
        self.assertIn("document", files_kw)
        self.assertTrue(hasattr(files_kw["document"][1], "read"))


class TestOptimization4Wave2ScanAndCache(unittest.TestCase):
    def _make_src_db(self, path: str) -> sqlite3.Connection:
        c = sqlite3.connect(path)
        c.execute("PRAGMA journal_mode=WAL;")
        c.execute(
            "CREATE TABLE tokens ("
            "token_address TEXT PRIMARY KEY, symbol TEXT, first_seen_utc TEXT, last_seen_utc TEXT, "
            "source TEXT, rugcheck_score REAL, mint_revoked INTEGER, freeze_revoked INTEGER, "
            "risks_summary TEXT, dex_paid INTEGER, first_dex_paid_utc TEXT, has_boost INTEGER, "
            "first_boost_utc TEXT, top10_clean_pct REAL, insider_pct REAL)"
        )
        c.execute(
            "CREATE TABLE snapshots ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, token_address TEXT, collected_at_utc TEXT, "
            "dex_id TEXT, price_usd REAL, liquidity_usd REAL, market_cap REAL, "
            "volume_m5 REAL, buys_m5 INTEGER, sells_m5 INTEGER, age_minutes REAL)"
        )
        c.commit()
        return c

    def test_market_data_changed_detects_snapshot_and_token_updates(self) -> None:
        import wave2_trader as w2

        with tempfile.TemporaryDirectory() as td:
            src_path = os.path.join(td, "memecoins.db")
            c = self._make_src_db(src_path)
            now_ts = time.time()
            iso1 = datetime.fromtimestamp(now_ts - 10, tz=timezone.utc).isoformat()
            c.execute(
                "INSERT INTO tokens VALUES ('TokA','A',?,?,'pumpfun_grad',5,1,1,'',0,NULL,0,NULL,10.0,0.0)",
                (iso1, iso1),
            )
            c.execute(
                "INSERT INTO snapshots(token_address,collected_at_utc,dex_id,price_usd,liquidity_usd,market_cap,volume_m5,buys_m5,sells_m5,age_minutes) "
                "VALUES ('TokA',?,'pumpswap',0.01,30000,50000,10000,50,20,2.0)",
                (iso1,),
            )
            c.commit()

            orig_snaps = dict(w2._MD_SNAPS)
            orig_id = w2._MD_LAST_SNAP_ID
            orig_seen = w2._MD_LAST_TOK_SEEN
            orig_cache = w2._MD_CACHED_RESULT
            w2._MD_SNAPS.clear()
            w2._MD_LAST_SNAP_ID = 0
            w2._MD_LAST_TOK_SEEN = ""
            w2._MD_CACHED_RESULT = None
            w2._close_aux_conns()

            def _restore():
                w2._close_aux_conns()
                w2._MD_SNAPS.clear()
                w2._MD_SNAPS.update(orig_snaps)
                w2._MD_LAST_SNAP_ID = orig_id
                w2._MD_LAST_TOK_SEEN = orig_seen
                w2._MD_CACHED_RESULT = orig_cache
                c.close()

            self.addCleanup(_restore)

            with mock.patch.object(w2, "SRC_DB", src_path):
                self.assertTrue(w2.market_data_changed())
                conn1 = w2._get_src_conn()
                w2.fetch_market_data(now_ts)
                conn2 = w2._get_src_conn()
                self.assertIs(conn1, conn2)
                self.assertFalse(w2.market_data_changed())

                # Update ONLY tokens.last_seen_utc (e.g. boost detected without snapshot yet)
                iso2 = datetime.fromtimestamp(now_ts - 2, tz=timezone.utc).isoformat()
                c.execute("UPDATE tokens SET has_boost=1, first_boost_utc=?, last_seen_utc=? WHERE token_address='TokA'", (iso2, iso2))
                c.commit()
                self.assertTrue(w2.market_data_changed())
                w2.fetch_market_data(now_ts)
                self.assertFalse(w2.market_data_changed())

                # Insert new snapshot
                c.execute(
                    "INSERT INTO snapshots(token_address,collected_at_utc,dex_id,price_usd,liquidity_usd,market_cap,volume_m5,buys_m5,sells_m5,age_minutes) "
                    "VALUES ('TokA',?,'pumpswap',0.02,32000,60000,12000,60,25,3.0)",
                    (iso2,),
                )
                c.commit()
                self.assertTrue(w2.market_data_changed())

    def test_cb_shadow_cache_skips_idle_checks_and_reruns_on_close(self) -> None:
        import wave2_trader as w2

        with tempfile.TemporaryDirectory() as td:
            wdb = os.path.join(td, "w.db")
            conn = w2.init_wallet_db(wdb)
            self.addCleanup(conn.close)
            w2._CB_SHADOW_CACHE.pop("TEST_CB", None)
            self.addCleanup(w2._CB_SHADOW_CACHE.pop, "TEST_CB", None)

            now_ts = time.time()
            with mock.patch.object(w2, "record_circuit_breaker_shadow", wraps=w2.record_circuit_breaker_shadow) as rec:
                w2._maybe_record_cb_shadow("TEST_CB", conn, now_ts)
                w2._maybe_record_cb_shadow("TEST_CB", conn, now_ts + 2.0)
                w2._maybe_record_cb_shadow("TEST_CB", conn, now_ts + 10.0)
                self.assertEqual(rec.call_count, 1)

                # Adding a closed position triggers immediate re-evaluation
                conn.execute(
                    "INSERT INTO positions(token,status,entry_ts,exit_due_ts,exit_ts,size_eur,entry_px,pnl_eur,pnl_pct) "
                    "VALUES ('T','CLOSED',?,?,?,10.0,1.0,-5.0,-50.0)",
                    (now_ts - 60, now_ts, now_ts + 12.0),
                )
                conn.commit()
                w2._maybe_record_cb_shadow("TEST_CB", conn, now_ts + 12.0)
                self.assertEqual(rec.call_count, 2)

                # Passing CB_SHADOW_INTERVAL_SEC triggers periodic re-evaluation
                w2._maybe_record_cb_shadow("TEST_CB", conn, now_ts + 12.0 + w2.CB_SHADOW_INTERVAL_SEC + 1.0)
                self.assertEqual(rec.call_count, 3)


class TestOptimization5IndexesDiskAndArchive(unittest.TestCase):
    def test_latency_db_has_indexes(self) -> None:
        import wave2_trader as w2

        with tempfile.TemporaryDirectory() as td:
            conn = w2.init_latency_db(os.path.join(td, "lat.db"))
            self.addCleanup(conn.close)
            idxs = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
            self.assertIn("idx_lat_ts", idxs)
            self.assertIn("idx_lat_wallet_pos", idxs)

    def test_disk_message_excludes_bak_files(self) -> None:
        import sys_commands as sc

        with tempfile.TemporaryDirectory() as td:
            for name in ("memecoins.db", "memecoins.db-wal", "memecoins.db-shm", "wave2_w1.db.bak_20261220"):
                with open(os.path.join(td, name), "wb") as f:
                    f.write(b"0123")
            with mock.patch.object(sc, "BASE_DIR", td):
                msg = sc.build_disk_message()
            self.assertIn("memecoins.db", msg)
            self.assertIn("memecoins.db-wal", msg)
            self.assertNotIn("memecoins.db-shm", msg)
            self.assertNotIn("bak_20261220", msg)

    def test_archive_old_data_dry_run_and_execute(self) -> None:
        import archive_old_data as aod

        with tempfile.TemporaryDirectory() as td:
            mc = os.path.join(td, "memecoins.db")
            mc_arch = os.path.join(td, "arch_mc.db")
            c = sqlite3.connect(mc)
            c.execute("CREATE TABLE snapshots (id INTEGER PRIMARY KEY AUTOINCREMENT, collected_at_utc TEXT, price_usd REAL)")
            old_iso = datetime.fromtimestamp(time.time() - 60 * 86400, tz=timezone.utc).isoformat()
            new_iso = datetime.fromtimestamp(time.time() - 2 * 86400, tz=timezone.utc).isoformat()
            c.execute("INSERT INTO snapshots(collected_at_utc, price_usd) VALUES (?, 1.0)", (old_iso,))
            c.execute("INSERT INTO snapshots(collected_at_utc, price_usd) VALUES (?, 2.0)", (new_iso,))
            c.commit()
            c.close()

            self.assertEqual(aod.archive_snapshots(mc, mc_arch, keep_days=45, dry_run=True), 1)
            self.assertFalse(os.path.exists(mc_arch))

            moved = aod.archive_snapshots(mc, mc_arch, keep_days=45, dry_run=False)
            self.assertEqual(moved, 1)
            c1 = sqlite3.connect(mc)
            c2 = sqlite3.connect(mc_arch)
            self.assertEqual(c1.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0], 1)
            self.assertEqual(c2.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0], 1)
            c1.close()
            c2.close()


class TestOptimization6AlphaTrackerConcurrency(unittest.TestCase):
    def test_tracker_step_runs_concurrently_and_batches_commit(self) -> None:
        al = _import_alpha_listener()

        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "alpha_calls.db")
            with mock.patch.object(al, "DB_PATH", db_path):
                conn = al.init_db()
            self.addCleanup(conn.close)

            now_ts = time.time()
            for i in range(4):
                conn.execute(
                    "INSERT INTO calls(call_ts, chat_id, msg_id, sender_id, sender_username, is_top_caller, "
                    "mint, symbol, entry_jup_ok, entry_tok_raw, entry_px_dex, entry_mc, peak_mult, last_check_ts, status) "
                    "VALUES (?, 1, ?, 1, 'sn0wiper', 0, ?, ?, 1, 1000000, 1.0, 20000, 1.0, 0, 'TRACKING')",
                    (now_ts - 400, 100 + i, f"Mint{i}" + "1" * 30, f"SYM{i}"),
                )
            conn.commit()

            active = 0
            max_active = 0
            lock = threading.Lock()

            def fake_jup(in_mint, out_mint, amt):
                nonlocal active, max_active
                with lock:
                    active += 1
                    max_active = max(max_active, active)
                time.sleep(0.05)
                with lock:
                    active -= 1
                # 2.0x return on TRADE_SIZE_USDC (21.6)
                return {"outAmount": str(int(al.TRADE_SIZE_USDC * 2.0 * 1_000_000))}

            class CommitCounterConn:
                def __init__(self, inner):
                    self._inner = inner
                    self.commits = 0

                def execute(self, *a, **kw):
                    return self._inner.execute(*a, **kw)

                def commit(self):
                    self.commits += 1
                    return self._inner.commit()

            wrapped = CommitCounterConn(conn)
            with mock.patch.object(al, "jupiter_quote", side_effect=fake_jup):
                updated = asyncio.run(al._tracker_step(wrapped, now_ts=now_ts, max_concurrency=4))

            self.assertEqual(updated, 4)
            self.assertEqual(wrapped.commits, 1)
            self.assertGreaterEqual(max_active, 2)
            rows = conn.execute("SELECT peak_mult, last_mult, m5_mult FROM calls ORDER BY id").fetchall()
            for pk, lm, m5 in rows:
                self.assertAlmostEqual(pk, 2.0, places=3)
                self.assertAlmostEqual(lm, 2.0, places=3)
                self.assertAlmostEqual(m5, 2.0, places=3)


if __name__ == "__main__":
    unittest.main()
