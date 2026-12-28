#!/usr/bin/env python3
"""On-demand cold-archiver for old snapshots (memecoins.db) and ticks (wave2_ticks.db).

Never runs automatically unless invoked explicitly (defaults to --dry-run).
Copies rows older than --keep-days into an archive SQLite DB before deleting
them in small batches and running WAL TRUNCATE checkpoint.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import time
from datetime import datetime, timezone

BASE_DIR = os.environ.get("MEMECOIN_BASE_DIR", "/home/azureuser/memecoin_bot")


def archive_snapshots(
    src_db: str,
    archive_db: str,
    keep_days: int = 45,
    batch_size: int = 5000,
    dry_run: bool = True,
) -> int:
    cutoff_iso = datetime.fromtimestamp(time.time() - keep_days * 86400.0, tz=timezone.utc).isoformat()
    if dry_run:
        conn = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=5)
        conn.execute("PRAGMA query_only = ON;")
        try:
            cnt = conn.execute("SELECT COUNT(*) FROM snapshots WHERE collected_at_utc < ?", (cutoff_iso,)).fetchone()[0]
            return int(cnt)
        finally:
            conn.close()

    src = sqlite3.connect(src_db, timeout=15)
    src.execute("PRAGMA busy_timeout = 15000;")
    schema_sql = src.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='snapshots'").fetchone()[0]
    os.makedirs(os.path.dirname(os.path.abspath(archive_db)), exist_ok=True)
    dst = sqlite3.connect(archive_db, timeout=15)
    dst.execute("PRAGMA journal_mode=WAL;")
    dst.execute(schema_sql.replace("CREATE TABLE snapshots", "CREATE TABLE IF NOT EXISTS snapshots", 1))
    dst.commit()

    cols = [r[1] for r in src.execute("PRAGMA table_info(snapshots)").fetchall()]
    col_list = ", ".join(cols)
    ph = ", ".join("?" for _ in cols)
    moved = 0
    try:
        while True:
            rows = src.execute(
                f"SELECT {col_list} FROM snapshots WHERE collected_at_utc < ? ORDER BY id ASC LIMIT ?",
                (cutoff_iso, batch_size),
            ).fetchall()
            if not rows:
                break
            dst.executemany(f"INSERT OR IGNORE INTO snapshots ({col_list}) VALUES ({ph})", rows)
            dst.commit()
            ids = [(r[0],) for r in rows]
            src.executemany("DELETE FROM snapshots WHERE id = ?", ids)
            src.commit()
            moved += len(rows)
        src.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    finally:
        dst.close()
        src.close()
    return moved


def archive_ticks(
    src_db: str,
    archive_db: str,
    keep_days: int = 45,
    batch_size: int = 5000,
    dry_run: bool = True,
) -> tuple[int, int]:
    cutoff_ts = time.time() - keep_days * 86400.0
    if dry_run:
        conn = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=5)
        conn.execute("PRAGMA query_only = ON;")
        try:
            n_t = conn.execute("SELECT COUNT(*) FROM ticks WHERE ts_sec < ?", (cutoff_ts,)).fetchone()[0]
            n_nm = conn.execute("SELECT COUNT(*) FROM near_miss_ticks WHERE ts_sec < ?", (cutoff_ts,)).fetchone()[0]
            return int(n_t), int(n_nm)
        finally:
            conn.close()

    src = sqlite3.connect(src_db, timeout=15)
    src.execute("PRAGMA busy_timeout = 15000;")
    os.makedirs(os.path.dirname(os.path.abspath(archive_db)), exist_ok=True)
    dst = sqlite3.connect(archive_db, timeout=15)
    dst.execute("PRAGMA journal_mode=WAL;")
    counts = []
    try:
        for tbl in ("ticks", "near_miss_ticks"):
            schema_sql = src.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (tbl,)).fetchone()[0]
            dst.execute(schema_sql.replace(f"CREATE TABLE {tbl}", f"CREATE TABLE IF NOT EXISTS {tbl}", 1))
            dst.commit()
            cols = [r[1] for r in src.execute(f"PRAGMA table_info({tbl})").fetchall()]
            col_list = ", ".join(cols)
            ph = ", ".join("?" for _ in cols)
            moved = 0
            while True:
                rows = src.execute(
                    f"SELECT {col_list} FROM {tbl} WHERE ts_sec < ? ORDER BY id ASC LIMIT ?",
                    (cutoff_ts, batch_size),
                ).fetchall()
                if not rows:
                    break
                dst.executemany(f"INSERT OR IGNORE INTO {tbl} ({col_list}) VALUES ({ph})", rows)
                dst.commit()
                src.executemany(f"DELETE FROM {tbl} WHERE id = ?", [(r[0],) for r in rows])
                src.commit()
                moved += len(rows)
            counts.append(moved)
        src.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    finally:
        dst.close()
        src.close()
    return counts[0], counts[1]


def main() -> None:
    parser = argparse.ArgumentParser(description="Archive old snapshots/ticks into cold SQLite DBs.")
    parser.add_argument("--keep-days", type=int, default=45)
    parser.add_argument("--execute", action="store_true", help="Actually move rows (default is dry-run).")
    args = parser.parse_args()
    dry = not args.execute
    tag = datetime.now(timezone.utc).strftime("%Y%m")
    mc_src = os.path.join(BASE_DIR, "memecoins.db")
    tk_src = os.path.join(BASE_DIR, "wave2_ticks.db")
    if os.path.exists(mc_src):
        n_snaps = archive_snapshots(mc_src, os.path.join(BASE_DIR, "backups", f"memecoins_archive_{tag}.db"), args.keep_days, dry_run=dry)
        print(f"snapshots (> {args.keep_days}d): {n_snaps} ({'dry-run' if dry else 'archived'})")
    if os.path.exists(tk_src):
        n_t, n_nm = archive_ticks(tk_src, os.path.join(BASE_DIR, "backups", f"ticks_archive_{tag}.db"), args.keep_days, dry_run=dry)
        print(f"ticks/near_miss_ticks (> {args.keep_days}d): {n_t}/{n_nm} ({'dry-run' if dry else 'archived'})")


if __name__ == "__main__":
    main()
