#!/usr/bin/env python3
import datetime
import json
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request

import http_client

DB_PATH = "/home/azureuser/memecoin_bot/memecoins.db"
TIMEOUT = 10


def fetch_json(url: str, attempts: int = 3):
    req = urllib.request.Request(url, headers={"User-Agent": "memecoin-bot/1.0"})
    for attempt in range(attempts):
        try:
            with http_client.open_url(req, timeout=TIMEOUT) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < attempts:
                delay = 2.0 * (2 ** attempt)
                if exc.code == 429 and exc.headers:
                    try:
                        ra = float(exc.headers.get("Retry-After") or 0)
                        if ra > 0:
                            delay = min(30.0, max(1.0, ra))
                    except (TypeError, ValueError):
                        pass
                time.sleep(delay)
                continue
            raise
        except Exception:
            if attempt + 1 < attempts:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise


def get_symbol_metrics(symbol: str):
    # 13 candele da 5m: [-1] attuale, [-4] 15m fa, [0] 60m fa
    klines = fetch_json(
        f"https://data-api.binance.vision/api/v3/klines?symbol={symbol}&interval=5m&limit=13"
    )
    price = float(klines[-1][4])
    p_15m = float(klines[-4][4]) if len(klines) >= 4 else price
    p_1h = float(klines[0][4]) if len(klines) >= 13 else price

    chg_15m = ((price / p_15m) - 1.0) * 100.0 if p_15m > 0 else 0.0
    chg_1h = ((price / p_1h) - 1.0) * 100.0 if p_1h > 0 else 0.0

    t24 = fetch_json(
        f"https://data-api.binance.vision/api/v3/ticker/24hr?symbol={symbol}"
    )
    chg_24h = float(t24.get("priceChangePercent", 0.0))
    return price, round(chg_15m, 3), round(chg_1h, 3), round(chg_24h, 3)


def get_fng():
    try:
        data = fetch_json("https://api.alternative.me/fng/?limit=1")
        item = data["data"][0]
        return int(item["value"]), str(item["value_classification"])
    except Exception:
        return None, None


def main():
    btc_px, btc_15m, btc_1h, btc_24h = get_symbol_metrics("BTCUSDT")
    sol_px, sol_15m, sol_1h, sol_24h = get_symbol_metrics("SOLUSDT")
    fng_val, fng_cls = get_fng()

    now_sec = time.time()
    now_utc = datetime.datetime.now(datetime.timezone.utc).isoformat()

    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.execute("PRAGMA busy_timeout = 15000;")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS market_context (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts_sec REAL NOT NULL,
            ts_utc TEXT NOT NULL,
            btc_usd REAL,
            btc_chg_15m REAL,
            btc_chg_1h REAL,
            btc_chg_24h REAL,
            sol_usd REAL,
            sol_chg_15m REAL,
            sol_chg_1h REAL,
            sol_chg_24h REAL,
            fng_value INTEGER,
            fng_class TEXT
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_market_context_ts ON market_context(ts_sec)"
    )
    conn.execute(
        """
        INSERT INTO market_context (
            ts_sec, ts_utc,
            btc_usd, btc_chg_15m, btc_chg_1h, btc_chg_24h,
            sol_usd, sol_chg_15m, sol_chg_1h, sol_chg_24h,
            fng_value, fng_class
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            now_sec, now_utc,
            btc_px, btc_15m, btc_1h, btc_24h,
            sol_px, sol_15m, sol_1h, sol_24h,
            fng_val, fng_cls,
        ),
    )
    conn.commit()
    conn.close()
    print(
        f"OK {now_utc[:19]}Z | BTC: ${btc_px:.2f} (15m {btc_15m:+.2f}%, 1h {btc_1h:+.2f}%, 24h {btc_24h:+.2f}%) | "
        f"SOL: ${sol_px:.2f} (15m {sol_15m:+.2f}%, 1h {sol_1h:+.2f}%, 24h {sol_24h:+.2f}%) | "
        f"F&G: {fng_val} ({fng_cls})"
    )


if __name__ == "__main__":
    main()
