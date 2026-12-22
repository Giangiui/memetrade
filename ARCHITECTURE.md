# ARCHITECTURE.md — Memecoin Bot (V1, Wave 3.4 & Alpha/Sn0wiper/Veritas)

Technical and operational documentation for the entire system in `code/` and `db/`.
All sections reflect the source code, SQLite schemas, and commit history verified in read-only mode (updated to **Wave 3.4**, **Sn0wiper A/B v3**, and **Veritas v2**).

## 0. Operational Context, Production Paths, and Constraints (AI Handover)

* **Production paths (Linux VM):** all `.py` scripts, `.db` databases, and `.env` files live directly in `/home/azureuser/memecoin_bot/` (`code/` and `db/` only apply to the local export/backup workspace). Automatic backups are stored in `/home/azureuser/memecoin_bot/backups/`. Wave 2.4 history is archived in `/home/azureuser/memecoin_bot/archive_wave24/`.
* **Git versioning:** commits are managed in the **local** repository (`code/`), then pushed to `origin/main` and synced to the VM.
* **Python interpreter:** always use `/home/azureuser/memecoin_bot/venv/bin/python` (not the system `python3`).
* **Strict operational constraints:**
  * Do not modify active strategy logic (`wave2_trader.py`, `wallets_config.py`, `alpha_paper_wallet.py`, `paper_trader.py`) unless explicitly requested.
  * The Smart Money & Dev module (`observe_smart_and_devs.py`, `read_smart_dev_info.py`, `discover_smart_wallets.py`) runs in **observation-only mode** on `ACTIVE` wallets (when paused, `/smart` shows a banner with the last update timestamp).
  * Prioritize RPC/Helius credit optimization and avoiding SQLite write locks on `memecoins.db` (use `?mode=ro` for reads and avoid HTTP calls while SQLite write transactions are open).
  * Never include or print API keys, tokens, session strings, or private IDs from `.env` files.

---

## 1. System Overview and Process Map

The system consists of Python daemons/scripts managed by `systemd` (`BASE_DIR = /home/azureuser/memecoin_bot` in production), on-demand CLI utilities, and shared helper modules.

| Script (`code/`) | Exact Role | Frequency / Cycle | Main Dependencies | Files / DBs Read & Written |
| :--- | :--- | :--- | :--- | :--- |
| **`collector.py`** (`memecoin-collector.service`) | Collects new Solana tokens from PumpPortal WebSocket (`subscribeMigration`, with automatic GeckoTerminal PumpSwap fallback on disconnect, or when the WS stays connected with 0 migrations for 10 min: forced reconnect, fallback until the next migration), DexScreener (`token-profiles/latest/v1`, `token-boosts/latest/v1`, `token-boosts/top/v1`), and Smart Money signals. Tracks `has_boost`/`first_boost_utc`, `dex_paid`/`first_dex_paid_utc`, T0 RugCheck metrics (`rc_score_t0`, `rc_checked_at_utc`, `rc_delay_sec`, `top10_clean_t0`, `insider_pct_t0`, `risks_t0`, `curve_duration_sec`), Ed25519/PDA off-curve checks for `top10_clean_pct`, and `insiders_detected`/`insider_pct`. Computes `real_holder_count` via Helius (`HELIUS_API_KEY_2`/`HELIUS_API_KEY`, 1 page, max 1/cycle, checkpoints `0, 180s, 3600s`) with TG alerts (6h cooldown). Separates HTTP I/O from `executemany` + `commit`. A graduation of a token already tracked sets `source = 'pumpfun_grad'` and revives a `dead`/`stagnant` row; a first boost refreshes `last_seen_utc` and schedules an immediate snapshot; a token `>= 30m` old is marked `dead` after 3 consecutive DexScreener misses (`dex_miss_count`); a RugCheck report without mint/freeze authority fields is retried, not stored. | Main loop every **20s** (`LOOP_INTERVAL = 20`) + continuous WS daemon thread. Adaptive snapshot intervals (`get_next_interval_sec`). | `requests`, `websocket-client`, `tg_alerts`, `sqlite3`, `threading`, `queue` | **Writes:** `memecoins.db` (`tokens`, `snapshots` + `idx_snap_collected_at` index). **Reads:** `paper.env`, `.env`, `config.env`, `bot.env` or `systemctl show` for TG alerts. |
| **`wave2_trader.py`** (`wave2-trader.service`) | **Wave 3.4** multi-wallet paper trading engine (`B1`–`B6`, `C1`, `K1`–`K2`, `F1`–`F4` active + `F5`–`F6` archived). Evaluates Breakout, Confirm `+3m` (`_PENDING_CONFIRM`), Boost (`K1`/`K2`), and Frenzy 3.4 signals; performs anti-honeypot Jupiter round-trip checks (`use_cache=False`), RPC `getTokenSupply` decimals lookup (`entry_px_jup`), atomic opens, live SL/trailing/break-even with Jupiter confirmation (`_confirm_jup_sl_pct`), `75%/25%` Moonbag up to `6h`, close retries/fallback, `near_miss` logging, shadow circuit breaker, and `SIGTERM`/`SIGINT` handling. | Main loop **2s** (`POLL_SECONDS = 2.0`), signal scan **2s** (`SIGNAL_INTERVAL = 2.0`), live DexScreener check **2s** (`DEX_PRICE_INTERVAL = 2.0`), VM check **5m** (`VM_CHECK_INTERVAL = 300s`). | `paper_trader`, `wallets_config`, `tg_alerts`, `fcntl`, `urllib.request`, `sqlite3` | **Reads:** `memecoins.db` (RO; the last 4h of `snapshots` stay in memory and only rows with a higher `id` are read each cycle), `wave2_ticks.db` (RO for close stats), wallet DBs. **Writes:** `wave2_*.db` (all wallet DBs), `wave2_latency.db`, `wave2_trader.lock`, `wave2_trader.log`. |
| **`paper_trader.py`** | Legacy **V1 (N1T base)** engine + shared library for Jupiter quotes (`jupiter_quote`, `jupiter_quote_ex` with `transient`/`no_route` classification and `/dev/shm/jup_cache.db` cache), `detect_schema`, `check_n1_signal`, Telegram send/edit with retry/backoff (`send_telegram`, `edit_telegram_message`), `/coin`, `/mercato`, `/help`, `/backup` (`run_backup_task`), and Telegram command/callback dispatcher (`poll_telegram_commands`, including `/alpha` and `send_open`). | Standalone: **15s** loop (`POLL_SECONDS = 15`). As library: imported continuously by `telegram_bot.py`, `wave2_trader.py`, `alpha_listener.py`, `alpha_paper_wallet.py`. | `read_smart_dev_info`, `wave2_ui`, `daily_report`, `sys_commands`, `wallets_config`, `urllib`, `sqlite3` | **Reads:** `memecoins.db` (RO), `paper_trades.db`, wallet DBs, `wave2_ticks.db`, `alpha_calls.db`. **Writes:** `paper_trades.db` (standalone), `/dev/shm/jup_cache.db`, backup zips in `backups/`. |
| **`alpha_listener.py`** (`alpha-listener.service`) | Telethon userbot client listening to `ALPHA_CHAT_ID`, `SNOW_CHAT_ID` (Sn0wiper via `parse_snowiper_meta`), and `VERITAS_CHAT_ID` (Veritas rich metadata), deduplicating over a 6h window, waiting `3s` (`LATENCY_DELAY_SEC`), querying Jupiter (~20€ / `21.6` USDC), DexScreener, and RugCheck in parallel, tracking multipliers up to 24h, and sending alerts for `TOP_CALLERS` (`alpha.env`: `TOP_CALLERS=id:handle,...`) and milestones (`2x`, `3x`, `5x`, `10x`). | Event-driven on `events.NewMessage` + async `tracker_loop` every **60s**. | `telethon`, `paper_trader` (`jupiter_quote`, `send_telegram`), `asyncio`, `sqlite3` | **Reads:** `alpha.env`. **Writes:** `alpha_calls.db` (`calls`). |
| **`alpha_paper_wallet.py`** (`alpha-paper.service`) | Dedicated paper trading engine for `alpha_calls.db` calls: manages **Sn0wiper A/B v3** (`W_SNOW_S70_20`, `S70_25`, `S70_GH25`, `T18_GH25`, `T18_CONF` + archived), **Veritas v2** (`W_VERITAS_PTP`, `CLEAN`, `BE`, `FAST` + archived), and `W_ALPHA`/`W_ALPHA_BE` (paused). Computes `grads_1h`, `jup_rt_spread_pct`, `entry_vl`, logs near-misses (`wave2_ticks.db` `near_miss`, source `ALPHA`), and handles partial TPs/BE/SL/time exits via Jupiter (`10€`/trade). | Continuous loop every **4s** (`poll_new_calls` + `check_open_positions`); each position is quoted when its gap is due (12s fast-poll near TP/BE or after a partial TP, otherwise 60s/120s; a failed quote is retried at the next loop). | `paper_trader`, `sqlite3`, `urllib.request` | **Reads:** `alpha_calls.db` (RO), `memecoins.db` (RO). **Writes:** `alpha_paper.db` (`positions`, `meta`), `wave2_ticks.db` (`near_miss`). |
| **`tick_logger.py`** (`paper-tick-logger.service`) | Logs high-frequency ticks (every 30s) via DexScreener batch API (25-token chunks, retry/15s timeout, `_is_price_outlier` filter: a >10x or <0.02x jump is flagged until 2 consecutive ticks confirm it, then it becomes the new baseline) for all `OPEN` Wave 3.4 positions and recent `near_miss` tokens; one tick series per token, labelled with an open position when any wallet holds one. | Loop every **30s** (`INTERVAL_SEC = 30.0`). | `wallets_config` (`PAPER_DBS`), `tg_alerts`, `urllib.request`, `sqlite3` | **Reads:** `wave2_*.db` wallet DBs (RO). **Writes:** `wave2_ticks.db` (`ticks`, `near_miss`, `near_miss_ticks`). |
| **`telegram_bot.py`** (`paper-telegram.service`) | Dedicated Telegram long-polling service (`poll_timeout=20`), delegating updates to `paper_trader.poll_telegram_commands()`. | Continuous loop with **20s** long-polling (2s sleep on error/missing DB). | `paper_trader`, `sqlite3` | **Reads:** `wave2_w1.db` (RO as `pconn`), `memecoins.db`. |
| **`observe_smart_and_devs.py`** (`smart-observe.service` / `.timer`) | Observation-only script fetching the last 25 `SWAP` txs for `ACTIVE` `smart_wallets` via Helius (with API key failover) and mapping deployers via standard RPC; separates HTTP phases from SQLite DB open/commit phases. | **One-shot** (`run_cycle()`), typically scheduled every 10m via timer. | `requests`, `sqlite3` | **Reads:** `.env`, `memecoins.db`. **Writes:** `memecoins.db` (`smart_signals`, `dev_profiles`). |
| **`discover_smart_wallets.py`** | On-demand CLI utility to identify candidate smart wallets from top runners in `memecoins.db`. | Manual **on-demand** (`argparse`). | `observe_smart_and_devs`, `urllib.request`, `sqlite3` | **Reads:** `.env`, `memecoins.db` (RO). |
| **`market_context_collector.py`** (`market-context.service`) | Fetches `BTCUSDT` and `SOLUSDT` prices and `15m`/`1h`/`24h` changes (`data-api.binance.vision`) plus the Fear & Greed Index (`api.alternative.me/fng/`). | **One-shot** (`main()`). | `urllib.request`, `sqlite3` | **Writes:** `memecoins.db` (`market_context`). |
| **`bot_watchdog.py`** | Checks `systemd` status of the 6 long-running services (`memecoin-collector`, `wave2-trader`, `paper-telegram`, `paper-tick-logger`, `alpha-listener`, `alpha-paper`), `memecoins.db` snapshot freshness (`<= 300s`), `market_context` freshness (`MARKET_CONTEXT_MAX_AGE_SEC`, default 900s = 3× the 5-min `market-context.timer`), and disk usage (`< 85%`). | **One-shot** (external cron/timer). | `tg_alerts`, `subprocess`, `shutil`, `sqlite3` | **Reads:** `memecoins.db` (RO), `systemd` status. **Writes:** `bot_alert_state.json` in `BASE_DIR` (`BOT_ALERT_STATE_FILE` overrides; atomic writes under `flock`). |
| **`check_milestones.py`** | Checks closed-trade sample thresholds (`TARGETS`: `W_VERITAS_CLEAN`, `W_SNOW_*`, `B2`–`B6`, `C1`, `K1`–`K2`, `F3`) and sends one-time Telegram alerts per milestone (`--dry-run`, `--test-tg`). | **One-shot** / on-demand (or imported by UI). | `tg_alerts`, `sqlite3`, `urllib` | **Reads:** `alpha_paper.db` (RO), `wave2_*.db` wallet DBs (RO). **Writes:** `milestone_state.json`. |
| **`wallets_config.py`** | Centralized config for the **15 Wave 3.4 wallets** (`B1`–`B6`, `C1`, `K1`–`K2`, `F1`–`F4` active + `F5`–`F6` archived) with DB paths, `tick_offset`, `be_arm`/`be_floor`/`be_tag`, `size_mode`, `boost_mode`, `frenzy_mode`, `use_trail`, `moonbag`, `mb_trail`. Exports `WALLETS`, `WALLET_DB_NAMES`, `PAPER_DBS`. | Imported at runtime. | `os` | None. |
| **`wave2_ui.py`** | Telegram HTML formatter for **Wave 3.4**: `/wallet` (grouped by `BREAKOUT`, `CONFIRM`, `BOOST`, `FRENZY`, `ARCHIVIO`), `/open` (with `🌙 Moonbag` toggle), `/stats` (overall or daily), paginated `/storico`, and `/compare` A/B views. | On-demand via `telegram_bot.py` / `wave2_trader.py`. | `wallets_config`, `urllib.request`, `sqlite3` | **Reads:** `wave2_*.db` wallet DBs (RO), DexScreener API. |
| **`sys_commands.py`** | Diagnostic and Alpha Telegram commands: `/disk`, `/status`, `/health`, `/logs`, `/schema`, `/sql` (read-only: `mode=ro` + `query_only` + a SQLite authorizer that allows only reads and introspection PRAGMAs; DB aliases `meme`, `ticks`, `alpha`, `apaper`, `lat`, `w1`–`w8` and every wallet key), `/lat`, and unified C2 `/alpha` layout (`group`, `top`, `trades`, `snow` v3 with HTML-escaped `VL&lt;2`, `veritas` v2, and *"Dall'ultima apertura"* delta block via `tg_last_seen.json`). | On-demand via `paper_trader.poll_telegram_commands`. | `subprocess`, `shutil`, `glob`, `sqlite3` | **Reads:** all `.db` files (RO), `/dev/shm/jup_cache.db`, local logs / `journalctl`. **Writes:** `tg_last_seen.json`. |
| **`daily_report.py`** | Generates `/daily [date] [grad]` with top/flop token stats and coverage across `memecoins.db` and Wave 3.4 wallets. | On-demand via `paper_trader.poll_telegram_commands`. | `wallets_config`, `sqlite3`, `statistics`, `zoneinfo` | **Reads:** `memecoins.db` (RO), `wave2_*.db` wallet DBs (RO). |
| **`read_smart_dev_info.py`** | Read-only helper querying `smart_signals`, `smart_wallets`, `dev_profiles`, and `snapshots` in `memecoins.db` for `/coin` and `/smart` (including paused status banner). | On-demand via `paper_trader.py`. | `sqlite3` | **Reads:** `memecoins.db` (RO). |
| **`tg_alerts.py`** | Centralized Telegram alerting with per-key cooldown and recovery messages (`send_alert`, `clear_alert`). | Imported by `bot_watchdog.py`, `collector.py`, `tick_logger.py`, `wave2_trader.py`, `check_milestones.py`. | `requests`, `subprocess`, `json` | **Reads:** `paper.env`, `.env`, `config.env`, `bot.env` or `systemctl show`. **Writes:** `bot_alert_state.json` in `BASE_DIR` (`BOT_ALERT_STATE_FILE` overrides; atomic writes under `flock`). |

---

## 2. Strategy and Wallet Logic (V1, Wave 3.4 & Alpha)

### 2.1 Strategy V1 (`paper_trader.py`)

* **N1T Signal (`check_n1_signal`):** snapshot series over the last 4h with `len(series) >= 4`, freshness `<= 180s`, `liq >= $3,000`, `vol5 >= $500`, `txns5 >= 5`, `avg_trade >= $40.0`, `buy_ratio >= 0.65`, breakout `last["px"] > prev_max * 1.01`.
* **Quotes, fees, and exits:** fixed hold `1800s` (30m), `INITIAL_BUDGET_EUR = 150.0€`, `TRADE_SIZE_EUR = 20.0€`, `FIXED_FEE_EUR = 0.30€`, `FALLBACK_FRICTION = 0.06` (6%), `EUR_USD = 1.08`. On exit, calls `jupiter_quote`; if no quote and `liq < $500` or `px <= entry_px * 0.05`, closes as `JUPITER_RUG` at `0€`, otherwise uses snapshot-based simulated fallback.

---

### 2.2 Strategy Wave 3.4 (`wave2_trader.py` & `wallets_config.py`)

All wallets start with `START_CAPITAL = 1000.0€`, use real Jupiter quotes (`use_cache=False`) with an anti-honeypot round-trip check (`MAX_ROUNDTRIP_LOSS = 0.18`), compute `entry_px_jup` using actual token decimals fetched via RPC `getTokenSupply` (`SOLANA_RPC_URL` if set, then `api.mainnet-beta.solana.com`, then `solana-rpc.publicnode.com`; no entry, near-miss `DEC_FAIL`, when the lookup fails; the decimals are stored in `positions.tok_dec` and used by every exit price, Jupiter confirmation, and `*_DEXFB` fallback), and schedule async +3s latency checks into `wave2_latency.db`.

#### Wave 3.4 Wallet Summary

| Wallet | Category / Name | DB | Size | Hold | Entry / Exit Rules |
| :--- | :--- | :--- | :---: | :---: | :--- |
| **💎 B1** | `Breakout Core 30m` | `wave2_w1.db` | `10€` | `30m` | `N1` + `Liq $25k–$60k` + `AvgTx <= $300` + `Age <= 8.5m` + M/F OK \| `SL_25` / `BE_50` (`+50%→+5%`) |
| **🛡️ B2** | `Breakout Clean 30m` | `wave2_w2.db` | `10€` | `30m` | Same as `B1` + `Clean` (`Vol5/Liq >= 1.0`, `BuyR <= 85%`) \| `SL_25` / `BE_50` |
| **⚡ B3** | `Breakout BE35 30m` | `wave2_b3.db` | `10€` | `30m` | Same as `B2` (`Clean`) \| `SL_25` / **`BE_35`** (`+35%→+10%`) |
| **🌌 B4** | `Core No-AM` | `wave2_b4.db` | `10€` | `30m` | Same as `B1` + **No-AM** filter (skips `06:00–11:59` `Europe/Rome`) \| `SL_25` / `BE_50` |
| **🦉 B5** | `Clean No-AM` | `wave2_b5.db` | `10€` | `30m` | Same as `B2` (`Clean`) + **No-AM** (skips `06:00–11:59` `Europe/Rome`) \| `SL_25` / `BE_50` |
| **⚖️ B6** | `Clean VarSize` | `wave2_b6.db` | `5/10/15€` | `30m` | Same as `B2` (`Clean`), `am_vl` sizing: `5€` in `06–12` IT, `15€` if `Vol5/Liq >= 2.0`, else `10€` \| `SL_25` / `BE_50` |
| **🔎 C1** | `Breakout Conf +3m` | `wave2_c1.db` | `10€` | `30m` | Queued by `Clean` (`_PENDING_CONFIRM`), enters `180s–240s` later, on a snapshot taken after the queue time and `<= 120s` old, if `px >= +5%` vs `px0`, `Liq >= $25k`, `BuyR 60–85%` \| `SL_25` / `BE_50` |
| **🚀 K1** | `Boost Young` | `wave2_k1.db` | `10€` | `30m` | `has_boost`, `0 <= (now - first_boost) <= 120s`, freshness `<= 120s`, `Age <= 15m`, `Liq >= $20k`, `BuyR >= 55%`, M/F OK \| `SL_25` / `BE_50` |
| **💥 K2** | `Combo DP+Boost` | `wave2_k2.db` | `10€` | `30m` | `has_boost` + `dex_paid`, `0 <= (now - max(first_boost, first_dex_paid)) <= 180s`, freshness `<= 120s`, `Liq >= $20k`, `BuyR >= 55%`, M/F OK \| `SL_25` / `BE_50` |
| **🔥 F1** | `Frenzy 3.4 15m` | `wave2_w3.db` | `10€` | `15m` | `check_frenzy_signal` (`w33_core`): `Veritas OK` + `Age >= 10m` \| `SL_20` + `TRAIL_25` (`+35%`, dd `-25%`), no Moonbag |
| **🎯 F2** | `Frenzy 3.4 NoAge` | `wave2_w4.db` | `10€` | `15m→6h` | `w33_noage`: `Veritas OK`, no `Age >= 10m` requirement \| `SL_20` + `TRAIL_25` + **75%/25% Moonbag** with `mb_trail` (`TRAIL -35%@+200%`) |
| **☄️ F3** | `Frenzy 3.4 MB35` | `wave2_w7.db` | `10€` | `15m→6h` | `w33_core` (`Veritas OK` + `Age >= 10m`) \| `SL_20` + `TRAIL_25` + **75%/25% Moonbag** with `mb_trail` |
| **🧬 F4** | `Frenzy 3.4 NoVer` | `wave2_w8.db` | `10€` | `15m→6h` | `w33_nover`: `Age >= 10m`, **without** Veritas filter \| `SL_20` + `TRAIL_25` + **75%/25% Moonbag** with `mb_trail` |
| **📦 F5** | `Frenzy Raw · Arch` | `wave2_w5.db` | — | — | `active=False` (archived; closes remaining open positions only) |
| **🌙 F6** | `Moonbag 6h · Arch` | `wave2_w6.db` | — | — | `active=False` (archived; closes remaining open positions only) |

#### Frenzy 3.4 Details (`check_frenzy_signal`), Exits, and Protections
* **Shared Frenzy 3.4 base:** `source` in `('pumpfun_grad', 'pumpswap')`, freshness `<= 120s`, `age <= 30m`, `liq >= $15,000`, `vol5 >= $15,000`, `txns5 >= 150`, `avg_trade` in `$30–$120`, `buy_ratio` in `0.55–0.75`, `0 < mc <= $100,000` (missing `mc` rejected), `liq/mc <= 1.0`, `cur_px > prev_px` (at least 2 snapshots), M/F OK, `rugcheck_score <= 15.0` (non-null), no toxic RugCheck flags.
* **Veritas filter (`veritas_ok`):** `top10_clean_pct <= 25.0` and `insider_pct <= 5.0` (both non-null).
* **Live exits & Moonbag:** triggered on DexScreener `px_map` (2s) with **mandatory Jupiter confirmation** (`_confirm_jup_sl_pct`). On `F2`/`F3`/`F4`, if in profit at `TRAIL_25` or `TIME_15M`, `_try_moonbag_75` sells 75%, extends `exit_due_ts` to `entry_ts + 6h`, and manages the remaining 25% with `mb_trail` (arm `+200%`, trailing `-35%`). A transient Jupiter error on the moonbag quote defers it (same trigger, close backoff) for up to `CLOSE_TRANSIENT_MAX_SEC`, then the normal close path takes over.
* **Active protections in `wave2_trader.py`:**
  * **Single-instance lock:** `fcntl.flock(LOCK_EX | LOCK_NB)` on `wave2_trader.lock` (stores PID, never unlinked on exit).
  * **Atomic transactions:** `_wallet_tx` (`BEGIN IMMEDIATE` + rollback on `BaseException`) commits `positions` and `cash_eur` together in `_open_position_atomic`, `_apply_moonbag_75`, and `_commit_position_close` (guarded by `WHERE id=? AND status='OPEN'`).
  * **Resilient quote-failure closes:** `pt.jupiter_quote_ex` separates `"transient"` (429/timeout/5xx, or an HTTP 200 without `outAmount`) from `"no_route"` (only when every Jupiter endpoint reports no route). On `"transient"`, keeps `OPEN` and retries with `5s→30s + jitter` backoff; past `300s` (or `120s` on `no_route` with live pool), verifies DexScreener (`_fetch_dex_token_status`) and closes as `*_DEXFB` (with `FALLBACK_FRICTION`) or `*_RUG` (only after confirmed `no_route` + dead pool).
  * **Circuit Breaker:** `record_circuit_breaker_shadow` logs triggers to `circuit_breaker_events` (`-35€` daily stop, 2 rugs, 3 consecutive losses) in shadow mode without blocking entries.
  * **Confirmation pacing (`_gated_confirm`):** per position, a failed Jupiter confirmation (no route, rug, 429) is retried after 5s doubling up to 60s, and peak (arm/trail) re-confirmations run at most every 10s; exit confirmations that get a quote are never delayed. Each confirmation is one 3s attempt per Jupiter endpoint; after 3 consecutive transient failures new SL/trail confirmations pause for 25s (`_JUP_BREAKER`), while due closes go on.
  * **Restart-safe peaks:** armed BE/trailing/`mb_trail` peaks are stored in `positions.peak_px` and reloaded into `_PEAK_PX` at startup.
  * **Graceful shutdown:** `SIGTERM`/`SIGINT` handlers set `_STOP_EVENT` (stops scans/new entries, flushes `_PENDING_CLOSES`, closes DB connections, releases lock).

---

### 2.3 Alpha, Sn0wiper v3 & Veritas v2 (`alpha_paper_wallet.py`)

* **`W_ALPHA` / `W_ALPHA_BE`:** currently paused (`# W_ALPHA_PAUSED`).
* **Sn0wiper A/B v3** (`sender_username == "sn0wiper"`, non-bonding-curve, `liq >= $6,000`, `mc $5k–$50k`, `0 < imp <= 2.5%`, `dev <= 2.0%`, `18.0 < snow_top10 <= 25.0%`):
  * `W_SNOW_S70_20`: `snow_score >= 70`, `imp <= 2.0%`
  * `W_SNOW_S70_25`: `snow_score >= 70`, `imp <= 2.5%`
  * `W_SNOW_S70_GH25`: `snow_score >= 70`, `imp <= 2.5%`, `grads_1h >= 25`
  * `W_SNOW_T18_GH25`: `grads_1h >= 25`, `imp <= 2.5%`
  * `W_SNOW_T18_CONF`: `grads_1h >= 25`, `imp <= 2.0%`, `entry_vl < 2.0`
  * *Sn0wiper v3 exits:* `SL -25%`; TP1 sells 40% at `1.5x`, TP2 another 30% at `2.0x`, the remaining 30% exits at `2.5x` (a jump straight to `2.0x` sells 70% at once, straight to `2.5x` sells everything); otherwise `TIME_2H` at 2h.
* **Veritas v2** (`sender_username == "veritas"`, no tax, `liq >= $10k`, `mc $20k–$100k`, `0 < imp <= 3.0%`, `ver_top10 <= 25%`, `ver_dev_linked <= 5%`):
  * `W_VERITAS_PTP`: all valid calls; `W_VERITAS_CLEAN`, `W_VERITAS_BE`, `W_VERITAS_FAST`: only when `dex == pumpswap`, `liq < $25k`, `ver_bundler <= 20%`, `ver_dev_linked == 0`.
  * A Veritas call is evaluated once its edit with `ver_top10`/`ver_dev_linked` is stored (at most `VER_META_WAIT_SEC = 60s` after the call); an edit received before `alpha_listener` has saved the call is kept in memory and merged at insert.
* **Time exits without a Jupiter quote** (`TIME_2H`/`TIME_4H`/`TIME_24H`): `0x` on a confirmed dead pool (`no_route` + no DexScreener pair or liq `< $500`), otherwise the quote is retried for up to `TIME_EXIT_GRACE_SEC = 600s`, then the position closes at `last_mult`.

---

## 3. SQLite Database & Cache Architecture

All persistent DBs use `PRAGMA journal_mode=WAL;`. Network I/O (HTTP/WS) and SQLite writes are strictly separated in `collector.py` (`run_rugcheck_t0` and 30-token snapshot batches) and `observe_smart_and_devs.py` (`run_cycle` split into DB and HTTP phases with no open connections across HTTP calls).

| Database / Cache | Main Tables (and Key Indexes) | Writers | Readers (`?mode=ro`) |
| :--- | :--- | :--- | :--- |
| **`memecoins.db`** | `tokens` (`rc_*`, `top10_clean_*`, `insiders_detected`, `insider_pct*`, `dex_paid`, `has_boost`, `curve_duration_sec`, `idx_tokens_active_due`, `idx_tokens_last_seen`, `idx_tokens_first_seen`);<br>`snapshots` (`idx_snap_token_time`, `idx_snap_collected_at`);<br>`market_context`, `smart_wallets`, `smart_signals` (`idx_smart_signals_token`), `dev_profiles`. | • `collector.py`<br>• `market_context_collector.py`<br>• `observe_smart_and_devs.py` | `wave2_trader.py`, `paper_trader.py`, `alpha_paper_wallet.py`, `daily_report.py`, `sys_commands.py`, `bot_watchdog.py`, `read_smart_dev_info.py`, `discover_smart_wallets.py` |
| **`wave2_*.db`** *(15 wallet DBs)* | `state` (`cash_eur`); `positions` (`t1_done`, `jup_rt_spread_pct`, `tok_dec`, `peak_px`, `exit_reason`, etc.; `idx_pos_token`, `idx_pos_status_exit`); `circuit_breaker_events`. | • `wave2_trader.py` (sole writer via `_wallet_tx`) | `wave2_ui.py`, `tick_logger.py`, `daily_report.py`, `sys_commands.py`, `telegram_bot.py`, `paper_trader.py`, `check_milestones.py` |
| **`paper_trades.db`** *(V1)* | `state`, `positions`. | • `paper_trader.py` (standalone V1) | `paper_trader.py` |
| **`wave2_ticks.db`** | `ticks`, `near_miss`, `near_miss_ticks`. | • `tick_logger.py` (`ticks`, `near_miss_ticks`)<br>• `wave2_trader.py`, `alpha_paper_wallet.py` (`near_miss`) | `wave2_trader.py`, `paper_trader.py`, `sys_commands.py` |
| **`wave2_latency.db`** | `latency_logs` (`wallet`, `pos_id`, `side`, `q0_*`, `q3_*`, `slippage_3s_pct`). | • `wave2_trader.py` (`LAT_LOCK`) | `sys_commands.py` (`/lat`) |
| **`alpha_calls.db`** | `calls` (`call_ts`, `sender_username`, `mint`, `entry_*`, `snow_*`, `ver_*`, `m5_mult`..`h24_mult`, `peak_mult`). | • `alpha_listener.py` | `alpha_paper_wallet.py`, `sys_commands.py`, `paper_trader.py` |
| **`alpha_paper.db`** | `positions` (Sn0wiper/Veritas/Alpha, `idx_pos_status`), `meta`. | • `alpha_paper_wallet.py` | `sys_commands.py` (`/alpha`), `check_milestones.py` |
| **`/dev/shm/jup_cache.db`** | `quote_cache`, `quote_metrics` (RAM tmpfs, 6s TTL). | • `paper_trader.py` | `paper_trader.py`, `sys_commands.py` (`/health`) |

---

## 4. Configuration & Environment Variables

* **`.env` files searched by code:** `paper.env`, `.env`, `config.env`, `bot.env`, `jup.env`, `alpha.env` (with `systemctl show wave2-trader.service -p Environment` fallback for Telegram alerts in `collector.py` and `tg_alerts.py`).
* **Credential and chat variable names (keys only):**
  `TG_BOT_TOKEN`, `TG_CHAT_ID`, `JUP_API_KEY`, `HELIUS_API_KEY`, `HELIUS_API_KEY_2`, `TG_API_ID`, `TG_API_HASH`, `TG_STRING_SESSION`, `ALPHA_CHAT_ID`, `SNOW_CHAT_ID`, `VERITAS_CHAT_ID`, `TOP_CALLERS` (`alpha.env`).
* **Operational and strategy parameters:**
  `SOURCE_DB`, `PAPER_DB`, `WAVE2_LOCK_PATH`, `EUR_USD`, `INITIAL_BUDGET_EUR`, `TRADE_SIZE_EUR`, `FIXED_FEE_EUR`, `FALLBACK_FRICTION`, `HOLD_SECONDS`, `POLL_SECONDS`, `COLLECTOR_STALE_SECONDS`, `SOLANA_RPC_URL`, `BOT_ALERT_STATE_FILE`, `MARKET_CONTEXT_MAX_AGE_SEC`.

---

## 5. Quick Maintenance & Debug Commands

```bash
# 1. Python syntax check locally (or via venv on VM)
python3 -m py_compile *.py
# On VM:
cd /home/azureuser/memecoin_bot && /home/azureuser/memecoin_bot/venv/bin/python -m py_compile *.py

# 2. Read-only health check across Wave 3.4 wallet DBs
cd /home/azureuser/memecoin_bot && /home/azureuser/memecoin_bot/venv/bin/python -c '
import glob, sqlite3
for p in sorted(glob.glob("wave2_*.db")):
    if any(x in p for x in ("ticks", "latency")):
        continue
    c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    cash = c.execute("SELECT value FROM state WHERE key=\"cash_eur\"").fetchone()
    op = c.execute("SELECT COUNT(*) FROM positions WHERE status=\"OPEN\"").fetchone()[0]
    cl = c.execute("SELECT COUNT(*), COALESCE(ROUND(SUM(pnl_eur), 2), 0) FROM positions WHERE status=\"CLOSED\"").fetchone()
    print(f"{p}: cash={float(cash[0]):.2f}e | open={op} | closed={cl[0]} (pnl={cl[1]:+.2f}e)")
    c.close()
'

# 3. Milestone threshold check (dry-run, no TG send)
cd /home/azureuser/memecoin_bot && /home/azureuser/memecoin_bot/venv/bin/python check_milestones.py --dry-run

# 4. Restart core services on VM
sudo systemctl restart memecoin-collector paper-tick-logger wave2-trader paper-telegram
```

### Operational Telegram Commands (`paper-telegram.service`)
* **Wallets & Strategy:** `/wallet`, `/open` (with `🌙 Moonbag` filter), `/stats`, `/compare`, `/storico`, `/help`
* **Alpha & Research:** `/alpha [top|N]` (inline tabs: `📡 Feed`, `🏆 Top`, `🎯 Alpha`, `❄️ Snow`, `🟣 Veritas`, `🔄 Aggiorna`), `/coin <mint|symbol>`, `/daily [today|yesterday|YYYY-MM-DD] [grad]`, `/mercato`, `/smart`
* **Diagnostics & System:** `/status`, `/health`, `/disk`, `/lat`, `/logs <collector|wave2|telegram|ticks|market|alpha|wave2scan>`, `/schema <db> [table]`, `/sql <db> SELECT ...`, `/backup`, `/restart`
