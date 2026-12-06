import os
import re
import time
import sqlite3
from datetime import datetime, timezone
import requests

SOL_MINT = "So11111111111111111111111111111111111111112"

STABLE_MINTS = {
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
}
DB_PATH = "/home/azureuser/memecoin_bot/memecoins.db"
ENV_PATH = "/home/azureuser/memecoin_bot/.env"


def get_helius_key():
    if not os.path.exists(ENV_PATH):
        return ""
    with open(ENV_PATH, encoding="utf-8", errors="ignore") as f:
        for line in f:
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                v = v.strip().strip('"').strip("'")
                if "HELIUS" in k.upper() and v:
                    m = re.search(r"api-key=([A-Za-z0-9-]+)", v)
                    return m.group(1) if m else v
    return ""


def ensure_tables(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS smart_wallets (
            wallet TEXT PRIMARY KEY,
            tx_per_hour REAL,
            swap_pct REAL,
            runner_hits INTEGER DEFAULT 0,
            status TEXT DEFAULT 'ACTIVE',
            added_at_utc TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS smart_signals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts_utc TEXT,
            wallet TEXT,
            token_address TEXT,
            tx_type TEXT,
            signature TEXT UNIQUE,
            notes TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS dev_profiles (
            deployer_wallet TEXT PRIMARY KEY,
            tokens_seen INTEGER DEFAULT 0,
            rugs_seen INTEGER DEFAULT 0,
            runners_seen INTEGER DEFAULT 0,
            last_updated_utc TEXT
        )
    """)


def run_cycle():
    api_key = get_helius_key()
    if not api_key:
        print("Chiave HELIUS non trovata in .env")
        return

    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    # Fase DB 1: init tabelle e lettura wallet attivi (senza tenere connessioni aperte su HTTP)
    cm = sqlite3.connect(DB_PATH, timeout=30)
    try:
        cm.execute("PRAGMA journal_mode=WAL;")
        cur = cm.cursor()
        ensure_tables(cur)
        cm.commit()
        active_wallets = [
            r[0] for r in cur.execute("SELECT wallet FROM smart_wallets WHERE status='ACTIVE'").fetchall()
        ]
    finally:
        cm.close()

    if not active_wallets:
        print("Nessun smart wallet ACTIVE in tabella.")
        return

    # Fase rete 1: chiamate Helius sugli smart wallet in memoria (nessun lock DB)
    signal_rows = []
    observed_mints = set()

    recent_buy_mints = set()
    for idx, w in enumerate(active_wallets, 1):
        url = f"https://api.helius.xyz/v0/addresses/{w}/transactions?api-key={api_key}&limit=25"
        try:
            resp = requests.get(url, timeout=15)
            txs = resp.json() if resp.status_code == 200 else []
        except Exception as exc:
            print(f"[{idx:02d}] {w[:10]}... ERR: {exc}")
            continue

        for tx in txs:
            tx_type = tx.get("type") or "UNKNOWN"
            sig = tx.get("signature")
            ts = tx.get("timestamp")
            ts_str = (
                datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                if ts
                else now_utc
            )
            if tx_type != "SWAP" or not sig:
                continue

            mints_in_tx = set()
            is_recent = (not ts) or ((time.time() - float(ts)) <= 6 * 3600)
            for tt in tx.get("tokenTransfers") or []:
                m = tt.get("mint")
                if m and m != SOL_MINT and m not in STABLE_MINTS:
                    mints_in_tx.add(m)
                    if is_recent and tt.get("toUserAccount") == w:
                        recent_buy_mints.add(m)

            for mint in mints_in_tx:
                observed_mints.add(mint)
                signal_rows.append((ts_str, w, mint, tx_type, sig, "observe_only"))

        time.sleep(0.25)

    # Fase DB 2: salvataggio rapido smart_signals + lettura mint da mappare e performance
    new_signals = 0
    to_check_devs = []
    perf_map = {}
    cm = sqlite3.connect(DB_PATH, timeout=30)
    try:
        cur = cm.cursor()
        for row in signal_rows:
            cur.execute(
                """
                INSERT OR IGNORE INTO smart_signals (ts_utc, wallet, token_address, tx_type, signature, notes)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                row,
            )
            if cur.rowcount > 0:
                new_signals += 1
        new_tokens = 0
        now_iso = datetime.now(timezone.utc).isoformat()
        now_epoch = int(time.time())
        for mint in recent_buy_mints:
            cur.execute(
                """
                INSERT OR IGNORE INTO tokens (
                    token_address, first_seen_utc, last_seen_utc, status, next_snapshot_at, source
                )
                VALUES (?, ?, ?, 'active', ?, 'smart_wallet')
                """,
                (mint, now_iso, now_iso, now_epoch),
            )
            if cur.rowcount > 0:
                new_tokens += 1
        if new_tokens > 0:
            print(f"[SMART] Accodati {new_tokens} nuovi token in tracking (source=smart_wallet)")
        cm.commit()

        # Aggiorna dev_profiles solo per i mint osservati che non hanno ancora un deployer censito
        known_mints = {
            r[0]
            for r in cur.execute(
                "SELECT token_address FROM smart_signals WHERE notes LIKE 'dev_mapped:%'"
            ).fetchall()
        }
        to_check_devs = [m for m in sorted(observed_mints) if m not in known_mints][:25]

        if to_check_devs:
            ph = ",".join("?" for _ in to_check_devs)
            perf_rows = cur.execute(
                f"""
                WITH first_s AS (
                    SELECT token_address, price_usd AS p0
                    FROM snapshots
                    WHERE id IN (
                        SELECT MIN(id) FROM snapshots
                        WHERE price_usd > 0 AND token_address IN ({ph})
                        GROUP BY token_address
                    )
                )
                SELECT s.token_address,
                       (MAX(s.price_usd) - f.p0) / f.p0 * 100.0 AS max_pct,
                       (MIN(s.price_usd) - f.p0) / f.p0 * 100.0 AS min_pct
                FROM snapshots s
                JOIN first_s f ON s.token_address = f.token_address
                WHERE s.price_usd > 0 AND s.token_address IN ({ph})
                GROUP BY s.token_address
                """,
                (*to_check_devs, *to_check_devs),
            ).fetchall()
            perf_map = {tok: (mx, mn) for tok, mx, mn in perf_rows}
    finally:
        cm.close()

    # Fase rete 2: chiamate Helius per identificare i deployer (nessun lock DB)
    dev_updates = []
    for mint in to_check_devs:
        url = f"https://api.helius.xyz/v0/addresses/{mint}/transactions?api-key={api_key}&limit=50"
        try:
            resp = requests.get(url, timeout=15)
            txs = resp.json() if resp.status_code == 200 else []
        except Exception:
            continue
        if not txs:
            continue

        deployer = txs[-1].get("feePayer")
        if not deployer:
            continue

        mx, mn = perf_map.get(mint, (0.0, 0.0))
        is_runner = 1 if mx >= 100.0 else 0
        is_rug = 1 if mn <= -90.0 else 0
        dev_updates.append((deployer, is_rug, is_runner, mint))
        time.sleep(0.25)

    # Fase DB 3: scrittura rapida dev_profiles + smart_signals + conteggi finali
    dev_updated = 0
    cm = sqlite3.connect(DB_PATH, timeout=30)
    try:
        cur = cm.cursor()
        for deployer, is_rug, is_runner, mint in dev_updates:
            cur.execute(
                """
                INSERT INTO dev_profiles (deployer_wallet, tokens_seen, rugs_seen, runners_seen, last_updated_utc)
                VALUES (?, 1, ?, ?, ?)
                ON CONFLICT(deployer_wallet) DO UPDATE SET
                    tokens_seen = dev_profiles.tokens_seen + 1,
                    rugs_seen = dev_profiles.rugs_seen + excluded.rugs_seen,
                    runners_seen = dev_profiles.runners_seen + excluded.runners_seen,
                    last_updated_utc = excluded.last_updated_utc
                """,
                (deployer, is_rug, is_runner, now_utc),
            )
            cur.execute(
                """
                UPDATE smart_signals
                SET notes = 'dev_mapped:' || ?
                WHERE token_address = ? AND notes = 'observe_only'
                """,
                (deployer, mint),
            )
            dev_updated += 1
        if dev_updates:
            cm.commit()
        tot_sig = cur.execute("SELECT COUNT(*) FROM smart_signals").fetchone()[0]
        tot_dev = cur.execute("SELECT COUNT(*) FROM dev_profiles").fetchone()[0]
    finally:
        cm.close()

    print(
        f"[{now_utc}] Nuovi segnali: {new_signals} (tot={tot_sig}) | "
        f"Nuovi dev mappati: {dev_updated} (tot={tot_dev})"
    )


if __name__ == "__main__":
    run_cycle()
