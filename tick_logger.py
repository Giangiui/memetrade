from __future__ import annotations
import json
import os
import sqlite3
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

from wallets_config import PAPER_DBS
TICKS_DB = "/home/azureuser/memecoin_bot/wave2_ticks.db"
INTERVAL_SEC = 30.0
POST_EXIT_SEC = 900.0
NEAR_MISS_HOLD_SEC = 2100.0
_LAST_VALID_PX: dict[str, float] = {}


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
    existing = {r[1] for r in conn.execute("PRAGMA table_info(ticks)").fetchall()}
    if "wallet_name" not in existing:
        conn.execute("ALTER TABLE ticks ADD COLUMN wallet_name TEXT;")
    if "is_outlier" not in existing:
        conn.execute("ALTER TABLE ticks ADD COLUMN is_outlier INTEGER NOT NULL DEFAULT 0;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS near_miss (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts_sec REAL NOT NULL,
            ts_utc TEXT NOT NULL,
            source TEXT NOT NULL,
            engine TEXT NOT NULL,
            block_reason TEXT NOT NULL,
            token TEXT NOT NULL,
            symbol TEXT DEFAULT '',
            entry_px REAL,
            liq_usd REAL,
            vol5_usd REAL,
            avg_trade REAL,
            buy_ratio REAL,
            age_min REAL,
            grads_1h INTEGER,
            jup_impact_pct REAL,
            jup_rt_spread_pct REAL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS near_miss_ticks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nm_id INTEGER NOT NULL,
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
            is_outlier INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ticks_pos_ts ON ticks(pos_id, ts_sec);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ticks_tok_ts ON ticks(token, ts_sec);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_nm_ts ON near_miss(ts_sec);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_nm_ticks_nm_ts ON near_miss_ticks(nm_id, ts_sec);")
    conn.commit()
    return conn


def _is_price_outlier(tok: str, entry_px: float, px: float, liq: float) -> int:
    if px <= 0.0:
        return 1
    prev = _LAST_VALID_PX.get(tok, 0.0)
    if prev > 0.0 and (px / prev > 10.0 or px / prev < 0.02):
        return 1
    if prev <= 0.0 and entry_px > 0.0 and (px / entry_px > 25.0):
        return 1
    if entry_px > 0.0 and (px / entry_px > 50.0) and liq < 2000.0:
        return 1
    _LAST_VALID_PX[tok] = px
    return 0


def get_recent_near_misses(tconn: sqlite3.Connection) -> list[tuple[int, str, float]]:
    cutoff = time.time() - NEAR_MISS_HOLD_SEC
    rows = tconn.execute(
        "SELECT id, token, COALESCE(entry_px, 0.0) FROM near_miss WHERE ts_sec >= ? ORDER BY id DESC",
        (cutoff,),
    ).fetchall()
    seen: set[str] = set()
    out: list[tuple[int, str, float]] = []
    for nm_id, tok, epx in rows:
        t_s = str(tok)
        if t_s in seen:
            continue
        seen.add(t_s)
        out.append((int(nm_id), t_s, float(epx or 0.0)))
    return out


def get_open_positions() -> list[tuple[int, str, float, str]]:
    seen_tokens: set[str] = set()
    out: list[tuple[int, str, float, str]] = []
    for offset, db_path in PAPER_DBS:
        wname = os.path.basename(db_path).replace("wave2_", "").replace(".db", "").upper()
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
                out.append((offset + int(r[0]), tok, float(r[2] or 0.0), wname))
        finally:
            conn.close()
    return out


def _fetch_chunk(chunk: list[str]) -> dict:
    url = f"https://api.dexscreener.com/latest/dex/tokens/{','.join(chunk)}"
    req = urllib.request.Request(url, headers={"User-Agent": "paper-tick-logger/1.0"})
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception as exc:
            if attempt == 1:
                raise
            retry_after = 2.0
            if isinstance(exc, urllib.error.HTTPError) and exc.code == 429:
                try:
                    retry_after = min(10.0, max(2.0, float(exc.headers.get("Retry-After") or 5.0)))
                except (TypeError, ValueError):
                    retry_after = 5.0
            time.sleep(retry_after)
    return {}


def fetch_dexscreener(tokens: list[str]) -> dict[str, dict]:
    """Best pair per token, 25 tokens per request. A failed chunk is skipped; raises only if every chunk failed."""
    out: dict[str, dict] = {}
    unique = list(dict.fromkeys(tokens))
    last_exc: Exception | None = None
    ok_chunks = 0
    for idx in range(0, len(unique), 25):
        chunk = unique[idx : idx + 25]
        try:
            data = _fetch_chunk(chunk)
        except Exception as exc:
            last_exc = exc
            print(f"[DEXSCREENER] chunk {idx // 25 + 1} ({len(chunk)} token) saltato: {exc}", flush=True)
            continue
        ok_chunks += 1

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
    if ok_chunks == 0 and last_exc is not None:
        raise last_exc
    return out


def main() -> None:
    tconn = init_ticks_db()
    print("paper-tick-logger avviato (intervallo 30s).", flush=True)

    while True:
        t0 = time.monotonic()
        try:
            open_pos = get_open_positions()
            recent_nm = get_recent_near_misses(tconn)
            all_toks = [t for _, t, _, _ in open_pos] + [t for _, t, _ in recent_nm]
            if all_toks:
                quotes = fetch_dexscreener(all_toks)
                now_dt = datetime.now(timezone.utc)
                ts_sec = now_dt.timestamp()
                ts_utc = now_dt.isoformat()

                rows_to_insert = []
                for pos_id, tok, entry_px, wname in open_pos:
                    q = quotes.get(tok)
                    if not q:
                        continue
                    out_flag = _is_price_outlier(tok, entry_px, q["price_usd"], q["liq_usd"])
                    rows_to_insert.append((
                        pos_id, tok, ts_sec, ts_utc, entry_px,
                        q["price_usd"], q["liq_usd"], q["vol5_usd"],
                        q["buys5"], q["sells5"], q["mc_usd"], q["pair_addr"],
                        wname, out_flag,
                    ))

                nm_rows = []
                for nm_id, tok, entry_px in recent_nm:
                    q = quotes.get(tok)
                    if not q:
                        continue
                    out_flag = _is_price_outlier(tok, entry_px, q["price_usd"], q["liq_usd"])
                    nm_rows.append((
                        nm_id, tok, ts_sec, ts_utc, entry_px,
                        q["price_usd"], q["liq_usd"], q["vol5_usd"],
                        q["buys5"], q["sells5"], q["mc_usd"], out_flag,
                    ))

                if rows_to_insert:
                    tconn.executemany(
                        """
                        INSERT INTO ticks (
                            pos_id, token, ts_sec, ts_utc, entry_px,
                            price_usd, liq_usd, vol5_usd, buys5, sells5, mc_usd, pair_addr,
                            wallet_name, is_outlier
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        rows_to_insert,
                    )
                if nm_rows:
                    tconn.executemany(
                        """
                        INSERT INTO near_miss_ticks (
                            nm_id, token, ts_sec, ts_utc, entry_px,
                            price_usd, liq_usd, vol5_usd, buys5, sells5, mc_usd, is_outlier
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        nm_rows,
                    )
                if rows_to_insert or nm_rows:
                    tconn.commit()
                    print(f"[{ts_utc[:19]}] Salvati {len(rows_to_insert)} tick + {len(nm_rows)} nm_tick (open={len(open_pos)}, nm={len(recent_nm)}).", flush=True)
        except Exception as exc:
            print(f"[ERRORE] {exc}", flush=True)
            import html
            from tg_alerts import send_alert
            send_alert("tick_logger_err", f"🚨 <b>ERRORE TICK LOGGER</b>\n<code>{html.escape(str(exc))[:300]}</code>", cooldown_sec=900)

        elapsed = time.monotonic() - t0
        time.sleep(max(1.0, INTERVAL_SEC - elapsed))


if __name__ == "__main__":
    main()
