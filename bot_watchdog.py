import html
import shutil
import sqlite3
import subprocess
from datetime import datetime, timezone

from tg_alerts import clear_alert, send_alert

SERVICES = [
    "memecoin-collector.service",
    "wave2-trader.service",
    "paper-telegram.service",
    "paper-tick-logger.service",
    "alpha-listener.service",
]


def check_services() -> None:
    for svc in SERVICES:
        res = subprocess.run(["systemctl", "is-active", svc], capture_output=True, text=True)
        status = res.stdout.strip()
        key = f"svc_{svc}"
        if status != "active":
            send_alert(key, f"🚨 <b>SERVIZIO DOWN</b>\n<code>{svc}</code> è in stato <b>{html.escape(status or 'unknown')}</b>.", cooldown_sec=900)
        else:
            clear_alert(key, f"🟢 <b>SERVIZIO RIPRISTINATO</b>\n<code>{svc}</code> è tornato <b>active</b>.")


def check_snapshots() -> None:
    try:
        c = sqlite3.connect("file:/home/azureuser/memecoin_bot/memecoins.db?mode=ro", uri=True, timeout=5)
        last_utc = c.execute("SELECT MAX(collected_at_utc) FROM snapshots").fetchone()[0]
        c.close()
        if last_utc:
            dt = datetime.fromisoformat(last_utc.replace("Z", "+00:00"))
            age_sec = (datetime.now(timezone.utc) - dt).total_seconds()
            if age_sec > 300:
                send_alert("db_stale", f"🚨 <b>COLLECTOR FERMO</b>\nUltimo snapshot in <code>memecoins.db</code> risale a <b>{int(age_sec//60)}m fa</b>.", cooldown_sec=900)
            else:
                clear_alert("db_stale", "🟢 <b>COLLECTOR RIPRISTINATO</b>\nNuovi snapshot regolari in <code>memecoins.db</code>.")
    except Exception as e:
        send_alert("db_err", f"🚨 <b>ERRORE DB</b>\nImpossibile leggere <code>memecoins.db</code>: <code>{html.escape(str(e))}</code>", cooldown_sec=900)


def check_disk() -> None:
    du = shutil.disk_usage("/")
    used_pct = du.used / du.total * 100.0
    if used_pct >= 85.0:
        send_alert("disk_high", f"⚠️ <b>SPAZIO DISCO ALTO</b>\nDisco VM al <b>{used_pct:.1f}%</b>.", cooldown_sec=3600)
    else:
        clear_alert("disk_high")


def main() -> None:
    check_services()
    check_snapshots()
    check_disk()


if __name__ == "__main__":
    main()
