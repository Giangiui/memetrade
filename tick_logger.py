from __future__ import annotations
import json
import os
import sqlite3
import time
import urllib.request
from datetime import datetime, timezone

from wallets_config import PAPER_DBS
TICKS_DB = "/home/azureuser/memecoin_bot/wave2_ticks.db"
INTERVAL_SEC = 30.0
POST_EXIT_SEC = 900.0


def init_ticks_db() -> sqlite3.Connection:
    conn = sqlite3.connect(TICKS_DB, timeout=10.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ticks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pos_id INTEGER NOT NULL,
            token TEXT NOT NULL,
            ts_sec REAL NOT NULL,
            ts_utc TEXT NOT NULL,
            entry_px REAL,
            price_usd REAL,
            liq_usd REAL,
            vol5_usd REAL,
            buys5 INTEGER,
            sells5 INTEGER,
            mc_usd REAL,
            pair_addr TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ticks_pos_ts ON ticks(pos_id, ts_sec);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ticks_tok_ts ON ticks(token, ts_sec);")
    conn.commit()
    return conn


def get_open_positions() -> list[tuple[int, str, float]]:
    seen_tokens: set[str] = set()
    out: list[tuple[int, str, float]] = []
    for offset, db_path in PAPER_DBS:
        if not os.path.exists(db_path):
            continue
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(positions)").fetchall()}
            cutoff = time.time() - POST_EXIT_SEC
            if "status" in cols and "exit_ts" in cols:
                where = f"(UPPER(status) = 'OPEN' OR (exit_ts IS NOT NULL AND exit_ts >= {cutoff}))"
            elif "status" in cols:
                where = "UPPER(status) = 'OPEN'"
            elif "exit_ts" in cols:
                where = f"(exit_ts IS NULL OR exit_ts >= {cutoff})"
            elif "closed_at_utc" in cols:
                where = "closed_at_utc IS NULL"
            elif "closed_at" in cols:
                where = "closed_at IS NULL"
            else:
                where = "pnl_eur IS NULL"

            rows = conn.execute(
                f"SELECT id, token, entry_px FROM positions WHERE {where}"
            ).fetchall()
            for r in rows:
                tok = str(r[1])
                if tok in seen_tokens:
                    continue
                seen_tokens.add(tok)
                out.append((offset + int(r[0]), tok, float(r[2] or 0.0)))
        finally:
            conn.close()
    return out


def fetch_dexscreener(tokens: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    unique = list(dict.fromkeys(tokens))
    for idx in range(0, len(unique), 25):
        chunk = unique[idx : idx + 25]
        url = f"https://api.dexscreener.com/latest/dex/tokens/{','.join(chunk)}"
        req = urllib.request.Request(url, headers={"User-Agent": "paper-tick-logger/1.0"})
        data = None
        for _attempt in range(2):
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                break
            except Exception:
                if _attempt == 1:
                    raise
                time.sleep(2)

        by_tok: dict[str, list[dict]] = {}
        for p in data.get("pairs") or []:
            if p.get("chainId") != "solana":
                continue
            base_addr = (p.get("baseToken") or {}).get("address")
            if base_addr:
                by_tok.setdefault(base_addr, []).append(p)

        for tok in chunk:
            pairs = by_tok.get(tok) or []
            if not pairs:
                continue
            best = max(pairs, key=lambda x: float((x.get("liquidity") or {}).get("usd") or 0.0))
            tx5 = (best.get("txns") or {}).get("m5") or {}
            out[tok] = {
                "price_usd": float(best.get("priceUsd") or 0.0),
                "liq_usd": float((best.get("liquidity") or {}).get("usd") or 0.0),
                "vol5_usd": float((best.get("volume") or {}).get("m5") or 0.0),
                "buys5": int(tx5.get("buys") or 0),
                "sells5": int(tx5.get("sells") or 0),
                "mc_usd": float(best.get("marketCap") or best.get("fdv") or 0.0),
                "pair_addr": str(best.get("pairAddress") or ""),
            }
    return out


def main() -> None:
    tconn = init_ticks_db()
    print("paper-tick-logger avviato (intervallo 30s).", flush=True)

    while True:
        t0 = time.monotonic()
        try:
            open_pos = get_open_positions()
            if open_pos:
                quotes = fetch_dexscreener([t for _, t, _ in open_pos])
                now_dt = datetime.now(timezone.utc)
                ts_sec = now_dt.timestamp()
                ts_utc = now_dt.isoformat()

                rows_to_insert = []
                for pos_id, tok, entry_px in open_pos:
                    q = quotes.get(tok)
                    if not q:
                        continue
                    rows_to_insert.append(
                        (
                            pos_id, tok, ts_sec, ts_utc, entry_px,
                            q["price_usd"], q["liq_usd"], q["vol5_usd"],
                            q["buys5"], q["sells5"], q["mc_usd"], q["pair_addr"],
                        )
                    )

                if rows_to_insert:
                    tconn.executemany(
                        """
                        INSERT INTO ticks (
                            pos_id, token, ts_sec, ts_utc, entry_px,
                            price_usd, liq_usd, vol5_usd, buys5, sells5, mc_usd, pair_addr
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        rows_to_insert,
                    )
                    tconn.commit()
                    print(f"[{ts_utc[:19]}] Salvati {len(rows_to_insert)} tick (posizioni aperte: {len(open_pos)}).", flush=True)
        except Exception as exc:
            print(f"[ERRORE] {exc}", flush=True)
            import html
            from tg_alerts import send_alert
            send_alert("tick_logger_err", f"🚨 <b>ERRORE TICK LOGGER</b>\n<code>{html.escape(str(exc))[:300]}</code>", cooldown_sec=900)

        elapsed = time.monotonic() - t0
        time.sleep(max(1.0, INTERVAL_SEC - elapsed))


if __name__ == "__main__":
    main()
