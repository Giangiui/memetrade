# ARCHITECTURE.md — Memecoin Bot (V1, Wave 3.4 & Alpha/Sn0wiper/Veritas)

Documentazione tecnica e operativa dell'intero sistema presente in `code/` e `db/`.
Tutte le sezioni riflettono lo stato del codice sorgente, degli schemi SQLite e della cronologia commit verificati in sola lettura (aggiornato a **Wave 3.4**, **Sn0wiper A/B v3** e **Veritas v2**).

## 0. Contesto Operativo, Percorsi di Produzione e Vincoli (Handover AI)

* **Percorsi in produzione (VM Linux):** tutti gli script `.py`, i database `.db` e i file `.env` risiedono direttamente nella root `/home/azureuser/memecoin_bot/` (le cartelle `code/` e `db/` si riferiscono all'archivio/export locale). I backup automatici sono in `/home/azureuser/memecoin_bot/backups/`. Lo storico Wave 2.4 è archiviato in `/home/azureuser/memecoin_bot/archive_wave24/`.
* **Versioning Git:** i commit vengono gestiti sul repository **locale** (`code/`), poi pushati su `origin/main` e riallineati sulla VM.
* **Interprete Python:** usare sempre `/home/azureuser/memecoin_bot/venv/bin/python` (non `python3` di sistema).
* **Vincoli operativi tassativi:**
  * Non modificare la logica delle strategie attive (`wave2_trader.py`, `wallets_config.py`, `alpha_paper_wallet.py`, `paper_trader.py`) senza richiesta esplicita.
  * Il modulo Smart Money & Dev (`observe_smart_and_devs.py`, `read_smart_dev_info.py`, `discover_smart_wallets.py`) opera in **sola osservazione** sugli wallet `ACTIVE` (quando in pausa, `/smart` mostra un banner con l'ultimo aggiornamento).
  * Dare priorità all'ottimizzazione dei crediti RPC/Helius e all'assenza di lock di scrittura su `memecoins.db` (usare `?mode=ro` in lettura ed evitare chiamate HTTP durante transazioni SQLite aperte).
  * Non includere né stampare mai chiavi API, token, sessioni o ID privati dai file `.env`.
* **Debiti tecnici minori noti (non bloccanti):**
  * In `sys_commands.py` la mappa `DB_MAP` include `w1`–`w8`, `b1`–`b5`, `c1`, `k1`, `k2`, `f1`–`f4`, `apaper`, `lat`, `ticks`, `alpha`, `meme`, ma non espone ancora un alias esplicito `b6` per `wave2_b6.db`.

---

## 1. Panoramica e Mappa dei Processi

Il sistema è composto da demoni/script Python eseguiti sotto `systemd` (`BASE_DIR = /home/azureuser/memecoin_bot` in produzione), utility CLI/one-shot e moduli condivisi.

| Script (`code/`) | Ruolo preciso | Frequenza / Ciclo | Dipendenze principali | File / DB letti e scritti |
| :--- | :--- | :--- | :--- | :--- |
| **`collector.py`** (`memecoin-collector.service`) | Raccoglie nuovi token Solana da PumpPortal WebSocket (`subscribeMigration`, con fallback GeckoTerminal PumpSwap su disconnessione), DexScreener (`token-profiles/latest/v1`, `token-boosts/latest/v1`, `token-boosts/top/v1`) e token Smart Money. Registra `has_boost`/`first_boost_utc`, `dex_paid`/`first_dex_paid_utc`, metriche T0 RugCheck (`rc_score_t0`, `rc_checked_at_utc`, `rc_delay_sec`, `top10_clean_t0`, `insider_pct_t0`, `risks_t0`, `curve_duration_sec`), check Ed25519/PDA per `top10_clean_pct` e `insiders_detected`/`insider_pct`. Calcola `real_holder_count` via Helius (`HELIUS_API_KEY_2`/`HELIUS_API_KEY`, 1 pagina, max 1/ciclo, checkpoint `0, 180s, 3600s`) con alert TG (cooldown 6h). Separa I/O HTTP da `executemany` + `commit`. | Loop ogni **20s** (`LOOP_INTERVAL = 20`) + thread daemon WS continuo. Intervalli snapshot adattivi (`get_next_interval_sec`). | `requests`, `websocket-client`, `tg_alerts`, `sqlite3`, `threading`, `queue` | **Scrive:** `memecoins.db` (`tokens`, `snapshots` + indice `idx_snap_collected_at`). **Legge:** `paper.env`, `.env`, `config.env`, `bot.env` o `systemctl show` per alert TG. |
| **`wave2_trader.py`** (`wave2-trader.service`) | Motore di paper trading **Wave 3.4** multi-wallet (`B1`–`B6`, `C1`, `K1`–`K2`, `F1`–`F4` attivi + `F5`–`F6` archiviati). Valuta segnali Breakout, Confirm `+3m` (`_PENDING_CONFIRM`), Boost (`K1`/`K2`) e Frenzy 3.4; esegue round-trip Jupiter anti-honeypot (`use_cache=False`), lettura decimali token via RPC `getTokenSupply` (`entry_px_jup`), aperture atomiche, stop/trailing/break-even live con conferma Jupiter (`_confirm_jup_sl_pct`), Moonbag `75%/25%` fino a `6h`, retry/fallback chiusure, registrazione `near_miss`, circuit breaker shadow e gestione `SIGTERM`/`SIGINT`. | Loop principale **2s** (`POLL_SECONDS = 2.0`), scan segnali **2s** (`SIGNAL_INTERVAL = 2.0`), check live DexScreener **2s** (`DEX_PRICE_INTERVAL = 2.0`), check VM **5m** (`VM_CHECK_INTERVAL = 300s`). | `paper_trader`, `wallets_config`, `tg_alerts`, `fcntl`, `urllib.request`, `sqlite3` | **Legge:** `memecoins.db` (RO), `wave2_ticks.db` (RO per stats chiusura), DB wallet. **Scrive:** `wave2_*.db` (tutti i wallet), `wave2_latency.db`, `wave2_trader.lock`, `wave2_trader.log`. |
| **`paper_trader.py`** | Motore storico **V1 (N1T base)** + libreria condivisa per quote Jupiter (`jupiter_quote`, `jupiter_quote_ex` con classificazione errori `transient`/`no_route` e cache `/dev/shm/jup_cache.db`), `detect_schema`, `check_n1_signal`, invio/modifica messaggi Telegram con retry/backoff (`send_telegram`, `edit_telegram_message`), `/coin`, `/mercato`, `/help`, `/backup` (`run_backup_task`), e dispatcher comandi/callback Telegram (`poll_telegram_commands`, incluso `/alpha` e `send_open`). | Standalone: loop **15s** (`POLL_SECONDS = 15`). Come libreria: importato da `telegram_bot.py`, `wave2_trader.py`, `alpha_listener.py`, `alpha_paper_wallet.py`. | `read_smart_dev_info`, `wave2_ui`, `daily_report`, `sys_commands`, `wallets_config`, `urllib`, `sqlite3` | **Legge:** `memecoins.db` (RO), `paper_trades.db`, DB wallet, `wave2_ticks.db`, `alpha_calls.db`. **Scrive:** `paper_trades.db` (standalone), `/dev/shm/jup_cache.db`, zip in `backups/`. |
| **`alpha_listener.py`** (`alpha-listener.service`) | Client userbot Telethon che ascolta `ALPHA_CHAT_ID`, `SNOW_CHAT_ID` (Sn0wiper, con `parse_snowiper_meta`) e `VERITAS_CHAT_ID` (Veritas rich metadata), deduplica su finestra 6h, attende `3s` (`LATENCY_DELAY_SEC`), interroga in parallelo Jupiter (~20€ / `21.6` USDC), DexScreener e RugCheck, traccia moltiplicatori fino a 24h e invia alert su `TOP_CALLERS` e milestone (`2x`, `3x`, `5x`, `10x`). | Event-driven su `events.NewMessage` + task asincrono `tracker_loop` ogni **60s**. | `telethon`, `paper_trader` (`jupiter_quote`, `send_telegram`), `asyncio`, `sqlite3` | **Legge:** `alpha.env`. **Scrive:** `alpha_calls.db` (`calls`). |
| **`alpha_paper_wallet.py`** | Motore di paper trading dedicato alle call in `alpha_calls.db`: gestisce i wallet **Sn0wiper A/B v3** (`W_SNOW_S70_20`, `S70_25`, `S70_GH25`, `T18_GH25`, `T18_CONF` + archiviati), **Veritas v2** (`W_VERITAS_PTP`, `CLEAN`, `BE`, `FAST` + archiviati) e `W_ALPHA`/`W_ALPHA_BE` (in pausa). Calcola `grads_1h`, `jup_rt_spread_pct`, `entry_vl`, registra `alpha_near_miss` e gestisce TP parziali/BE/SL/time exit via Jupiter (`10€`/trade). | Loop continuo ogni **15s** (`poll_new_calls` + `check_open_positions` + fast-poll sui wallet vicini a TP/BE). | `paper_trader`, `sqlite3`, `urllib.request` | **Legge:** `alpha_calls.db` (RO), `memecoins.db` (RO), `wave2_ticks.db` (RO). **Scrive:** `alpha_paper.db` (`positions`, `meta`, `alpha_near_miss`). |
| **`tick_logger.py`** (`paper-tick-logger.service`) | Registra tick ad alta frequenza (ogni 30s) su DexScreener (chunk da 25 token, retry/timeout 15s, filtro outlier `_is_price_outlier`) per tutte le posizioni `OPEN` di Wave 3.4 e per i `near_miss` recenti. | Loop ogni **30s** (`INTERVAL_SEC = 30.0`). | `wallets_config` (`PAPER_DBS`), `tg_alerts`, `urllib.request`, `sqlite3` | **Legge:** DB wallet `wave2_*.db` (RO). **Scrive:** `wave2_ticks.db` (`ticks`, `near_miss`, `near_miss_ticks`). |
| **`telegram_bot.py`** (`paper-telegram.service`) | Servizio dedicato al long-polling Telegram (`poll_timeout=20`), instradato verso `paper_trader.poll_telegram_commands()`. | Loop continuo con long-polling **20s** (sleep 2s su errore/DB assente). | `paper_trader`, `sqlite3` | **Legge:** `wave2_w1.db` (RO come `pconn`), `memecoins.db`. |
| **`observe_smart_and_devs.py`** (`smart-observe.service` / `.timer`) | Osserva in sola lettura operativa le ultime 25 tx `SWAP` degli `smart_wallets` `ACTIVE` via Helius (con failover tra chiavi) e mappa i deployer via RPC standard; separa le fasi HTTP dalla apertura/commit su DB. | Esecuzione **one-shot** (`run_cycle()`), tipicamente via timer ogni 10m. | `requests`, `sqlite3` | **Legge:** `.env`, `memecoins.db`. **Scrive:** `memecoins.db` (`smart_signals`, `dev_profiles`). |
| **`discover_smart_wallets.py`** | Utility CLI on-demand per individuare candidati smart wallet sui top runner in `memecoins.db`. | Manuale **on-demand** (`argparse`). | `observe_smart_and_devs`, `urllib.request`, `sqlite3` | **Legge:** `.env`, `memecoins.db` (RO). |
| **`market_context_collector.py`** (`market-context.service`) | Raccoglie prezzo e variazioni `15m`/`1h`/`24h` di `BTCUSDT` e `SOLUSDT` (`data-api.binance.vision`) e Fear & Greed Index (`api.alternative.me/fng/`). | Esecuzione **one-shot** (`main()`). | `urllib.request`, `sqlite3` | **Scrive:** `memecoins.db` (`market_context`). |
| **`bot_watchdog.py`** | Controlla stato `systemd` dei 4 servizi core (`memecoin-collector`, `wave2-trader`, `paper-telegram`, `paper-tick-logger`), freschezza snapshot in `memecoins.db` (`<= 300s`) e disco (`< 85%`). | Esecuzione **one-shot** (cron/timer esterno). | `tg_alerts`, `subprocess`, `shutil`, `sqlite3` | **Legge:** `memecoins.db` (RO), stato `systemd`. **Scrive:** `/tmp/bot_alert_state.json`. |
| **`check_milestones.py`** | Controlla le soglie di campioni chiusi (`TARGETS`: `W_VERITAS_CLEAN`, `W_SNOW_*`, `B2`–`B6`, `C1`, `K1`–`K2`, `F3`) e invia alert Telegram una tantum per soglia raggiunta (`--dry-run`, `--test-tg`). | Esecuzione **one-shot** / on-demand (o importato da UI). | `tg_alerts`, `sqlite3`, `urllib` | **Legge:** `alpha_paper.db` (RO), DB wallet `wave2_*.db` (RO). **Scrive:** `milestone_state.json`. |
| **`wallets_config.py`** | Configurazione centralizzata dei **15 wallet Wave 3.4** (`B1`–`B6`, `C1`, `K1`–`K2`, `F1`–`F4` attivi + `F5`–`F6` archiviati) con DB, `tick_offset`, parametri `be_arm`/`be_floor`/`be_tag`, `size_mode`, `boost_mode`, `frenzy_mode`, `use_trail`, `moonbag`, `mb_trail`. Espone `WALLETS`, `WALLET_DB_NAMES`, `PAPER_DBS`. | Importato a runtime. | `os` | Nessuno. |
| **`wave2_ui.py`** | Render HTML Telegram per **Wave 3.4**: `/wallet` (raggruppato per `BREAKOUT`, `CONFIRM`, `BOOST`, `FRENZY`, `ARCHIVIO`), `/open` (con filtro `🌙 Moonbag`), `/stats` (globali o per giorno), `/storico` paginato e `/compare` A/B. | On-demand via `telegram_bot.py` / `wave2_trader.py`. | `wallets_config`, `urllib.request`, `sqlite3` | **Legge:** DB wallet `wave2_*.db` (RO), DexScreener API. |
| **`sys_commands.py`** | Comandi diagnostici e viste Alpha: `/disk`, `/status`, `/health`, `/logs`, `/schema`, `/sql` (sola lettura con `query_only`), `/lat`, e layout unificato C2 `/alpha` (`group`, `top`, `trades`, `snow` v3 con `VL&lt;2` escapato, `veritas` v2, blocco *"Dall'ultima apertura"* via `tg_last_seen.json`). | On-demand via `paper_trader.poll_telegram_commands`. | `subprocess`, `shutil`, `glob`, `sqlite3` | **Legge:** tutti i `.db` (RO), `/dev/shm/jup_cache.db`, log locali / `journalctl`. **Scrive:** `tg_last_seen.json`. |
| **`daily_report.py`** | Report `/daily [data] [grad]` con statistiche top/flop e copertura su `memecoins.db` e wallet Wave 3.4. | On-demand via `paper_trader.poll_telegram_commands`. | `wallets_config`, `sqlite3`, `statistics`, `zoneinfo` | **Legge:** `memecoins.db` (RO), DB wallet `wave2_*.db` (RO). |
| **`read_smart_dev_info.py`** | Helper in sola lettura su `smart_signals`, `smart_wallets`, `dev_profiles` e `snapshots` per `/coin` e `/smart` (incluso banner stato pausa). | On-demand via `paper_trader.py`. | `sqlite3` | **Legge:** `memecoins.db` (RO). |
| **`tg_alerts.py`** | Sistema centralizzato di alerting Telegram con cooldown per chiave e notifiche recovery (`send_alert`, `clear_alert`). | Importato da `bot_watchdog.py`, `collector.py`, `tick_logger.py`, `wave2_trader.py`, `check_milestones.py`. | `requests`, `subprocess`, `json` | **Legge:** `paper.env`, `.env`, `config.env`, `bot.env` o `systemctl show`. **Scrive:** `/tmp/bot_alert_state.json`. |

---

## 2. Dettaglio Strategie e Logiche dei Wallet

### 2.1 Strategia V1 (`paper_trader.py`)

* **Segnale N1T (`check_n1_signal`):** serie delle ultime 4h con `len(series) >= 4`, freshness `<= 180s`, `liq >= $3,000`, `vol5 >= $500`, `txns5 >= 5`, `avg_trade >= $40.0`, `buy_ratio >= 0.65`, breakout `last["px"] > prev_max * 1.01`.
* **Quote, fee e uscita:** hold fisso `1800s` (30m), `INITIAL_BUDGET_EUR = 150.0€`, `TRADE_SIZE_EUR = 20.0€`, `FIXED_FEE_EUR = 0.30€`, `FALLBACK_FRICTION = 0.06` (6%), `EUR_USD = 1.08`. All'uscita tenta `jupiter_quote`; se fallisce e `liq < $500` o `px <= entry_px * 0.05` chiude `JUPITER_RUG` a `0€`, altrimenti applica fallback simulato su snapshot.

---

### 2.2 Strategia Wave 3.4 (`wave2_trader.py` e `wallets_config.py`)

Tutti i wallet partono con `START_CAPITAL = 1000.0€`, usano quote Jupiter reali (`use_cache=False`) con filtro round-trip anti-honeypot (`MAX_ROUNDTRIP_LOSS = 0.18`), calcolano `entry_px_jup` interrogando i decimali reali del mint via RPC `getTokenSupply` (fallback 6 decimali) e registrano controlli asincroni di latenza (+3s) in `wave2_latency.db`.

#### Tabella Riassuntiva Wallet Wave 3.4

| Wallet | Categoria / Nome | DB | Size | Hold | Regole Specifiche Ingresso / Uscita |
| :--- | :--- | :--- | :---: | :---: | :--- |
| **💎 B1** | `Breakout Core 30m` | `wave2_w1.db` | `10€` | `30m` | `N1` + `Liq $25k–$60k` + `AvgTx <= $300` + `Age <= 8.5m` + M/F OK \| `SL_25` / `BE_50` (`+50%→+5%`) |
| **🛡️ B2** | `Breakout Clean 30m` | `wave2_w2.db` | `10€` | `30m` | Come `B1` + `Clean` (`Vol5/Liq >= 1.0`, `BuyR <= 85%`) \| `SL_25` / `BE_50` |
| **⚡ B3** | `Breakout BE35 30m` | `wave2_b3.db` | `10€` | `30m` | Come `B2` (`Clean`) \| `SL_25` / **`BE_35`** (`+35%→+10%`) |
| **🌌 B4** | `Core No-AM` | `wave2_b4.db` | `10€` | `30m` | Come `B1` + filtro fascia oraria **No-AM** (esclude `06:00–11:59` `Europe/Rome`) \| `SL_25` / `BE_50` |
| **🦉 B5** | `Clean No-AM` | `wave2_b5.db` | `10€` | `30m` | Come `B2` (`Clean`) + **No-AM** (`06:00–11:59` esclusa) \| `SL_25` / `BE_50` |
| **⚖️ B6** | `Clean VarSize` | `wave2_b6.db` | `5/10/15€` | `30m` | Come `B2` (`Clean`), size `am_vl`: `5€` in `06–12` IT, `15€` se `Vol5/Liq >= 2.0`, altrimenti `10€` \| `SL_25` / `BE_50` |
| **🔎 C1** | `Breakout Conf +3m` | `wave2_c1.db` | `10€` | `30m` | Accodato da `Clean` (`_PENDING_CONFIRM`), entra tra `180s` e `240s` dopo se `px >= +5%` su `px0`, `Liq >= $25k`, `BuyR 60–85%` \| `SL_25` / `BE_50` |
| **🚀 K1** | `Boost Young` | `wave2_k1.db` | `10€` | `30m` | `has_boost`, `0 <= (now - first_boost) <= 120s`, freshness `<= 120s`, `Age <= 15m`, `Liq >= $20k`, `BuyR >= 55%`, M/F OK \| `SL_25` / `BE_50` |
| **💥 K2** | `Combo DP+Boost` | `wave2_k2.db` | `10€` | `30m` | `has_boost` + `dex_paid`, `0 <= (now - max(first_boost, first_dex_paid)) <= 180s`, freshness `<= 120s`, `Liq >= $20k`, `BuyR >= 55%`, M/F OK \| `SL_25` / `BE_50` |
| **🔥 F1** | `Frenzy 3.4 15m` | `wave2_w3.db` | `10€` | `15m` | `check_frenzy_signal` (`w33_core`): `Veritas OK` + `Age >= 10m` \| `SL_20` + `TRAIL_25` (`+35%`, dd `-25%`), no Moonbag |
| **🎯 F2** | `Frenzy 3.4 NoAge` | `wave2_w4.db` | `10€` | `15m→6h` | `w33_noage`: `Veritas OK`, nessun vincolo `Age >= 10m` \| `SL_20` + `TRAIL_25` + **Moonbag 75%/25%** con `mb_trail` (`TRAIL -35%@+200%`) |
| **☄️ F3** | `Frenzy 3.4 MB35` | `wave2_w7.db` | `10€` | `15m→6h` | `w33_core` (`Veritas OK` + `Age >= 10m`) \| `SL_20` + `TRAIL_25` + **Moonbag 75%/25%** con `mb_trail` |
| **🧬 F4** | `Frenzy 3.4 NoVer` | `wave2_w8.db` | `10€` | `15m→6h` | `w33_nover`: `Age >= 10m`, **senza** filtro Veritas \| `SL_20` + `TRAIL_25` + **Moonbag 75%/25%** con `mb_trail` |
| **📦 F5** | `Frenzy Raw · Arch` | `wave2_w5.db` | — | — | `active=False` (archiviato; chiude solo eventuali posizioni residue) |
| **🌙 F6** | `Moonbag 6h · Arch` | `wave2_w6.db` | — | — | `active=False` (archiviato; chiude solo eventuali posizioni residue) |

#### Dettagli Chiave di Frenzy 3.4 (`check_frenzy_signal`) e Uscite
* **Base comune Frenzy 3.4:** `source` in `('pumpfun_grad', 'pumpswap')`, freshness `<= 120s`, `age <= 30m`, `liq >= $15,000`, `vol5 >= $15,000`, `txns5 >= 150`, `avg_trade` in `$30–$120`, `buy_ratio` in `0.55–0.75`, `mc <= $100,000`, `liq/mc <= 1.0`, `cur_px > prev_px`, M/F OK, `rugcheck_score <= 15.0` (e presente), assenza flag RugCheck tossici.
* **Filtro Veritas (`veritas_ok`):** `top10_clean_pct <= 25.0` e `insider_pct <= 5.0` (entrambi non `None`).
* **Uscite Live & Moonbag:** trigger su `px_map` DexScreener (2s) con **conferma obbligatoria Jupiter** (`_confirm_jup_sl_pct`). Su `F2`/`F3`/`F4` in profitto a `TRAIL_25` o `TIME_15M`, `_try_moonbag_75` vende il 75%, estende `exit_due_ts` a `entry_ts + 6h`, e il 25% residuo segue `mb_trail` (arm `+200%`, trailing `-35%`).
* **Protezioni attive in `wave2_trader.py`:**
  * **Lock istanza singola:** `fcntl.flock(LOCK_EX | LOCK_NB)` su `wave2_trader.lock` (con PID, nessun unlink al rilascio).
  * **Transazioni atomiche:** `_wallet_tx` (`BEGIN IMMEDIATE` + rollback su `BaseException`) accorpa stato `positions` e `cash_eur` in un solo commit per `_open_position_atomic`, `_apply_moonbag_75` e `_commit_position_close` (con guardia `WHERE id=? AND status='OPEN'`).
  * **Chiusure resilienti su errori Jupiter:** `pt.jupiter_quote_ex` distingue `"transient"` (429/timeout/5xx) da `"no_route"`. Su `"transient"` mantiene `OPEN` e ritenta con backoff `5s→30s + jitter`; oltre `300s` (o `120s` su `no_route` con pool viva) verifica DexScreener (`_fetch_dex_token_status`) e chiude `*_DEXFB` (con `FALLBACK_FRICTION`) o `*_RUG` (solo dopo conferma `no_route` + pool morta).
  * **Circuit Breaker:** `record_circuit_breaker_shadow` registra gli eventi in `circuit_breaker_events` (daily loss `-35€`, 2 rug, 3 loss) in modalità shadow senza bloccare gli ingressi.
  * **Arresto pulito:** handler `SIGTERM`/`SIGINT` con `_STOP_EVENT` (interrompe scansioni/aperture, fa flush di `_PENDING_CLOSES`, chiude DB e rilascia il lock).

---

### 2.3 Alpha, Sn0wiper v3 & Veritas v2 (`alpha_paper_wallet.py`)

* **`W_ALPHA` / `W_ALPHA_BE`:** attualmente in pausa (`# W_ALPHA_PAUSED`).
* **Sn0wiper A/B v3** (call `sender_username == "sn0wiper"`, non bonding curve, `liq >= $6,000`, `mc $5k–$50k`, `0 < imp <= 2.5%`, `dev <= 2.0%`, `18.0 < snow_top10 <= 25.0%`):
  * `W_SNOW_S70_20`: `snow_score >= 70`, `imp <= 2.0%`
  * `W_SNOW_S70_25`: `snow_score >= 70`, `imp <= 2.5%`
  * `W_SNOW_S70_GH25`: `snow_score >= 70`, `imp <= 2.5%`, `grads_1h >= 25`
  * `W_SNOW_T18_GH25`: `grads_1h >= 25`, `imp <= 2.5%`
  * `W_SNOW_T18_CONF`: `grads_1h >= 25`, `imp <= 2.0%`, `entry_vl < 2.0`
  * *Uscita Sn0wiper v3:* `SL -25%`, TP1 50% a `2.5x`, TP2 a `2.5x` (o `TIME_2H` a 2h).
* **Veritas v2** (call `sender_username == "veritas"`, no tax, `liq >= $10k`, `mc $20k–$100k`, `0 < imp <= 3.0%`, `ver_top10 <= 25%`, `ver_dev_linked <= 5%`):
  * `W_VERITAS_PTP`: tutte le call valide; `W_VERITAS_CLEAN`, `W_VERITAS_BE`, `W_VERITAS_FAST`: solo se `dex == pumpswap`, `liq < $25k`, `ver_bundler <= 20%`, `ver_dev_linked == 0`.

---

## 3. Architettura Database SQLite e Cache

Tutti i DB persistenti usano `PRAGMA journal_mode=WAL;`. La separazione tra I/O di rete (HTTP/WS) e scritture SQLite è applicata in `collector.py` (`run_rugcheck_t0` e batch da 30 token nel ciclo snapshot) e in `observe_smart_and_devs.py` (`run_cycle` diviso in fasi DB e fasi HTTP senza connessioni aperte).

| Database / Cache | Tabelle principali (e indici chiave) | Writers | Readers (`?mode=ro`) |
| :--- | :--- | :--- | :--- |
| **`memecoins.db`** | `tokens` (`rc_*`, `top10_clean_*`, `insiders_detected`, `insider_pct*`, `dex_paid`, `has_boost`, `curve_duration_sec`, `idx_tokens_active_due`);<br>`snapshots` (`idx_snap_token_time`, `idx_snap_collected_at`);<br>`market_context`, `smart_wallets`, `smart_signals`, `dev_profiles`. | • `collector.py`<br>• `market_context_collector.py`<br>• `observe_smart_and_devs.py` | `wave2_trader.py`, `paper_trader.py`, `alpha_paper_wallet.py`, `daily_report.py`, `sys_commands.py`, `bot_watchdog.py`, `read_smart_dev_info.py`, `discover_smart_wallets.py` |
| **`wave2_*.db`** *(15 DB wallet)* | `state` (`cash_eur`); `positions` (`t1_done`, `jup_rt_spread_pct`, `exit_reason`, ecc.); `circuit_breaker_events`. | • `wave2_trader.py` (unico writer via `_wallet_tx`) | `wave2_ui.py`, `tick_logger.py`, `daily_report.py`, `sys_commands.py`, `telegram_bot.py`, `paper_trader.py`, `check_milestones.py` |
| **`paper_trades.db`** *(V1)* | `state`, `positions`. | • `paper_trader.py` (standalone V1) | `paper_trader.py` |
| **`wave2_ticks.db`** | `ticks`, `near_miss`, `near_miss_ticks`. | • `tick_logger.py` (`ticks`, `near_miss_ticks`)<br>• `wave2_trader.py` (`near_miss`) | `wave2_trader.py`, `paper_trader.py`, `alpha_paper_wallet.py`, `sys_commands.py` |
| **`wave2_latency.db`** | `latency_logs` (`wallet`, `pos_id`, `side`, `q0_*`, `q3_*`, `slippage_3s_pct`). | • `wave2_trader.py` (`LAT_LOCK`) | `sys_commands.py` (`/lat`) |
| **`alpha_calls.db`** | `calls` (`call_ts`, `sender_username`, `mint`, `entry_*`, `snow_*`, `ver_*`, `m5_mult`..`h24_mult`, `peak_mult`). | • `alpha_listener.py` | `alpha_paper_wallet.py`, `sys_commands.py`, `paper_trader.py` |
| **`alpha_paper.db`** | `positions` (Sn0wiper/Veritas/Alpha), `meta`, `alpha_near_miss`. | • `alpha_paper_wallet.py` | `sys_commands.py` (`/alpha`), `check_milestones.py` |
| **`/dev/shm/jup_cache.db`** | `quote_cache`, `quote_metrics` (RAM tmpfs, TTL 6s). | • `paper_trader.py` | `paper_trader.py`, `sys_commands.py` (`/health`) |

---

## 4. Configurazione e Variabili d'Ambiente

* **File `.env` cercati dal codice:** `paper.env`, `.env`, `config.env`, `bot.env`, `jup.env`, `alpha.env` (con fallback `systemctl show wave2-trader.service -p Environment` per alert Telegram in `collector.py` e `tg_alerts.py`).
* **Variabili di credenziali e chat (solo nomi chiave):**
  `TG_BOT_TOKEN`, `TG_CHAT_ID`, `JUP_API_KEY`, `HELIUS_API_KEY`, `HELIUS_API_KEY_2`, `TG_API_ID`, `TG_API_HASH`, `TG_STRING_SESSION`, `ALPHA_CHAT_ID`, `SNOW_CHAT_ID`, `VERITAS_CHAT_ID`.
* **Variabili operative e parametri:**
  `SOURCE_DB`, `PAPER_DB`, `WAVE2_LOCK_PATH`, `EUR_USD`, `INITIAL_BUDGET_EUR`, `TRADE_SIZE_EUR`, `FIXED_FEE_EUR`, `FALLBACK_FRICTION`, `HOLD_SECONDS`, `POLL_SECONDS`, `COLLECTOR_STALE_SECONDS`.

---

## 5. Comandi Rapidi di Manutenzione e Debug

```bash
# 1. Controllo sintassi Python sulla copia locale (o via venv sulla VM)
python3 -m py_compile *.py
# Sulla VM:
cd /home/azureuser/memecoin_bot && /home/azureuser/memecoin_bot/venv/bin/python -m py_compile *.py

# 2. Verifica rapida DB wallet Wave 3.4 in sola lettura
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

# 3. Controllo target milestone (dry-run senza inviare TG)
cd /home/azureuser/memecoin_bot && /home/azureuser/memecoin_bot/venv/bin/python check_milestones.py --dry-run

# 4. Riavvio servizi core sulla VM
sudo systemctl restart memecoin-collector paper-tick-logger wave2-trader paper-telegram
```

### Comandi Telegram operativi (`paper-telegram.service`)
* **Wallet & Strategia:** `/wallet`, `/open` (con filtro `🌙 Moonbag`), `/stats`, `/compare`, `/storico`, `/help`
* **Alpha & Ricerca:** `/alpha [top|N]` (tab inline: `📡 Feed`, `🏆 Top`, `🎯 Alpha`, `❄️ Snow`, `🟣 Veritas`, `🔄 Aggiorna`), `/coin <mint|simbolo>`, `/daily [data] [grad]`, `/mercato`, `/smart`
* **Diagnostica & Sistema:** `/status`, `/health`, `/disk`, `/lat`, `/logs <collector|wave2|telegram|ticks|market|alpha|wave2scan>`, `/schema <db> [tabella]`, `/sql <db> SELECT ...`, `/backup`, `/restart`
