import argparse
import json
import os
import sqlite3
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone

from observe_smart_and_devs import get_helius_keys

BASE_DIR = "/home/azureuser/memecoin_bot"
MEMECOINS_DB = os.path.join(BASE_DIR, "memecoins.db")
ALPHA_CALLS_DB = os.path.join(BASE_DIR, "alpha_calls.db")
HELIUS_BASE = "https://api.helius.xyz/v0/addresses"


def fetch_txs(addr: str, api_key: str, limit: int = 50, tx_type: str | None = None) -> list[dict]:
    url = f"{HELIUS_BASE}/{addr}/transactions?api-key={api_key}&limit={limit}"
    if tx_type:
        url += f"&type={tx_type}"
    req = urllib.request.Request(url, headers={"User-Agent": "n1t-smart-discover/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data if isinstance(data, list) else []
    except Exception:
        return []


def get_top_runners(limit: int = 25) -> list[tuple[str, str, float]]:
    runners: dict[str, tuple[str, float]] = {}

    # 1. Top runner da memecoins.db
    c = sqlite3.connect(f"file:{MEMECOINS_DB}?mode=ro", uri=True)
    rows = c.execute("""
        WITH agg AS (
            SELECT token_address,
                   MIN(id) AS first_id,
                   MAX(price_usd) AS max_px,
                   MAX(liquidity_usd) AS max_liq,
                   COUNT(*) AS n_snaps
            FROM snapshots
            WHERE price_usd > 0
            GROUP BY token_address
            HAVING n_snaps >= 3 AND max_liq >= 15000
        )
        SELECT a.token_address, COALESCE(t.symbol, '?'), (a.max_px / s0.price_usd) AS mult
        FROM agg a
        JOIN snapshots s0 ON s0.id = a.first_id
        LEFT JOIN tokens t ON t.token_address = a.token_address
        WHERE s0.price_usd > 0
          AND (a.max_px / s0.price_usd) BETWEEN 3.0 AND 300.0
        ORDER BY mult DESC
        LIMIT ?
    """, (limit,)).fetchall()
    c.close()
    for mint, sym, mult in rows:
        runners[mint] = (sym, float(mult))

    # 2. Integra con top runner da alpha_calls.db (se presente)
    try:
        ac = sqlite3.connect(f"file:{ALPHA_CALLS_DB}?mode=ro", uri=True)
        arows = ac.execute("""
            SELECT mint, COALESCE(symbol, '?'), MAX(peak_mult) AS m
            FROM calls
            WHERE peak_mult >= 3.0 AND mint IS NOT NULL
            GROUP BY mint
            ORDER BY m DESC
            LIMIT 10
        """).fetchall()
        ac.close()
        for mint, sym, mult in arows:
            if mint not in runners or float(mult) > runners[mint][1]:
                runners[mint] = (sym, float(mult))
    except Exception:
        pass

    return sorted([(m, s, x) for m, (s, x) in runners.items()], key=lambda r: r[2], reverse=True)[:limit]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runners", type=int, default=25, help="Numero massimo di runner da analizzare")
    ap.add_argument("--min-hits", type=int, default=2, help="Minimo runner distinti per candidato")
    ap.add_argument("--max-txh", type=float, default=40.0, help="Soglia massima tx/ora anti-bot")
    ap.add_argument("--min-swap", type=float, default=40.0, help="Percentuale minima di SWAP")
    ap.add_argument("--add", type=int, default=0, help="Inserisce i top N candidati puliti in smart_wallets")
    args = ap.parse_args()

    keys = get_helius_keys()
    api_key = keys[0] if keys else ""
    if not api_key:
        raise SystemExit("Errore: chiave Helius non trovata.")

    c = sqlite3.connect(f"file:{MEMECOINS_DB}?mode=ro", uri=True)
    known_wallets = {r[0] for r in c.execute("SELECT wallet FROM smart_wallets").fetchall()}
    known_devs = {r[0] for r in c.execute("SELECT deployer_wallet FROM dev_profiles").fetchall()}
    c.close()

    runners = get_top_runners(args.runners)
    print(f"Analizzo {len(runners)} runner (>=3x) via Helius...")

    wallet_hits: dict[str, set[str]] = defaultdict(set)
    for idx, (mint, sym, mult) in enumerate(runners, 1):
        txs = fetch_txs(mint, api_key, limit=50, tx_type="SWAP")
        for tx in txs:
            payer = tx.get("feePayer")
            if not payer or payer in known_wallets or payer in known_devs:
                continue
            # Verifica che il payer abbia effettivamente ricevuto il token (buy)
            for tr in tx.get("tokenTransfers") or []:
                if tr.get("mint") == mint and tr.get("toUserAccount") == payer:
                    wallet_hits[payer].add(f"{sym}({mult:.1f}x)")
                    break
        time.sleep(0.25)

    candidates = [
        (w, sorted(hits))
        for w, hits in wallet_hits.items()
        if len(hits) >= args.min_hits
    ]
    candidates.sort(key=lambda x: len(x[1]), reverse=True)
    print(f"Trovati {len(candidates)} wallet nuovi presenti su >= {args.min_hits} runner. Profilo i top 20...\n")

    scored = []
    for w, hits in candidates[:20]:
        txs = fetch_txs(w, api_key, limit=25)
        time.sleep(0.25)
        if len(txs) < 3:
            continue
        ts_list = [tx.get("timestamp", 0) for tx in txs if tx.get("timestamp")]
        span_h = max((max(ts_list) - min(ts_list)) / 3600.0, 0.05) if len(ts_list) >= 2 else 1.0
        tx_per_hour = len(txs) / span_h
        swaps = sum(1 for tx in txs if tx.get("type") == "SWAP")
        swap_pct = (swaps / len(txs)) * 100.0
        is_clean = (tx_per_hour <= args.max_txh) and (swap_pct >= args.min_swap)
        scored.append((is_clean, len(hits), tx_per_hour, swap_pct, w, hits))

    scored.sort(key=lambda r: (r[0], r[1], -r[2]), reverse=True)
    print(f"{'OK':3s} {'WALLET':44s} {'HITS':4s} {'TX/H':6s} {'SWAP%':6s} RUNNER")
    print("-" * 95)
    clean_list = []
    for is_clean, n_hits, txh, spct, w, hits in scored:
        flag = "OK" if is_clean else "BOT"
        print(f"{flag:3s} {w:44s} {n_hits:4d} {txh:6.1f} {spct:5.1f}% {', '.join(hits[:4])}")
        if is_clean:
            clean_list.append((w, txh, spct, n_hits))

    if args.add > 0 and clean_list:
        to_add = clean_list[:args.add]
        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        cw = sqlite3.connect(MEMECOINS_DB)
        for w, txh, spct, n_hits in to_add:
            cw.execute(
                "INSERT OR IGNORE INTO smart_wallets (wallet, tx_per_hour, swap_pct, runner_hits, status, added_at_utc) "
                "VALUES (?, ?, ?, ?, 'ACTIVE', ?)",
                (w, round(txh, 2), round(spct, 1), n_hits, now_utc),
            )
        cw.commit()
        cw.close()
        print(f"\nInseriti {len(to_add)} nuovi wallet ACTIVE in smart_wallets.")


if __name__ == "__main__":
    main()
