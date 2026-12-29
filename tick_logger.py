from __future__ import annotations
import json
import os
import sqlite3
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

from wallets_config import PAPER_DBS, WALLETS
import http_client
_WALLET_KEY_BY_DB = {w["db"]: w["key"] for w in WALLETS}
TICKS_DB = "/home/azureuser/memecoin_bot/wave2_ticks.db"
INTERVAL_SEC = 30.0
POST_EXIT_SEC = 900.0
NEAR_MISS_HOLD_SEC = 2100.0
NEAR_MISS_HOLD_BY_ENGINE: dict[str, float] = {
    "WAKE": 3600.0,
}
_LAST_VALID_PX: dict[str, float] = {}
# A jump rejected as outlier, waiting for confirmation: token -> (px, consecutive ticks seen)
_PENDING_JUMP: dict[str, tuple[float, int]] = {}
OUTLIER_CONFIRM_TICKS = 2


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
        # A real rug or pump keeps the new level: after OUTLIER_CONFIRM_TICKS consistent ticks
        # it becomes the baseline (otherwise every later tick would stay flagged forever).
        pend = _PENDING_JUMP.get(tok)
        seen = pend[1] + 1 if (pend and 0.5 <= px / pend[0] <= 2.0) else 1
        if seen < OUTLIER_CONFIRM_TICKS:
            _PENDING_JUMP[tok] = (px, seen)
            return 1
        _PENDING_JUMP.pop(tok, None)
        _LAST_VALID_PX[tok] = px
        return 0
    if prev <= 0.0 and entry_px > 0.0 and (px / entry_px > 25.0):
        return 1
    if entry_px > 0.0 and (px / entry_px > 50.0) and liq < 2000.0:
        return 1
    _PENDING_JUMP.pop(tok, None)
    _LAST_VALID_PX[tok] = px
    return 0


def _forget_untracked(tokens: set[str]) -> None:
    """Drop baselines of tokens no longer tracked, so a later re-entry starts from its own entry price."""
    for cache in (_LAST_VALID_PX, _PENDING_JUMP):
        for t in [t for t in cache if t not in tokens]:
            cache.pop(t, None)


def _near_miss_hold_sec(engine: str | None) -> float:
    return NEAR_MISS_HOLD_BY_ENGINE.get(str(engine or "").upper(), NEAR_MISS_HOLD_SEC)


def get_recent_near_misses(tconn: sqlite3.Connection) -> list[tuple[int, str, float]]:
    now_ts = time.time()
    max_hold = max(NEAR_MISS_HOLD_SEC, *NEAR_MISS_HOLD_BY_ENGINE.values())
    rows = tconn.execute(
        "SELECT id, token, COALESCE(entry_px, 0.0), engine, ts_sec FROM near_miss WHERE ts_sec >= ? ORDER BY id DESC",
        (now_ts - max_hold,),
    ).fetchall()
    seen: set[str] = set()
    out: list[tuple[int, str, float]] = []
    for nm_id, tok, epx, eng, ts_sec in rows:
        if (now_ts - float(ts_sec or 0.0)) > _near_miss_hold_sec(eng):
            continue
        t_s = str(tok)
        if t_s in seen:
            continue
        seen.add(t_s)
        out.append((int(nm_id), t_s, float(epx or 0.0)))
    return out


def get_open_positions() -> list[tuple[int, str, float, str]]:
    """(pos_id + tick_offset, token, entry_px, wallet) per token: an open position if any wallet
    holds one, otherwise the most recent one closed in the last POST_EXIT_SEC."""
    cands: list[tuple[bool, int, str, float, str]] = []
    for offset, db_path in PAPER_DBS:
        wname = _WALLET_KEY_BY_DB.get(db_path, os.path.basename(db_path))
        if not os.path.exists(db_path):
            continue
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        except sqlite3.Error as exc:
            print(f"[TICKS] {wname} non leggibile: {exc}", flush=True)
            continue
        try:
            rows = conn.execute(
                "SELECT id, token, entry_px, status = 'OPEN' FROM positions "
                "WHERE status = 'OPEN' OR (exit_ts IS NOT NULL AND exit_ts >= ?) ORDER BY id DESC",
                (time.time() - POST_EXIT_SEC,),
            ).fetchall()
            for r in rows:
                cands.append((bool(r[3]), offset + int(r[0]), str(r[1]), float(r[2] or 0.0), wname))
        except sqlite3.Error as exc:
            # One wallet DB failing must not drop the ticks of all the others
            print(f"[TICKS] {wname} saltato: {exc}", flush=True)
        finally:
            conn.close()
    seen_tokens: set[str] = set()
    out: list[tuple[int, str, float, str]] = []
    for is_open, pos_id, tok, entry_px, wname in sorted(cands, key=lambda c: not c[0]):
        if tok not in seen_tokens:
            seen_tokens.add(tok)
            out.append((pos_id, tok, entry_px, wname))
    return out


def _fetch_chunk(chunk: list[str]) -> dict:
    url = f"https://api.dexscreener.com/latest/dex/tokens/{','.join(chunk)}"
    req = urllib.request.Request(url, headers={"User-Agent": "paper-tick-logger/1.0"})
    for attempt in range(2):
        try:
            with http_client.open_url(req, timeout=15) as resp:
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
                _forget_untracked(set(all_toks))
                flags: dict[tuple[str, float], int] = {}
                now_dt = datetime.now(timezone.utc)
                ts_sec = now_dt.timestamp()
                ts_utc = now_dt.isoformat()

                rows_to_insert = []
                for pos_id, tok, entry_px, wname in open_pos:
                    q = quotes.get(tok)
                    if not q:
                        continue
                    if (tok, entry_px) not in flags:
                        flags[(tok, entry_px)] = _is_price_outlier(tok, entry_px, q["price_usd"], q["liq_usd"])
                    out_flag = flags[(tok, entry_px)]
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
                    if (tok, entry_px) not in flags:
                        flags[(tok, entry_px)] = _is_price_outlier(tok, entry_px, q["price_usd"], q["liq_usd"])
                    out_flag = flags[(tok, entry_px)]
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
            if tconn.in_transaction:
                tconn.rollback()
            try:
                import html
                from tg_alerts import send_alert
                send_alert("tick_logger_err", f"🚨 <b>ERRORE TICK LOGGER</b>\n<code>{html.escape(str(exc)[:300])}</code>", cooldown_sec=900)
            except Exception as alert_exc:
                print(f"[ERRORE] alert non inviato: {alert_exc}", flush=True)

        elapsed = time.monotonic() - t0
        time.sleep(max(1.0, INTERVAL_SEC - elapsed))


if __name__ == "__main__":
    main()
