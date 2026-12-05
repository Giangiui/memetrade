# ARCHITECTURE.md — Memecoin Bot (V1 & Wave 2.3)

Documentazione tecnica e operativa dell'intero sistema presente in `code/` e `db/`.
Tutte le sezioni riflettono esattamente lo stato del codice sorgente e degli schemi SQLite verificati in sola lettura.

## 0. Contesto Operativo, Percorsi di Produzione e Vincoli (Handover AI)

* **Percorsi in produzione (VM Linux):** tutti gli script `.py`, i database `.db` e i file `.env` risiedono direttamente nella root `/home/azureuser/memecoin_bot/` (le cartelle `code/` e `db/` si riferiscono solo all'eventuale pacchetto di export/archivio). I backup automatici sono in `/home/azureuser/memecoin_bot/backups/`.
* **Interprete Python:** usare sempre `/home/azureuser/memecoin_bot/venv/bin/python` (non `python3` di sistema).
* **Vincoli operativi tassativi:**
  * Non modificare o interferire con la logica delle strategie `W1–W6` (`wave2_trader.py`, `paper_trader.py`) senza richiesta esplicita.
  * Il modulo Smart Money & Dev (`observe_smart_and_devs.py`, `read_smart_dev_info.py`) opera in **sola osservazione** sugli 11 wallet attivi (al momento non si aggiungono nuovi wallet).
  * Dare priorità all'ottimizzazione dei crediti RPC/Helius e all'assenza di lock su `memecoins.db` (usare `mode=ro` in lettura ed evitare query in loop per segnale o chiamate HTTP a connessione DB aperta).
  * Non includere né stampare mai segreti da `.env`, `paper.env`, `jup.env`, `alpha.env`.
* **Debiti tecnici minori già noti (non bloccanti):**
  * In `wave2_ui.py` una stringa descrittiva di `W4` riporta ancora `$25k / $100`, mentre il filtro effettivo in `wave2_trader.py` è `$38k / $200`.
  * In `sys_commands.py` la mappa `DB_MAP` espone `w1`–`w5` (manca `w6`).

---

## 1. Panoramica e Mappa dei Processi

Il sistema è composto da demoni/script Python eseguiti sotto `systemd` (con `BASE_DIR = /home/azureuser/memecoin_bot` in produzione) e da moduli di supporto importati dai servizi principali.

| Script (`code/`) | Ruolo preciso | Frequenza / Ciclo | Dipendenze principali | File / DB letti e scritti |
| :--- | :--- | :--- | :--- | :--- |
| **`collector.py`** (`memecoin-collector.service`) | Raccoglie nuovi token Solana da PumpPortal WebSocket (`subscribeMigration`, con fallback automatico su GeckoTerminal PumpSwap dopo 60s di disconnessione) e da DexScreener (`token-profiles/latest/v1`). Aggiorna flag `has_boost`/`boost_total_amount`, esegue controlli RugCheck T0 (max 10/ciclo), conta gli holder via Helius RPC ai checkpoint (T0, 1h, 6h, 24h, 72h; max 8/ciclo, max 5 pagine/token) e salva snapshot periodici di prezzo/liquidità/volume/txns fino a 168h (7 giorni). Chiude i token `dead`, `stagnant` o `completed`. | Loop ogni **60s** (`LOOP_INTERVAL = 60`), più thread daemon WebSocket continuo su `wss://pumpportal.fun/api/data`. Intervalli snapshot adattivi: 60s (<15m), 5m (<2h), 15m (<12h), 30m (<48h), 1h (>48h). | `requests`, `websocket-client`, `tg_alerts`, `sqlite3`, `threading`, `queue` | **Scrive:** `memecoins.db` (`tokens`, `snapshots`). **Legge:** file env (`paper.env`, `.env`, `config.env`, `bot.env`) o `systemctl show` per alert TG. |
| **`wave2_trader.py`** (`wave2-trader.service`) | Motore di paper trading **Wave 2.3** multi-wallet (`W1`–`W6`). Valuta i segnali dai dati raccolti in `memecoins.db`, esegue round-trip check anti-honeypot e quote reali via Jupiter, gestisce aperture atomiche, scaling out live (`W2`), stop loss live (`W6`), chiusure a scadenza con retry/fallback DexScreener, circuit breaker in modalità shadow, controllo risorse VM e recap giornaliero a mezzanotte (`Europe/Rome`). | Loop principale ogni **3s** (`POLL_SECONDS = 3.0`); scansione nuovi segnali ogni **5s** (`SIGNAL_INTERVAL`); check prezzi live DexScreener per scaling W2 e SL W6 ogni **10s** (`DEX_PRICE_INTERVAL`); check risorse VM ogni **5m** (`VM_CHECK_INTERVAL = 300s`); log riepilogativo `[WAVE2_SCAN]` ogni **15m** (900s). | `paper_trader` (quote Jupiter, `check_n1_signal`, `send_telegram`, `parse_ts`), `wallets_config`, `wave2_ui`, `tg_alerts`, `fcntl`, `urllib.request`, `sqlite3` | **Legge:** `memecoins.db` (RO), `wave2_w1..w6.db`. **Scrive:** `wave2_w1..w6.db`, `wave2_latency.db`, `wave2_trader.lock`, `wave2_trader.log`. Usa `/dev/shm/jup_cache.db` (metriche/cache Jupiter). |
| **`paper_trader.py`** | Motore storico **V1 (N1T base)** + libreria condivisa per quote Jupiter (con cache su `/dev/shm/jup_cache.db`), rilevamento schema `memecoins.db`, segnale `check_n1_signal`, invio/modifica messaggi Telegram, backup DB/codice (`run_backup_task`), scheda `/coin` e parser comandi Telegram (`poll_telegram_commands`). | Se eseguito come standalone (`main()`): loop ogni **15s** (`POLL_SECONDS = 15`). Come modulo: importato continuamente da `telegram_bot.py`, `wave2_trader.py`, `alpha_listener.py`. | `read_smart_dev_info`, `wave2_ui`, `daily_report`, `sys_commands`, `urllib`, `sqlite3`, `zoneinfo` | **Legge:** `memecoins.db` (RO), `paper_trades.db`, `wave2_w1..w6.db`, `wave2_ticks.db`, `alpha_calls.db`. **Scrive:** `paper_trades.db` (in standalone), `/dev/shm/jup_cache.db`, archivi backup. |
| **`telegram_bot.py`** (`paper-telegram.service`) | Servizio dedicato al long-polling dei comandi e delle callback inline Telegram. Delega il parsing e la generazione delle risposte a `paper_trader.poll_telegram_commands`. | Loop continuo con long-polling Telegram di **20s** (`poll_timeout=20`); sleep 2s su errore o DB assente. | `paper_trader`, `sqlite3` | **Legge:** `wave2_w1.db` (RO, passato come `pconn`), `memecoins.db` (via `detect_schema` e comandi). |
| **`tick_logger.py`** (`paper-tick-logger.service`) | Registra serie temporali ad alta frequenza (tick ogni 30s) per tutte le posizioni attualmente `OPEN` nei wallet `W1`–`W6`, interrogando l'API batch di DexScreener (chunk da 25 token). | Loop ogni **30s** (`INTERVAL_SEC = 30.0`). | `wallets_config` (`PAPER_DBS`), `tg_alerts`, `urllib.request`, `sqlite3` | **Legge:** `wave2_w1..w6.db` (RO). **Scrive:** `wave2_ticks.db` (`ticks`). |
| **`alpha_listener.py`** (`alpha-listener.service`) | Client userbot Telethon che ascolta una chat Telegram specifica (`ALPHA_CHAT_ID`), estrae mint Solana dai messaggi (finestra dedup 6h), attende 3s (`LATENCY_DELAY_SEC`) poi interroga in parallelo Jupiter (quote su ~20€ / `21.6` USDC), DexScreener e RugCheck. Traccia i moltiplicatori fino a 24h (`5m`, `15m`, `30m`, `60m`, `2h`, `4h`, `12h`, `24h`) e invia alert Telegram sulle call dei `TOP_CALLERS` e sui milestone (`2x`, `3x`, `5x`, `10x`). | Event-driven su `events.NewMessage` + task asincrono `tracker_loop` ogni **60s** (con gap dinamici per età call: 55s <65m, 290s <365m, 890s oltre). | `telethon`, `paper_trader` (`jupiter_quote`, `send_telegram`), `asyncio`, `sqlite3` | **Legge:** `alpha.env`. **Scrive:** `alpha_calls.db` (`calls`). |
| **`observe_smart_and_devs.py`** (`smart-observe.service` / `smart-observe.timer`) | Script di sola osservazione (non genera segnali operativi né tocca `W1–W6`). Interroga Helius API per le ultime 25 tx `SWAP` degli 11 `smart_wallets` con `status='ACTIVE'`, filtra ed esclude `SOL_MINT` e `STABLE_MINTS` (`USDT`/`USDC`), salva i nuovi mint in `smart_signals` e mappa i deployer (`feePayer`) in `dev_profiles` (deduplicati tramite `notes LIKE 'dev_mapped:%'`, tetto max **25 mint/ciclo**) classificando runner (`>= +100%`) e rug (`<= -90%`) tramite gli snapshot di `memecoins.db`. | Esecuzione **one-shot** (`run_cycle()`) schedulata ogni **10 minuti** da `smart-observe.timer`. | `requests`, `sqlite3` | **Legge:** `.env`, `memecoins.db` (`smart_wallets`, `snapshots`, `smart_signals`). **Scrive:** `memecoins.db` (`smart_signals`, `dev_profiles`) con connessioni separate rispetto alle chiamate Helius. |
| **`market_context_collector.py`** | Raccoglie prezzo e variazioni (`15m`, `1h`, `24h`) di `BTCUSDT` e `SOLUSDT` da `data-api.binance.vision` e l'indice Fear & Greed da `api.alternative.me/fng/`. | Esecuzione **one-shot** (`main()`, invocata da `market-context.service` / timer). | `urllib.request`, `sqlite3` | **Scrive:** `memecoins.db` (`market_context`). |
| **`bot_watchdog.py`** | Watchdog di sistema: verifica che i 4 servizi core (`memecoin-collector`, `wave2-trader`, `paper-telegram`, `paper-tick-logger`) siano `active` via `systemctl is-active`, controlla che l'ultimo snapshot in `memecoins.db` non sia più vecchio di 300s e verifica che lo spazio disco `/` sia `< 85%`. Invia alert e notifiche di ripristino su Telegram. | Esecuzione **one-shot** (tipicamente schedulata via cron/timer esterno). | `tg_alerts`, `subprocess`, `shutil`, `sqlite3` | **Legge:** `memecoins.db` (RO), stato `systemd`. **Scrive:** `/tmp/bot_alert_state.json` (via `tg_alerts`). |
| **`wallets_config.py`** | Modulo di configurazione centralizzata dei 6 wallet Wave 2 (`W1`–`W6`), con icone, label, path DB (`wave2_w1.db`..`wave2_w6.db`), flag `notify` e `tick_offset` (`0`, `200000`..`600000`). Espone `WALLETS`, `WALLET_DB_NAMES`, `PAPER_DBS`. | Importato a runtime (nessun loop). | `os` | Nessun I/O diretto. |
| **`wave2_ui.py`** | Modulo UI per la formattazione HTML dei messaggi Telegram di Wave 2.3: riepilogo portafogli (`/wallet`), posizioni aperte live con prezzi DexScreener (`/open`), statistiche globali o giornaliere (`/stats`), storico paginato (`/storico`) e confronto A/B/C W1 vs W2 vs W3 + W4/W5/W6 (`/compare`). | Chiamato on-demand da `telegram_bot.py` (`paper_trader.py`) e all'avvio da `wave2_trader.py`. | `wallets_config`, `urllib.request`, `sqlite3` | **Legge:** `wave2_w1..w6.db` (RO), API DexScreener. |
| **`daily_report.py`** | Costruisce il report `/daily [data] [grad]` con statistiche sui token entrati in `memecoins.db` nel giorno selezionato (Europe/Rome): conteggio per source, percentuali picco ≥+50%/≥+100%, rug, mediane, Top 5 e Flop 5 con bottoni inline per navigazione date e apertura scheda `/coin`. | Chiamato on-demand da `paper_trader.poll_telegram_commands`. | `wallets_config`, `sqlite3`, `statistics`, `zoneinfo` | **Legge:** `memecoins.db` (RO), `wave2_w1..w6.db` (RO per marcare i token tradati). |
| **`sys_commands.py`** | Implementa i comandi Telegram di diagnostica e amministrazione in sola lettura: `/disk`, `/status`, `/health` (inclusa hit-rate e 429 della Jupiter Cache), `/logs` (`journalctl` o tail dei file `.log`, incluso `wave2scan`), `/schema`, `/sql` (bloccato a sole query `SELECT`/`WITH`/`PRAGMA`/`EXPLAIN`, timeout 5s, max 25 righe), `/alpha` e `/lat`. | Chiamato on-demand da `paper_trader.poll_telegram_commands`. | `subprocess`, `shutil`, `glob`, `sqlite3` | **Legge:** `memecoins.db`, `wave2_ticks.db`, `alpha_calls.db`, `wave2_w1..w5.db`, `wave2_latency.db`, `/dev/shm/jup_cache.db` (tutti RO), file `.log`, `journalctl`, `/proc/uptime`, `/proc/meminfo`. |
| **`read_smart_dev_info.py`** | Utility in sola lettura (`?mode=ro`) per interrogare `smart_signals`, `smart_wallets`, `dev_profiles` e `snapshots` su `memecoins.db`. Espone `get_token_smart_dev_summary`, `format_smart_dev_line` (usata in `/coin`) e `build_smart_status_message` (usata in `/smart`), che tramite una **singola query SQL `WITH`** (zero loop per segnale, zero chiamate Helius) calcola per ogni wallet `TOK`, `PRZ`, `VERDI`, `AVG %`, `BEST %` e `WORST %` come stima indicativa sui token osservati (non PnL realizzato `$/€`; sensibile a outlier su token `dead` o micro-prezzi iniziali). | Chiamato on-demand da `paper_trader.py` (o eseguibile da CLI con mint address). | `sqlite3` | **Legge:** `memecoins.db` (RO). |
| **`tg_alerts.py`** | Sistema centralizzato di alerting Telegram con cooldown per chiave e notifiche di recovery (`send_alert`, `clear_alert`). Risolve le credenziali da file env o `systemctl show wave2-trader.service`. | Importato da `bot_watchdog.py`, `collector.py`, `tick_logger.py`, `wave2_trader.py`. | `requests`, `subprocess`, `json` | **Legge:** `paper.env`, `.env`, `config.env`, `bot.env`. **Legge/Scrive:** `/tmp/bot_alert_state.json`. |



---

## 2. Dettaglio Strategie e Logiche dei Wallet (V1 vs Wave 2: W1–W6)

### 2.1 Strategia V1 (`paper_trader.py`)

* **Segnale N1T (`check_n1_signal`):**
  * Serie di snapshot nelle ultime 4 ore con almeno **4 punti** (`len(series) >= 4`).
  * Timestamp ultimo snapshot `>= start_ts` e freshness `now_ts - last["ts"] <= 180` secondi.
  * Filtri minimi sull'ultimo snapshot: `liq >= $3,000`, `vol5 >= $500`, `txns5 >= 5`.
  * `avg_trade = vol5 / txns5 >= $40.0`.
  * `buy_ratio = buys5 / txns5 >= 0.65` (65%).
  * Breakout prezzo: `last["px"] > prev_max * 1.01` (+1% rispetto al massimo di tutti gli snapshot precedenti nella serie).
  * Deduplica: un token presente in qualsiasi stato nella tabella `positions` viene saltato (`seen`). Se `cash < TRADE_SIZE_EUR`, registra una riga `SKIPPED` (`exec_mode='NO_CASH'`).
* **Gestione Quote Jupiter vs Fallback:**
  * Converte `TRADE_SIZE_EUR` in USDC raw (`round(TRADE_SIZE_EUR * EUR_USD * 1_000_000)`) e chiama `jupiter_quote(USDC_MINT, token, usdc_in_raw)` (con cache `/dev/shm/jup_cache.db`, TTL 6s).
  * Se la quote ha successo (`outAmount > 0`): `exec_mode = "JUPITER"`, salva `token_amount_raw = outAmount`.
  * Se la quote fallisce: `exec_mode = "SIM_6%"`, `token_amount_raw = 0`.
* **Regole di Uscita:**
  * Hold fisso a tempo: `HOLD_SECONDS` (default `1800s` = 30 minuti).
  * Alla scadenza (`close_due_positions`):
    * Se `exec_mode == "JUPITER"` e `tok_raw > 0`: interroga `jupiter_quote(token, USDC_MINT, tok_raw)`. Se valida, `out_eur = max(0.0, (outAmount / 1e6) / EUR_USD - FIXED_FEE_EUR)`.
    * Se Jupiter non restituisce rotta: controlla l'ultimo snapshot di `memecoins.db`; se assente, `liq < $500` o `exit_px <= entry_px * 0.05`, chiude come `JUPITER_RUG` con `out_eur = 0.0`. Altrimenti passa a `SIM_FALLBACK`.
    * Per `SIM_6%` e `SIM_FALLBACK`: calcola `mult = exit_px / entry_px` (0 se prezzi assenti) e applica la frizione simulata: `out_eur = max(0.0, size_eur * mult * (1.0 - FALLBACK_FRICTION) - FIXED_FEE_EUR)`.
* **Parametri, Fee e Calcolo PnL:**
  * `INITIAL_BUDGET_EUR = 150.0€`, `TRADE_SIZE_EUR = 20.0€`, `FIXED_FEE_EUR = 0.30€`, `FALLBACK_FRICTION = 0.06` (6%), `EUR_USD = 1.08`.
  * `pnl_eur = out_eur - size_eur`, `pnl_pct = (pnl_eur / size_eur) * 100.0`.

---

### 2.2 Strategia Wave 2 (`wave2_trader.py` e `wallets_config.py`)

Tutti i 6 wallet partono con `START_CAPITAL = 1000.0€` ciascuno, usano esclusivamente quote Jupiter reali (`use_cache=False`) senza `FIXED_FEE_EUR` fissa (le fee/slippage di rete sono riflesse direttamente nell'`outAmount` di Jupiter con `slippageBps=300`) e registrano controlli di latenza asincroni a +3s in `wave2_latency.db`.

#### Tabella Riassuntiva Wallet W1–W6

| Wallet | Label / Preset | Size | Hold | Motore Ingresso | Uscita Anticipata / Scaling | Notifiche TG |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **W1** | Base 25m (Preset A) | `10€` | `25m` (1500s) | `N1` + `passes_wave2_filters` | Nessuna | Sì |
| **W2** | Scale3T 25m (Preset A) | `10€` | `25m` (1500s) | `N1` + `passes_wave2_filters` | T1 `40%` @ `+80%`, T2 `30%` @ `+150%` | No |
| **W3** | Tier 5/10/15€ (Preset A) | `5€` / `10€` / `15€` | `25m` (1500s) | `N1` + `passes_wave2_filters` | Nessuna | No |
| **W4** | Preset B 25m | `10€` | `25m` (1500s) | `N1` + `passes_wave2_filters` + Preset B | Nessuna | No |
| **W5** | Retail+DP 15m | `10€` | `15m` (900s) | `check_w5_retail_dexpaid` (no N1) | Nessuna | Sì |
| **W6** | RetailFrenzy 15m | `10€` | `15m` (900s) | `check_w6_retail_frenzy` (usa N1) | Stop Loss live `-20%` (`SL_20`) | Sì |

#### Condizioni di Ingresso e Filtri Specifici

1. **Motore condiviso W1–W4 (`N1` + `passes_wave2_filters`):**
   * **Segnale N1:** identico a V1 (`pt.check_n1_signal`: ≥4 snapshot, freshness ≤180s, `liq >= $3k`, `vol5 >= $500`, `txns5 >= 5`, `avg_trade >= $40`, `buy_ratio >= 0.65`, `px > prev_max * 1.01`).
   * **Filtri base (`passes_wave2_filters` / Preset A):**
     * `source == 'pumpfun_grad'` e `dex == 'pumpswap'`.
     * `age` non nullo e `<= 30.0` minuti.
     * `buy_ratio <= 0.85` (evita pump artificiali a senso unico).
     * `liq / mc <= 1.0` (se `mc > 0`).
     * Anti-exit-pump: `last["vol5"] / max_vol > 0.30` rispetto al picco di `vol5` nella serie.
     * Sicurezza RugCheck: `mint_revoked != 0` e `freeze_revoked != 0`; assenza in `risks_summary` delle stringhe `"low liquidity"`, `"copycat token"`, `"creator history of rugged"`.
     * Soglie Preset A: `liq >= $20,000` e `avg_trade >= $80`.
   * **Estensione W4 (Preset B):** oltre ai filtri Preset A, richiede `liq >= $38,000.0` e `avg_trade >= $200.0` (`wave2_trader.py:1164`). *(Nota: in `wave2_ui.py` una stringa descrittiva riporta ancora i vecchi valori `$25k / $100`, ma il filtro effettivo in esecuzione è `$38k / $200`).*

2. **Motore indipendente W5 (`check_w5_retail_dexpaid`):**
   * **Non** richiede il breakout N1.
   * `source` in `('pumpfun_grad', 'pumpswap')`, `ts >= start_ts`, freshness `now_ts - ts <= 120.0s`, `age <= 30.0m`.
   * **DexPaid obbligatorio:** `tmeta["dex_paid"] == True`.
   * Liquidità e attività retail: `liq >= $12,000`, `vol5 >= $10,000`, `txns5 >= 10`.
   * `avg_trade` compreso tra **`$35.0` e `$80.0`**, `buy_ratio` compreso tra **`0.52` e `0.65`**.
   * `liq / mc <= 1.0`, `mint_revoked != 0`, `freeze_revoked != 0`, no flag RugCheck tossici.

3. **Motore indipendente W6 (`check_w6_retail_frenzy`):**
   * Richiede il segnale **`N1`** (`pt.check_n1_signal`).
   * `source` in `('pumpfun_grad', 'pumpswap')`, `ts >= start_ts`, freshness `now_ts - ts <= 120.0s`, `age <= 30.0m`.
   * Alta attività retail: `liq >= $15,000`, `vol5 >= $40,000`, **`txns5 >= 250`**.
   * `avg_trade` compreso tra **`$30.0` e `$80.0`**, `buy_ratio` compreso tra **`0.52` e `0.68`**.
   * `liq / mc <= 1.0`, `mint_revoked != 0`, `freeze_revoked != 0`, no flag RugCheck tossici.

#### Gestione Size, Scaling e Uscite

* **Size dinamica W3 (`tier_size_w3`):**
  * `liq < $38,000` → **`5.0€`**
  * `$38,000 <= liq < $50,000` → **`10.0€`**
  * `liq >= $50,000` → **`15.0€`**
  * Per size diverse da `10€`, viene eseguita una quote Jupiter dedicata per `sz * EUR_USD * 1e6`.
* **Scaling out W2 (`maybe_scale_w2`, check ogni 10s su prezzi DexScreener):**
  * **Tranche 1 (`t1_done`):** se `cur_px / entry_px >= 1.80` (+80%), vende `min(int(init_raw * 0.40), rem_raw)` su Jupiter (`use_cache=False`).
  * **Tranche 2 (`t2_done`):** se `cur_px / entry_px >= 2.50` (+150%) e `rem_raw > 0`, vende `min(int(init_raw * 0.30), rem_raw)` su Jupiter (`use_cache=False`).
  * Gli euro incassati vengono sommati a `realized_eur` e riaccreditati immediatamente in `state.cash_eur` tramite `_apply_scale_tranche`. Il residuo (`~30%`) viene chiuso a scadenza dei 25 minuti.
* **Stop Loss live W6 (`maybe_sl_w6`, check ogni 10s su prezzi DexScreener):**
  * Se `((cur_px / entry_px) - 1.0) * 100.0 <= -20.0%` (`SL_PCT_W6 = -20.0`), chiude immediatamente l'intera posizione tramite `close_full_position` con motivo `SL_20`.
* **Tempi di mantenimento (`HOLD_SECONDS`):**
  * `W1`, `W2`, `W3`, `W4`: `HOLD_SECONDS = 1500s` (**25 minuti**, `TIME_25M`).
  * `W5`: `HOLD_SECONDS_W5 = 900s` (**15 minuti**, `TIME_15M`).
  * `W6`: `HOLD_SECONDS_W6 = 900s` (**15 minuti**, `TIME_15M`, salvo uscita anticipata `SL_20`).
* **Filtro Round-Trip Anti-Honeypot e Calcolo PnL:**
  * Prima di aprire qualsiasi posizione, esegue una quote buy su `10€` (`base_usdc_raw = round(10.0 * EUR_USD * 1e6)`) e un'immediata quote sell di tutto il `tok_raw_10` ottenuto verso USDC (entrambe `use_cache=False`).
  * Se la quote sell fallisce o `back_usdc < base_usdc_raw * (1.0 - MAX_ROUNDTRIP_LOSS)` con `MAX_ROUNDTRIP_LOSS = 0.18` (perdita massima ammessa 18%), l'ingresso viene annullato.
  * Prezzo di ingresso effettivo: `entry_px = (sz * EUR_USD) / (t_raw / 1e6)`.
  * Prezzo di uscita effettivo: `exit_px = (out_usdc_raw / 1e6) / (rem_int / 1e6)`.
  * `total_out = realized_eur + final_eur`, `pnl_eur = total_out - size_eur`, `pnl_pct = (pnl_eur / size_eur) * 100.0`.

#### Meccanismi di Protezione Attivi

* **Circuit Breaker (Modalità Shadow):**
  * `check_circuit_breaker` calcola tre condizioni per singolo wallet:
    1. `DAILY_STOP`: PnL realizzato dalla mezzanotte (`Europe/Rome`) `<= -35.0€` (`DAILY_LOSS_LIMIT`).
    2. `COOLDOWN_2RUG`: ultimi 2 trade chiusi entrambi con `pnl_pct <= -95.0%` → cooldown di `2h` (`COOLDOWN_SECONDS = 7200s`).
    3. `COOLDOWN_3LOSS`: ultimi 3 trade chiusi tutti con `pnl_eur <= 0` → cooldown di `2h`.
  * **Comportamento attuale:** `record_circuit_breaker_shadow` registra l'evento nella tabella `circuit_breaker_events` (con deduplica di 15 minuti per lo stesso codice) ma **ritorna sempre `False, reason`**, operando quindi in sola osservazione senza bloccare i nuovi ingressi.
* **Gestione Errori / Rate Limit Jupiter alla Chiusura (`close_full_position`):**
  * Tutte le chiusure usano `pt.jupiter_quote_ex(..., use_cache=False)` che distingue errori `no_route` (HTTP 400 con messaggi di rotta/liquidità assente o `outAmount=0`) da errori `transient` (HTTP `429` rate limit, `408`/`425`/`5xx`, timeout).
  * In caso di fallimento, la posizione resta `OPEN` in `_CLOSE_RETRY_STATE` con backoff esponenziale (`CLOSE_RETRY_BASE_SEC = 5s` fino a `CLOSE_RETRY_MAX_BACKOFF_SEC = 30s`, più jitter `0.5–2.0s`). Se il rinvio supera 60s invia un alert Telegram (`wave2_close_defer_*`).
  * Verifica stato pool su DexScreener (`_fetch_dex_token_status`, cache 2–3s):
    * Se `no_route` e pool morta (`empty`, `liq < $500`, `px <= 0` o `px <= entry_px * 0.05`) per almeno `CLOSE_NOROUTE_CONFIRM_ATTEMPTS = 2` tentativi → chiude come `*_RUG` con `final_eur = 0.0`.
    * Se `no_route` ma pool ancora viva dopo `CLOSE_NOROUTE_MAX_SEC = 120s` → chiude come `*_DEXFB` al prezzo DexScreener scontato di `FALLBACK_FRICTION` (6%).
    * Se `transient` oltre `CLOSE_TRANSIENT_MAX_SEC = 300s` → chiude `*_DEXFB` se pool viva (`liq >= $500`), altrimenti `*_RUG`.
* **Lock di Singola Istanza:** `_acquire_instance_lock` acquisisce un `fcntl.flock(..., LOCK_EX | LOCK_NB)` non bloccante su `WAVE2_LOCK_PATH` (default `wave2_trader.lock`), scrivendovi il PID ed uscendo con exit code 1 se un'altra istanza è già attiva.
* **Atomicità Transazioni DB:** il context manager `_wallet_tx(conn)` avvia `BEGIN IMMEDIATE`, esegue l'operazione su `positions` e l'aggiornamento di `state.cash_eur` insieme, ed effettua `COMMIT` o `ROLLBACK` in caso di eccezione. Usato in `_open_position_atomic`, `_apply_scale_tranche` e `_commit_position_close`.

---

## 3. Architettura Database SQLite e Cache

Tutti i DB persistenti usano `PRAGMA journal_mode=WAL;`. La separazione tra I/O di rete (HTTP/WebSocket) e I/O disco (SQLite) è rigorosa per evitare `database is locked`: le chiamate API esterne vengono eseguite prima di aprire transazioni di scrittura o chiudendo prima la connessione di lettura.

| Database / Cache | Tabelle principali (e indici) | Chi Scrive (Writers) | Chi Legge (Readers) | Note di separazione HTTP / SQLite |
| :--- | :--- | :--- | :--- | :--- |
| **`memecoins.db`** | `tokens` (PK `token_address`, `source`, `status`, `next_snapshot_at`, `rugcheck_*`, `dex_paid`, `has_boost`, `latest_holder_count`);<br>`snapshots` (`token_address`, `collected_at_utc`, `price_usd`, `liquidity_usd`, `volume_m5`, `buys_m5`, `sells_m5`, `age_minutes`, `holder_count`);<br>`market_context` (`ts_sec`, `btc_*`, `sol_*`, `fng_*`);<br>`smart_wallets`, `smart_signals` (`signature` UNIQUE), `dev_profiles`. | • `collector.py` (`tokens`, `snapshots`)<br>• `market_context_collector.py` (`market_context`)<br>• `observe_smart_and_devs.py` (`smart_signals`, `dev_profiles`) | • `wave2_trader.py` (`?mode=ro`)<br>• `paper_trader.py` (`?mode=ro`)<br>• `telegram_bot.py` (via `pt`)<br>• `daily_report.py` (`?mode=ro`)<br>• `read_smart_dev_info.py` (`?mode=ro`)<br>• `sys_commands.py` (`?mode=ro`)<br>• `bot_watchdog.py` (`?mode=ro`) | `collector.py` esegue tutte le fetch DexScreener e Helius RPC in memoria in liste batch e poi fa un unico `executemany` + `commit`. `observe_smart_and_devs.py` separa esplicitamente Fase DB 1 (chiude conn) → Fase Rete 1 (Helius) → Fase DB 2 (chiude conn) → Fase Rete 2 (Helius) → Fase DB 3. |
| **`wave2_w1.db` .. `wave2_w6.db`** | `state` (`key='cash_eur'`, `value`);<br>`positions` (`id`, `token`, `symbol`, `status`, `entry_ts`, `exit_due_ts`, `exit_ts`, `size_eur`, `entry_px`, `exit_px`, `token_amount_raw`, `rem_token_raw`, `realized_eur`, `t1_done`, `t2_done`, `out_eur`, `pnl_eur`, `pnl_pct`, `liq_usd`, `vol5_usd`, `avg_trade`, `buy_ratio`, `age_min`, `entry_impact_pct`, `grads_1h`, `avg_vol5_1h`, `exit_reason`);<br>`circuit_breaker_events` (`ts`, `reason`, `day_pnl`). | • `wave2_trader.py` (unico writer, tramite `_wallet_tx` con `BEGIN IMMEDIATE`) | • `wave2_ui.py` (`?mode=ro`)<br>• `tick_logger.py` (`?mode=ro`)<br>• `daily_report.py` (`?mode=ro`)<br>• `sys_commands.py` (`?mode=ro`, `w1`–`w5` in `DB_MAP`)<br>• `telegram_bot.py` (`wave2_w1.db` RO)<br>• `paper_trader.py` (`?mode=ro` in `/coin`, info) | `wave2_trader.py` esegue tutte le chiamate HTTP (Jupiter quote buy/sell, DexScreener) *prima* di entrare in `_wallet_tx(conn)`, mantenendo il lock di scrittura SQLite solo per i microsecondi di `INSERT`/`UPDATE`. |
| **`paper_trades.db`** *(V1)* | `state` (`key='cash_eur'`);<br>`positions` (`id`, `token`, `status`, `exec_mode`, `entry_ts`, `exit_due_ts`, `exit_ts`, `size_eur`, `entry_px`, `exit_px`, `token_amount_raw`, `out_eur`, `pnl_eur`, `pnl_pct`, `liq_usd`, `avg_trade`, `buy_ratio`). | • `paper_trader.py` (solo se eseguito in modalità standalone V1) | • `paper_trader.py` | Le quote Jupiter avvengono prima dell'apertura transazione locale e `commit()`. |
| **`wave2_ticks.db`** | `ticks` (`id`, `pos_id`, `token`, `ts_sec`, `ts_utc`, `entry_px`, `price_usd`, `liq_usd`, `vol5_usd`, `buys5`, `sells5`, `mc_usd`, `pair_addr`). Indici su `(pos_id, ts_sec)` e `(token, ts_sec)`. | • `tick_logger.py` | • `paper_trader.py` (info stato e `/coin`)<br>• `sys_commands.py` (`?mode=ro`) | `tick_logger.py` legge le posizioni aperte (RO), chiude le connessioni, chiama DexScreener HTTP e solo dopo esegue `executemany` + `commit` su `wave2_ticks.db`. |
| **`wave2_latency.db`** | `latency_logs` (`id`, `ts`, `wallet`, `pos_id`, `token`, `side`, `size_eur`, `q0_out_raw`, `q0_impact_pct`, `q3_out_raw`, `q3_impact_pct`, `slippage_3s_pct`). | • `wave2_trader.py` (thread `schedule_latency_check` protetto da `LAT_LOCK`) | • `sys_commands.py` (`?mode=ro`, `/lat`) | Il thread dorme 3s, chiama Jupiter HTTP senza lock DB, e acquisisce `LAT_LOCK` solo per `INSERT` + `commit`. |
| **`alpha_calls.db`** | `calls` (`id`, `call_ts`, `chat_id`, `msg_id`, `sender_id`, `sender_username`, `is_top_caller`, `mint`, `symbol`, `dex`, `entry_jup_ok`, `entry_tok_raw`, `entry_price_impact`, `entry_px_dex`, `entry_liq`, `entry_mc`, `entry_vol5`, `rc_score`, `rc_risks`, `m5_mult`..`h24_mult`, `peak_mult`, `peak_min`, `last_mult`, `last_check_ts`, `alerted_mult`, `status`). Indici su `(mint, call_ts)` e `(status)`. | • `alpha_listener.py` | • `sys_commands.py` (`?mode=ro`, `/alpha`)<br>• `paper_trader.py` (`?mode=ro` in `/status`) | `alpha_listener.py` esegue le chiamate Jupiter/DexScreener/RugCheck tramite `asyncio.to_thread` prima di scrivere su SQLite. |
| **`/dev/shm/jup_cache.db`** *(RAM tmpfs)* | `quote_cache` (`k`, `input_mint`, `output_mint`, `amount_raw`, `payload`, `ts`, indice `(input_mint, output_mint, ts)`);<br>`quote_metrics` (`ts`, `event`: `hit`, `hit_scaled`, `miss`, `bypass`, `err_429`, `err_other`). | • `paper_trader.py` (`jupiter_quote_ex` chiamata anche da `wave2_trader.py` e `alpha_listener.py`) | • `paper_trader.py`<br>• `sys_commands.py` (`?mode=ro`, `/health`) | `PRAGMA synchronous=OFF;`, permessi `0o666`, pulizia automatica ogni 50 log (`quote_cache > 60s`, `quote_metrics > 24h`). Supporta riuso scalato `0.5x–2.0x` per `token -> USDC`. |

---

## 4. Configurazione e Variabili d'Ambiente

### File `.env` cercati dal codice
* `paper.env`, `.env`, `config.env`, `bot.env` (cercati in `BASE_DIR` da `collector.py` e `tg_alerts.py`, con fallback di lettura `Environment` da `systemctl show wave2-trader.service`).
* `.env` in `/home/azureuser/memecoin_bot/.env` (letto direttamente da `observe_smart_and_devs.py`).
* `jup.env` in `/home/azureuser/memecoin_bot/jup.env` (letto da `paper_trader.py` per la chiave Jupiter).
* `alpha.env` in `/home/azureuser/memecoin_bot/alpha.env` (letto da `alpha_listener.py`).

### Variabili d'ambiente supportate (solo nomi delle chiavi)
* **Credenziali e API:**
  * `TG_BOT_TOKEN`
  * `TG_CHAT_ID`
  * `JUP_API_KEY`
  * `HELIUS_API_KEY` *(in `observe_smart_and_devs.py` viene accettata qualsiasi chiave `.env` contenente `HELIUS`)*
  * `TG_API_ID` *(in `alpha.env`)*
  * `TG_API_HASH` *(in `alpha.env`)*
  * `TG_STRING_SESSION` *(in `alpha.env`)*
  * `ALPHA_CHAT_ID` *(in `alpha.env`)*
* **Parametri operativi V1 / Wave 2:**
  * `SOURCE_DB`
  * `PAPER_DB`
  * `WAVE2_LOCK_PATH`
  * `EUR_USD`
  * `INITIAL_BUDGET_EUR`
  * `TRADE_SIZE_EUR`
  * `FIXED_FEE_EUR`
  * `FALLBACK_FRICTION`
  * `HOLD_SECONDS`
  * `POLL_SECONDS`
  * `COLLECTOR_STALE_SECONDS`

---

## 5. Comandi Rapidi di Manutenzione e Debug (VM di Produzione)

Tutti i comandi seguenti assumono `BASE_DIR=/home/azureuser/memecoin_bot` e l'interprete del virtual environment `/home/azureuser/memecoin_bot/venv/bin/python`.

### Controllo sintassi Python
```bash
cd /home/azureuser/memecoin_bot && /home/azureuser/memecoin_bot/venv/bin/python -m py_compile *.py
```

### Verifiche in sola lettura sui database SQLite
```bash
# Verifica rapida integrità e conteggio posizioni su W1-W6 (via Python RO, non richiede CLI sqlite3)
cd /home/azureuser/memecoin_bot && /home/azureuser/memecoin_bot/venv/bin/python -c '
import glob, sqlite3
for p in sorted(glob.glob("wave2_w*.db")):
    c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    cash = c.execute("SELECT value FROM state WHERE key=\"cash_eur\"").fetchone()
    op = c.execute("SELECT COUNT(*) FROM positions WHERE status=\"OPEN\"").fetchone()[0]
    cl = c.execute("SELECT COUNT(*), COALESCE(ROUND(SUM(pnl_eur), 2), 0) FROM positions WHERE status=\"CLOSED\"").fetchone()
    print(f"{p}: cash={float(cash[0]):.2f}e | open={op} | closed={cl[0]} (pnl={cl[1]:+.2f}e)")
    c.close()
'

# Controllo ultimo tick, latenza media 3s e stato osservazione Smart Money (sola lettura)
cd /home/azureuser/memecoin_bot && /home/azureuser/memecoin_bot/venv/bin/python -c '
import sqlite3
c = sqlite3.connect("file:wave2_ticks.db?mode=ro", uri=True)
print("Ticks:", c.execute("SELECT COUNT(*), MAX(ts_utc) FROM ticks").fetchone())
c.close()
c = sqlite3.connect("file:wave2_latency.db?mode=ro", uri=True)
print("Latency:", c.execute("SELECT side, COUNT(*), ROUND(AVG(slippage_3s_pct), 2) FROM latency_logs GROUP BY side").fetchall())
c.close()
c = sqlite3.connect("file:memecoins.db?mode=ro", uri=True)
print("Smart signals:", c.execute("SELECT COUNT(*), MAX(ts_utc) FROM smart_signals").fetchone())
c.close()
'
```

### Gestione operativa servizi (VM di produzione)
```bash
# Stato dei servizi e timer systemd
systemctl status memecoin-collector.service wave2-trader.service paper-telegram.service paper-tick-logger.service market-context.service alpha-listener.service smart-observe.timer smart-observe.service --no-pager

# Verifica prossimo trigger del timer Smart Money (ogni 10 minuti)
systemctl list-timers smart-observe.timer --no-pager

# Riavvio singolo o globale
sudo systemctl restart wave2-trader.service
sudo systemctl restart memecoin-collector paper-tick-logger wave2-trader paper-telegram

# Log live (journalctl e log applicativi)
journalctl -u wave2-trader.service -n 50 --no-pager
journalctl -u smart-observe.service -n 20 --no-pager
journalctl -u memecoin-collector.service -f
grep "\[WAVE2_SCAN" /home/azureuser/memecoin_bot/wave2_trader.log | tail -n 10
```

### Comandi Telegram operativi (via `paper-telegram.service`)
* **Monitoraggio Wallet & Strategia:** `/wallet`, `/open`, `/stats`, `/compare`, `/storico`, `/help`
* **Analisi Token & Mercato:** `/coin <mint|simbolo>`, `/daily [oggi|ieri|YYYY-MM-DD] [grad]`, `/mercato`, `/smart`, `/alpha [top|N]`
* **Diagnostica & Sistema:** `/status`, `/health`, `/disk`, `/lat`, `/logs <collector|wave2|telegram|ticks|market|alpha|wave2scan>`
* **Query & Amministrazione:** `/schema <db> [tabella]`, `/sql <db> SELECT ...`, `/backup`, `/restart`
