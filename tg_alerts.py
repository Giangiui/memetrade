import json, os, subprocess, time, requests

STATE_FILE = "/tmp/bot_alert_state.json"
BASE_DIR = "/home/azureuser/memecoin_bot"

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

def _load_state() -> dict:
    try:
        return json.load(open(STATE_FILE, encoding="utf-8"))
    except Exception:
        return {}

def _save_state(st: dict) -> None:
    try:
        json.dump(st, open(STATE_FILE, "w", encoding="utf-8"))
    except Exception:
        pass

def send_alert(key: str, msg: str, cooldown_sec: int = 900, force: bool = False) -> bool:
    st = _load_state()
    now = time.time()
    last = float((st.get(key) or {}).get("ts") or 0.0)
    if not force and (now - last) < cooldown_sec:
        return False
    token, chat_id = _load_tg_creds()
    if not token or not chat_id:
        return False
    for attempt in range(1, 4):
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML", "disable_web_page_preview": True},
                timeout=10,
            )
            if r.ok:
                st[key] = {"ts": now, "active": True}
                _save_state(st)
                return True
        except Exception:
            pass
        time.sleep(2 * attempt)
    return False

def clear_alert(key: str, recovery_msg: str | None = None) -> None:
    st = _load_state()
    if (st.get(key) or {}).get("active"):
        st[key] = {"ts": 0.0, "active": False}
        _save_state(st)
        if recovery_msg:
            send_alert(f"{key}_ok", recovery_msg, cooldown_sec=0, force=True)
