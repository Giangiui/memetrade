import html
import os
import shutil
import time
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
    "alpha-paper.service",
]
MEMECOINS_DB = "/home/azureuser/memecoin_bot/memecoins.db"
# market-context is a one-shot timer: alert when its latest row is older than this (2-3x the timer interval)
MARKET_CONTEXT_MAX_AGE_SEC = float(os.environ.get("MARKET_CONTEXT_MAX_AGE_SEC", str(3 * 3600)))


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
        c = sqlite3.connect(f"file:{MEMECOINS_DB}?mode=ro", uri=True, timeout=5)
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


def check_market_context() -> None:
    try:
        c = sqlite3.connect(f"file:{MEMECOINS_DB}?mode=ro", uri=True, timeout=5)
        try:
            last_ts = c.execute("SELECT MAX(ts_sec) FROM market_context").fetchone()[0]
        finally:
            c.close()
    except Exception as e:
        send_alert("market_ctx_err", f"🚨 <b>MARKET CONTEXT</b>\nImpossibile leggere <code>market_context</code>: <code>{html.escape(str(e))}</code>", cooldown_sec=3600)
        return
    age_sec = time.time() - float(last_ts) if last_ts else None
    if age_sec is None or age_sec > MARKET_CONTEXT_MAX_AGE_SEC:
        age_s = f"{int(age_sec // 60)}m fa" if age_sec is not None else "mai"
        send_alert("market_ctx_stale", f"⚠️ <b>MARKET CONTEXT FERMO</b>\nUltimo dato <code>market_context</code>: <b>{age_s}</b> (timer <code>market-context</code>).", cooldown_sec=3600)
    else:
        clear_alert("market_ctx_stale", "🟢 <b>MARKET CONTEXT RIPRISTINATO</b>\nNuovi dati in <code>market_context</code>.")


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
    check_market_context()
    check_disk()


if __name__ == "__main__":
    main()
