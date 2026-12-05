import os
import sqlite3
import time

import paper_trader as pt

W1_DB = "/home/azureuser/memecoin_bot/wave2_w1.db"


def init_offset() -> int:
    updates = pt._tg_get_updates(0, poll_timeout=0)
    if not updates:
        return 0
    return max(int(u["update_id"]) for u in updates) + 1


def main() -> None:
    start_ts = time.time()
    schema = pt.detect_schema(pt.SOURCE_DB)
    tg_offset = init_offset()
    pt.log(f"[TG BOT] Avviato servizio dedicato (long polling 20s, offset={tg_offset})")

    while True:
        try:
            if os.path.exists(W1_DB):
                pconn = sqlite3.connect(f"file:{W1_DB}?mode=ro", uri=True, timeout=5)
                try:
                    tg_offset = pt.poll_telegram_commands(
                        pconn, schema, start_ts, tg_offset, poll_timeout=20
                    )
                finally:
                    pconn.close()
            else:
                time.sleep(2)
        except Exception as exc:
            pt.log(f"[TG BOT ERROR] {exc}")
            time.sleep(2)


if __name__ == "__main__":
    main()
