import hashlib
import json
import os
import stat
import subprocess
import tempfile
import unittest
import zipfile

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UPLOAD_SCRIPT = os.path.join(REPO_DIR, "upload_backups_tg.sh")


MOCK_CURL_PY = """#!/usr/bin/env python3
import hashlib
import json
import os
import sys
import urllib.parse

stdin_data = sys.stdin.read()
args = sys.argv[1:]

out_file = None
fields = {}
doc_meta = None

i = 0
while i < len(args):
    a = args[i]
    if a == "-o" and i + 1 < len(args):
        out_file = args[i + 1]
        i += 2
    elif a in ("--config", "--connect-timeout", "--max-time", "--limit-rate", "-w") and i + 1 < len(args):
        i += 2
    elif a in ("--form-string", "-F") and i + 1 < len(args):
        val = args[i + 1]
        k, v = val.split("=", 1)
        if k == "document" and v.startswith("@"):
            fpath = v[1:]
            with open(fpath, "rb") as df:
                raw = df.read()
            doc_meta = {
                "basename": os.path.basename(fpath),
                "size": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
                "bytes_hex_head": raw[:16].hex(),
                "raw_b64": raw.hex(),
            }
        else:
            fields[k] = v
        i += 2
    elif a == "--data-urlencode" and i + 1 < len(args):
        val = args[i + 1]
        k, v = val.split("=", 1)
        fields[k] = v
        i += 2
    else:
        i += 1

method = "unknown"
for line in stdin_data.splitlines():
    if "api.telegram.org/bot" in line:
        method = line.strip().rstrip('"').rsplit("/", 1)[-1]

if out_file:
    with open(out_file, "w", encoding="utf-8") as f:
        json.dump({"ok": True, "result": {"message_id": 1}}, f)

log_path = os.environ["MOCK_CURL_LOG"]
with open(log_path, "a", encoding="utf-8") as f:
    f.write(json.dumps({
        "method": method,
        "cli_args": args,
        "fields": fields,
        "doc": doc_meta,
    }) + "\\n")

sys.stdout.write("200")
"""


def _make_zip(path: str, files: dict[str, bytes]) -> str:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    with open(path, "rb") as rf:
        return hashlib.sha256(rf.read()).hexdigest()


class TestUploadBackupsTg(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.bot_dir = os.path.join(self.root, "bot")
        self.backup_dir = os.path.join(self.bot_dir, "backups")
        self.bin_dir = os.path.join(self.root, "bin")
        os.makedirs(self.backup_dir)
        os.makedirs(self.bin_dir)

        self.paper_env = os.path.join(self.bot_dir, "paper.env")
        with open(self.paper_env, "w", encoding="utf-8") as f:
            f.write('TG_BOT_TOKEN="123456:TEST_SECRET_TOKEN_XYZ"\n')

        self.tg_backup_env = os.path.join(self.root, "tg_backup.env")
        with open(self.tg_backup_env, "w", encoding="utf-8") as f:
            f.write("TG_BACKUP_CHAT_ID=-100999888777\n")

        self.curl_path = os.path.join(self.bin_dir, "curl")
        with open(self.curl_path, "w", encoding="utf-8") as f:
            f.write(MOCK_CURL_PY)
        os.chmod(self.curl_path, os.stat(self.curl_path).st_mode | stat.S_IXUSR)
        self.curl_log = os.path.join(self.root, "curl_calls.jsonl")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_script(self, *args: str, dow: str = "2", dom: str = "30", split_threshold: int = 47185920) -> tuple[subprocess.CompletedProcess[str], list[dict]]:
        if os.path.exists(self.curl_log):
            os.remove(self.curl_log)
        env = os.environ.copy()
        env.update({
            "PATH": f"{self.bin_dir}:{env.get('PATH', '')}",
            "BOT_DIR": self.bot_dir,
            "BACKUP_DIR": self.backup_dir,
            "LOG_FILE": os.path.join(self.bot_dir, "tg_backup.log"),
            "PAPER_ENV": self.paper_env,
            "TG_BACKUP_ENV": self.tg_backup_env,
            "STATE_CORE": os.path.join(self.backup_dir, ".last_tg_core_sent"),
            "STATE_MEME": os.path.join(self.backup_dir, ".last_tg_memecoins_sent"),
            "SPLIT_THRESHOLD": str(split_threshold),
            "SPLIT_CHUNK_ARG": str(split_threshold),
            "INTER_PART_SLEEP": "0",
            "ROME_DOW": dow,
            "ROME_DOM": dom,
            "MOCK_CURL_LOG": self.curl_log,
        })
        proc = subprocess.run(
            ["bash", UPLOAD_SCRIPT, *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        calls = []
        if os.path.exists(self.curl_log):
            with open(self.curl_log, "r", encoding="utf-8") as f:
                calls = [json.loads(line) for line in f if line.strip()]
        return proc, calls

    def test_bash_syntax_valid(self) -> None:
        proc = subprocess.run(["bash", "-n", UPLOAD_SCRIPT], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

    def test_core_only_single_part_captions_and_closing_summary(self) -> None:
        core_path = os.path.join(self.backup_dir, "backup_core_20261230_0005.zip")
        core_sha = _make_zip(core_path, {"code/wave2_trader.py": b"print('ok')\n"})
        _make_zip(os.path.join(self.backup_dir, "backup_memecoins_20261230_0005.zip"), {"db/memecoins.db": b"abc"})

        proc, calls = self._run_script(dow="2", dom="30")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual([c["method"] for c in calls], ["sendDocument", "sendMessage"])

        doc_call, msg_call = calls
        cap = doc_call["fields"]["caption"]
        self.assertEqual(doc_call["fields"].get("parse_mode"), "HTML")
        self.assertEqual(doc_call["doc"]["basename"], "backup_core_20261230_0005.zip")
        self.assertIn("<b>🌊 SOLANA · MEMECOINS [CORE DB + CODICE]</b>", cap)
        self.assertIn("📦 Snapshot completo bot (wallet Wave2/Alpha + ticks + script)", cap)
        self.assertIn("IT · ", cap)
        self.assertTrue(cap.endswith("#SOLANA #SOL_CORE"))
        self.assertNotIn("#MONTHLY", cap)
        self.assertNotIn("PARTE", cap)

        msg = msg_call["fields"]["text"]
        self.assertEqual(msg_call["fields"].get("parse_mode"), "HTML")
        self.assertIn("🌊📦 <b>BACKUP SOLANA · MEMECOINS COMPLETATO</b>", msg)
        self.assertIn("IT (", msg)
        self.assertIn("UTC)", msg)
        self.assertIn("• <b>Core (codice + wallet DB):</b> <code>backup_core_20261230_0005.zip</code>", msg)
        self.assertIn(", 1 parte)", msg)
        self.assertIn(f"SHA256: <code>{core_sha}</code>", msg)
        self.assertNotIn("Ricostruzione part", msg)
        self.assertTrue(msg.endswith("#SOLANA #SOL_CORE"))

        # Token must never leak to CLI args or log file
        for c in calls:
            self.assertNotIn("TEST_SECRET_TOKEN_XYZ", " ".join(c["cli_args"]))
        with open(os.path.join(self.bot_dir, "tg_backup.log"), encoding="utf-8") as lf:
            log_txt = lf.read()
        self.assertNotIn("TEST_SECRET_TOKEN_XYZ", log_txt)
        self.assertNotIn("-100999888777", log_txt)

    def test_memecoins_single_part_caption_and_core_multipart(self) -> None:
        core_path = os.path.join(self.backup_dir, "backup_core_20261230_0005.zip")
        core_payload = hashlib.sha256(b"core").digest() * 45
        _make_zip(core_path, {"code/a.py": core_payload})

        meme_path = os.path.join(self.backup_dir, "backup_memecoins_20261230_0005.zip")
        _make_zip(meme_path, {"db/memecoins.db": b"small"})
        core_size = os.path.getsize(core_path)
        meme_size = os.path.getsize(meme_path)
        threshold = meme_size + 50
        self.assertGreater(core_size, threshold)

        proc, calls = self._run_script(dow="7", dom="30", split_threshold=threshold)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        core_docs = calls[:-2]
        meme_doc, msg_call = calls[-2], calls[-1]
        self.assertGreaterEqual(len(core_docs), 2)
        self.assertIn(f"<b>🌊 SOLANA · MEMECOINS [CORE DB + CODICE] · PARTE 1/{len(core_docs)}</b>", core_docs[0]["fields"]["caption"])
        self.assertIn("<b>🌊 SOLANA · MEMECOINS [DATASET COLLECTOR]</b>", meme_doc["fields"]["caption"])
        self.assertTrue(meme_doc["fields"]["caption"].endswith("#SOLANA #SOL_MEMECOINS"))
        self.assertIn("1 parte)", msg_call["fields"]["text"])
        self.assertTrue(msg_call["fields"]["text"].endswith("#SOLANA #SOL_CORE #SOL_MEMECOINS"))

    def test_memecoins_multipart_and_monthly_hashtag(self) -> None:
        core_path = os.path.join(self.backup_dir, "backup_core_20261230_0005.zip")
        _make_zip(core_path, {"code/a.py": b"x" * 20})

        meme_path = os.path.join(self.backup_dir, "backup_memecoins_20261230_0005.zip")
        # Create > 2KB incompressible payload so 900B split yields 3 parts
        payload = hashlib.sha256(b"seed").digest() * 70
        meme_sha = _make_zip(meme_path, {"db/memecoins.db": payload})
        meme_size = os.path.getsize(meme_path)
        self.assertGreater(meme_size, 1800)

        proc, calls = self._run_script(dow="3", dom="01", split_threshold=900)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

        methods = [c["method"] for c in calls]
        self.assertEqual(methods[0], "sendDocument")
        self.assertEqual(methods[-1], "sendMessage")
        meme_docs = calls[1:-1]
        self.assertGreaterEqual(len(meme_docs), 3)

        reassembled = bytearray()
        for idx, dc in enumerate(meme_docs, 1):
            cap = dc["fields"]["caption"]
            self.assertEqual(dc["fields"].get("parse_mode"), "HTML")
            self.assertIn(f"<b>🌊 SOLANA · MEMECOINS [DATASET] · PARTE {idx}/{len(meme_docs)}</b>", cap)
            self.assertIn("🗄️ Storico token &amp; snapshot (memecoins.db: PumpPortal + Helius)", cap)
            self.assertIn("/ tot ", cap)
            self.assertTrue(cap.endswith("#SOLANA #SOL_MEMECOINS #MONTHLY"))
            reassembled.extend(bytes.fromhex(dc["doc"]["raw_b64"]))

        self.assertEqual(hashlib.sha256(bytes(reassembled)).hexdigest(), meme_sha)

        msg = calls[-1]["fields"]["text"]
        self.assertIn("• <b>Dataset Collector (memecoins.db):</b> <code>backup_memecoins_20261230_0005.zip</code>", msg)
        self.assertIn(f", {len(meme_docs)} parti)", msg)
        self.assertIn("🔧 <b>Ricostruzione part:</b>", msg)
        self.assertIn(f"cat backup_memecoins_20261230_0005.zip.part* &gt; backup_memecoins_20261230_0005.zip", msg)
        self.assertIn(meme_sha, msg)
        self.assertTrue(msg.endswith("#SOLANA #SOL_CORE #SOL_MEMECOINS #MONTHLY"))

    def test_dedup_and_security_block(self) -> None:
        core_path = os.path.join(self.backup_dir, "backup_core_20261230_0005.zip")
        _make_zip(core_path, {"code/paper_trader.py": b"pass\n"})
        proc1, calls1 = self._run_script(dow="2", dom="30")
        self.assertEqual(proc1.returncode, 0)
        self.assertEqual(len(calls1), 2)

        # Same day/file -> skipped by deduplication
        proc2, calls2 = self._run_script(dow="2", dom="30")
        self.assertEqual(proc2.returncode, 0)
        self.assertEqual(len(calls2), 0)

        # Newer core zip containing .env -> blocked by check_core_security
        bad_core = os.path.join(self.backup_dir, "backup_core_20261230_0105.zip")
        _make_zip(bad_core, {"code/paper.env": b"SECRET=1\n"})
        proc3, calls3 = self._run_script(dow="2", dom="30")
        self.assertEqual(proc3.returncode, 1)
        self.assertEqual(len(calls3), 0)


if __name__ == "__main__":
    unittest.main()
