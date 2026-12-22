import contextlib
import fcntl
import html
import json
import os
import re
import subprocess
import time

import requests

BASE_DIR = "/home/azureuser/memecoin_bot"
# Persistent and shared by every service that alerts (each uses its own keys): a file in /tmp
# would be reset by systemd PrivateTmp and service restarts, losing cooldowns and pending recoveries.
STATE_FILE = os.environ.get("BOT_ALERT_STATE_FILE", os.path.join(BASE_DIR, "bot_alert_state.json"))
_TAG_RE = re.compile(r"<[^>]+>")

def _load_tg_creds() -> tuple[str, str]:
    env_map: dict[str, str] = {}
    for fn in ("paper.env", ".env", "config.env", "bot.env"):
        p = os.path.join(BASE_DIR, fn)
        if os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    for line in f:
                        s = line.strip()
                        if not s or s.startswith("#") or "=" not in s:
                            continue
                        k, v = s.split("=", 1)
                        env_map[k.strip()] = v.strip().strip('"').strip("'")
            except Exception:
                pass
    if "TG_BOT_TOKEN" not in env_map or "TG_CHAT_ID" not in env_map:
        try:
            out = subprocess.check_output(
                ["systemctl", "show", "wave2-trader.service", "-p", "Environment", "--value"],
                text=True,
                timeout=5,
            )
            for part in out.split():
                if "=" in part:
                    k, v = part.split("=", 1)
                    env_map.setdefault(k.strip(), v.strip())
        except Exception:
            pass
    token = (os.environ.get("TG_BOT_TOKEN") or env_map.get("TG_BOT_TOKEN") or "").strip()
    chat_id = (os.environ.get("TG_CHAT_ID") or env_map.get("TG_CHAT_ID") or "").strip()
    return token, chat_id

@contextlib.contextmanager
def _state_lock():
    """Serialise read-modify-write of STATE_FILE across processes (best effort)."""
    fd = None
    try:
        fd = os.open(STATE_FILE + ".lock", os.O_RDONLY | os.O_CREAT, 0o644)
        fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError:
        pass
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)


def _load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
        return st if isinstance(st, dict) else {}
    except Exception:
        return {}


def _save_state(st: dict) -> None:
    tmp = f"{STATE_FILE}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f)
        os.replace(tmp, STATE_FILE)
    except Exception:
        with contextlib.suppress(OSError):
            os.remove(tmp)


def _update_state(key: str, value: dict) -> None:
    with _state_lock():
        st = _load_state()
        st[key] = value
        _save_state(st)


def _post(token: str, chat_id: str, msg: str) -> bool:
    payload = {"chat_id": chat_id, "text": msg, "parse_mode": "HTML", "disable_web_page_preview": True}
    for attempt in range(1, 4):
        try:
            r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json=payload, timeout=10)
            if r.ok:
                return True
            if r.status_code == 400:
                if "can't parse entities" in (r.text or "").lower() and "parse_mode" in payload:
                    # Unescaped < or & in the alert: send it as plain text rather than lose it
                    payload = {k: v for k, v in payload.items() if k != "parse_mode"}
                    payload["text"] = html.unescape(_TAG_RE.sub("", msg))
                    continue
                return False
        except Exception:
            pass
        time.sleep(2 * attempt)
    return False

def send_alert(key: str, msg: str, cooldown_sec: int = 900, force: bool = False) -> bool:
    now = time.time()
    with _state_lock():
        last = float((_load_state().get(key) or {}).get("ts") or 0.0)
    if not force and (now - last) < cooldown_sec:
        return False
    token, chat_id = _load_tg_creds()
    if not token or not chat_id:
        return False
    if not _post(token, chat_id, msg):
        return False
    _update_state(key, {"ts": now, "active": True})
    return True


def clear_alert(key: str, recovery_msg: str | None = None) -> None:
    with _state_lock():
        st = _load_state()
        was_active = bool((st.get(key) or {}).get("active"))
        if was_active:
            st[key] = {"ts": 0.0, "active": False}
            _save_state(st)
    if was_active and recovery_msg:
        send_alert(f"{key}_ok", recovery_msg, cooldown_sec=0, force=True)
