#!/usr/bin/env python3
"""Standalone daily backup & safe WAL checkpoint runner (run via systemd timer).

Keeps backup I/O and memory spikes completely outside paper-telegram.service
and off /tmp (tmpfs in RAM).
"""
from __future__ import annotations

import glob
import os
import sqlite3
import sys

BASE_DIR = os.environ.get("MEMECOIN_BASE_DIR", "/home/azureuser/memecoin_bot")
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)


def checkpoint_wal_dbs(base_dir: str = BASE_DIR, timeout_sec: float = 5.0) -> list[tuple[str, int, int, int]]:
    """Run a gentle WAL TRUNCATE checkpoint on active .db files (never raises)."""
    results: list[tuple[str, int, int, int]] = []
    for path in sorted(glob.glob(os.path.join(base_dir, "*.db"))):
        if ".bak" in os.path.basename(path):
            continue
        wal_path = path + "-wal"
        if not os.path.exists(wal_path):
            continue
        conn = None
        try:
            conn = sqlite3.connect(path, timeout=timeout_sec)
            conn.execute(f"PRAGMA busy_timeout = {int(timeout_sec * 1000)};")
            row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE);").fetchone()
            if row and len(row) >= 3:
                results.append((os.path.basename(path), int(row[0]), int(row[1]), int(row[2])))
        except Exception as exc:
            print(f"[CHECKPOINT WARN] {os.path.basename(path)}: {exc}", flush=True)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    return results


def main() -> None:
    import paper_trader as pt

    pt.run_backup_task(is_auto=True)
    ck = checkpoint_wal_dbs(BASE_DIR)
    if ck:
        summary = ", ".join(f"{name}(busy={b},log={lg},ckpt={cp})" for name, b, lg, cp in ck)
        print(f"[CHECKPOINT] {summary}", flush=True)


if __name__ == "__main__":
    main()
