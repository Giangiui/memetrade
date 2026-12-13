# ARCHITECTURE.md — Memecoin Bot (V1 & Wave 3.0)

Documentazione tecnica e operativa dell'intero sistema presente in `code/` e `db/`.
Tutte le sezioni riflettono lo stato del codice sorgente, degli schemi SQLite e della cronologia commit verificati in sola lettura (aggiornato a **Wave 3.0**).

## 0. Contesto Operativo, Percorsi di Produzione e Vincoli (Handover AI)

* **Percorsi in produzione (VM Linux):** tutti gli script `.py`, i database `.db` e i file `.env` risiedono direttamente nella root `/home/azureuser/memecoin_bot/` (le cartelle `code/` e `db/` si riferiscono solo all'eventuale pacchetto di export/archivio). I backup automatici sono in `/home/azureuser/memecoin_bot/backups/`. Lo storico Wave 2.4 (`wave2_w1..w7.db`) è archiviato in `/home/azureuser/memecoin_bot/archive_wave24/`.
* **Versioning Git:** i commit vengono gestiti sul repository **locale** (la directory `/home/azureuser/memecoin_bot/` in produzione non è un repository `.git`).
* **Interprete Python:** usare sempre `/home/azureuser/memecoin_bot/venv/bin/python` (non `python3` di sistema).
* **Vincoli operativi tassativi:**
  * Non modificare o interferire con la logica delle strategie `W1–W6` (`wave2_trader.py`, `wallets_config.py`, `paper_trader.py`) senza richiesta esplicita.
  * Il modulo Smart Money & Dev (`observe_smart_and_devs.py`, `read_smart_dev_info.py`, `discover_smart_wallets.py`) opera in **sola osservazione** sugli 11 wallet attivi (al momento non si aggiungono nuovi wallet; quando il servizio è in pausa `/smart` mostra un banner dedicato con l'ultimo aggiornamento).
  * Dare priorità all'ottimizzazione dei crediti RPC/Helius e all'assenza di lock su `memecoins.db` (usare `mode=ro` in lettura ed evitare query in loop per segnale o chiamate HTTP a connessione DB aperta).
  * Non includere né stampare mai segreti da `.env`, `paper.env`, `jup.env`, `alpha.env`.
* **Debiti tecnici minori già noti (non bloccanti):**
  * In `sys_commands.py` la mappa `DB_MAP` espone solo `w1`–`w5` (manca `w6`).

---

## 1. Panoramica e Mappa dei Processi

Il sistema è composto da demoni/script Python eseguiti sotto `systemd` (con `BASE_DIR = /home/azureuser/memecoin_bot` in produzione), utility CLI on-demand e moduli di supporto importati dai servizi principali.

| Script (`code/`) | Ruolo preciso | Frequenza / Ciclo | Dipendenze principali | File / DB letti e scritti |
| :--- | :--- | :--- | :--- | :--- |
| **`collector.py`** (`memecoin-collector.service`) | Raccoglie nuovi token Solana da PumpPortal WebSocket (`subscribeMigration`, con fallback automatico su GeckoTerminal PumpSwap dopo disconnessione), da DexScreener (`token-profiles/latest/v1`, `token-boosts/latest/v1`, `token-boosts/top/v1`) e i token osservati dal modulo Smart Money. Aggiorna `has_boost`/`boost_total_amount`/`first_boost_utc`, `dex_paid`/`first_dex_paid_utc`, `top10_clean_pct` (con check Ed25519 off-curve/PDA), `insiders_detected` e `insider_pct` (calcolato anche da `insiderNetworks[*].tokenAmount` di RugCheck senza chiamate API extra). Esegue controlli RugCheck T0 e conteggio holder + `real_holder_count` (>= 0.01% supply, anti-dust) via Helius RPC ottimizzato (chiave secondaria, 1 pagina/token, checkpoint `T0` e `1h`, alert TG con cooldown 6h su errori RPC/HTTP). | Loop ogni **20s** (`LOOP_INTERVAL = 20`), più thread daemon WebSocket continuo su `wss://pumpportal.fun/api/data`. Intervalli snapshot adattivi: 60s (<15m), 5m (<2h), **10m** (2h–12h), 30m (<48h), 1h (>48h). | `requests`, `websocket-client`, `tg_alerts`, `sqlite3`, `threading`, `queue` | **Scrive:** `memecoins.db` (`tokens`, `snapshots`). **Legge:** file env (`paper.env`, `.env`, `config.env`, `bot.env`) o `systemctl show` per alert TG. |
| **`wave2_trader.py`** (`wave2-trader.service`) | Motore di paper trading **Wave 3.0** multi-wallet (`W1`–`W6`: 2 Breakout + 4 Frenzy). Valuta i segnali dai dati raccolti in `memecoins.db`, esegue round-trip check anti-honeypot e quote reali via Jupiter, gestisce aperture atomiche raggruppate, stop-loss/trailing/break-even live (`SL_25`/`BE_50` su Breakout, `SL_20`/`TRAIL_25` su Frenzy) con conferma prezzo reale su Jupiter, logica Moonbag `75%/25%` fino a 6h su `W6`, chiusure a scadenza con retry/fallback DexScreener, circuit breaker in modalità shadow, statistiche intra-trade (`Picco/Min/Media`), controllo risorse VM e recap giornaliero a mezzanotte (`Europe/Rome`). | Loop principale ogni **2s** (`POLL_SECONDS = 2.0`); scansione nuovi segnali ogni **2s** (`SIGNAL_INTERVAL = 2.0`); check prezzi live DexScreener per SL/trailing/BE ogni **2s** (`DEX_PRICE_INTERVAL = 2.0`); check risorse VM ogni **5m** (`VM_CHECK_INTERVAL = 300s`). | `paper_trader` (quote Jupiter, `check_n1_signal`, `send_telegram`, `parse_ts`), `wallets_config`, `tg_alerts`, `fcntl`, `urllib.request`, `sqlite3` | **Legge:** `memecoins.db` (RO), `wave2_w1..w6.db`. **Scrive:** `wave2_w1..w6.db`, `wave2_latency.db`, `wave2_trader.lock`. Usa `/dev/shm/jup_cache.db` (metriche/cache Jupiter). |
| **`paper_trader.py`** | Motore storico **V1 (N1T base)** + libreria condivisa per quote Jupiter (`jupiter_quote`, `jupiter_quote_ex` con cache `/dev/shm/jup_cache.db`), rilevamento schema `memecoins.db`, segnale `check_n1_signal`, invio/modifica messaggi Telegram, backup DB/codice (`run_backup_task` dinamico su `WALLET_DB_NAMES`), scheda `/coin` (allineata a `W1–W6`), `/mercato`, `/help` `[🌊 3.0]` e parser comandi Telegram (`poll_telegram_commands`). | Se eseguito come standalone (`main()`): loop ogni **15s** (`POLL_SECONDS = 15`). Come modulo: importato continuamente da `telegram_bot.py`, `wave2_trader.py`, `alpha_listener.py`. | `read_smart_dev_info`, `wave2_ui`, `daily_report`, `sys_commands`, `urllib`, `sqlite3`, `zoneinfo` | **Legge:** `memecoins.db` (RO), `paper_trades.db`, `wave2_w1..w6.db`, `wave2_ticks.db`, `alpha_calls.db`. **Scrive:** `paper_trades.db` (in standalone), `/dev/shm/jup_cache.db`, archivi backup. |
| **`telegram_bot.py`** (`paper-telegram.service`) | Servizio dedicato al long-polling dei comandi e delle callback inline Telegram. Delega il parsing e la generazione delle risposte a `paper_trader.poll_telegram_commands`. | Loop continuo con long-polling Telegram di **20s** (`poll_timeout=20`); sleep 2s su errore o DB assente. | `paper_trader`, `sqlite3` | **Legge:** `wave2_w1.db` (RO, passato come `pconn`), `memecoins.db` (via `detect_schema` e comandi). |
| **`tick_logger.py`** (`paper-tick-logger.service`) | Registra serie temporali ad alta frequenza (tick ogni 30s) per tutte le posizioni attualmente `OPEN` nei wallet `W1`–`W6`, interrogando l'API batch di DexScreener (chunk da 25 token) con logica di retry e timeout 15s. | Loop ogni **30s** (`INTERVAL_SEC = 30.0`). | `wallets_config` (`PAPER_DBS`), `tg_alerts`, `urllib.request`, `sqlite3` | **Legge:** `wave2_w1..w6.db` (RO). **Scrive:** `wave2_ticks.db` (`ticks`). |
| **`alpha_listener.py`** (`alpha-listener.service`) | Client userbot Telethon che ascolta una chat Telegram specifica (`ALPHA_CHAT_ID`), estrae mint Solana dai messaggi (finestra dedup 6h), attende 3s (`LATENCY_DELAY_SEC`) poi interroga in parallelo Jupiter (quote su ~20€ / `21.6` USDC), DexScreener e RugCheck. Traccia i moltiplicatori fino a 24h e invia alert Telegram sulle call dei `TOP_CALLERS` e sui milestone (`2x`, `3x`, `5x`, `10x`). | Event-driven su `events.NewMessage` + task asincrono `tracker_loop` ogni **60s**. | `telethon`, `paper_trader` (`jupiter_quote`, `send_telegram`), `asyncio`, `sqlite3` | **Legge:** `alpha.env`. **Scrive:** `alpha_calls.db` (`calls`). |
| **`observe_smart_and_devs.py`** (`smart-observe.service` / `smart-observe.timer`) | Script di sola osservazione (non genera segnali operativi né tocca `W1–W6`). Interroga Helius API (con failover automatico tra chiavi) per le ultime 25 tx `SWAP` degli 11 `smart_wallets` con `status='ACTIVE'`, salva i nuovi mint in `smart_signals` e mappa i deployer in `dev_profiles` usando RPC Solana standard. | Esecuzione **one-shot** (`run_cycle()`) schedulata ogni **10 minuti** da `smart-observe.timer`. | `requests`, `sqlite3` | **Legge:** `.env`, `memecoins.db`. **Scrive:** `memecoins.db` (`smart_signals`, `dev_profiles`). |
| **`discover_smart_wallets.py`** | Utility CLI on-demand per l'analisi dei top runner in `memecoins.db`. | Esecuzione manuale **on-demand** via CLI (`argparse`). | `observe_smart_and_devs`, `urllib.request`, `sqlite3` | **Legge:** `.env`, `memecoins.db` (RO). |
| **`market_context_collector.py`** | Raccoglie prezzo e variazioni (`15m`, `1h`, `24h`) di `BTCUSDT` e `SOLUSDT` da `data-api.binance.vision` e l'indice Fear & Greed da `api.alternative.me/fng/`. | Esecuzione **one-shot** (`main()`, invocata da `market-context.service` / timer). | `urllib.request`, `sqlite3` | **Scrive:** `memecoins.db` (`market_context`). |
| **`bot_watchdog.py`** | Watchdog di sistema: verifica che i 4 servizi core (`memecoin-collector`, `wave2-trader`, `paper-telegram`, `paper-tick-logger`) siano `active`, controlla che l'ultimo snapshot in `memecoins.db` non sia più vecchio di 300s e verifica spazio disco `< 85%`. | Esecuzione **one-shot** (schedulata via cron/timer esterno). | `tg_alerts`, `subprocess`, `shutil`, `sqlite3` | **Legge:** `memecoins.db` (RO), stato `systemd`. **Scrive:** `/tmp/bot_alert_state.json`. |
| **`wallets_config.py`** | Modulo di configurazione centralizzata dei **6 wallet Wave 3.0** (`W1`–`W6`), con icone, label, path DB (`wave2_w1.db`..`wave2_w6.db`), flag `notify` e `tick_offset` (`0`, `200000`..`600000`). Espone `WALLETS`, `WALLET_DB_NAMES`, `PAPER_DBS`. | Importato a runtime (nessun loop). | `os` | Nessun I/O diretto. |
| **`wave2_ui.py`** | Modulo UI per la formattazione HTML dei messaggi Telegram di **Wave 3.0**: riepilogo portafogli (`/wallet`), posizioni aperte live con prezzi DexScreener e tag strategia/Moonbag (`/open`), schede statistiche globali o giornaliere (`/stats`), storico paginato (`/storico`) e confronto A/B Breakout (`W1 vs W2`), Frenzy Moonbag (`W3 vs W6`) e Frenzy indipendenti (`W4`, `W5`) (`/compare`). | Chiamato on-demand da `telegram_bot.py` (`paper_trader.py`). | `wallets_config`, `urllib.request`, `sqlite3` | **Legge:** `wave2_w1..w6.db` (RO), API DexScreener. |
| **`daily_report.py`** | Costruisce il report `/daily [data] [grad]` con statistiche sui token entrati in `memecoins.db` nel giorno selezionato (Europe/Rome). | Chiamato on-demand da `paper_trader.poll_telegram_commands`. | `wallets_config`, `sqlite3`, `statistics`, `zoneinfo` | **Legge:** `memecoins.db` (RO), `wave2_w1..w6.db` (RO). |
| **`sys_commands.py`** | Implementa i comandi Telegram di diagnostica e amministrazione in sola lettura: `/disk`, `/status`, `/health`, `/logs`, `/schema`, `/sql`, `/alpha` e `/lat`. | Chiamato on-demand da `paper_trader.poll_telegram_commands`. | `subprocess`, `shutil`, `glob`, `sqlite3` | **Legge:** `memecoins.db`, `wave2_ticks.db`, `alpha_calls.db`, `wave2_w1..w5.db`, `wave2_latency.db`, `/dev/shm/jup_cache.db` (tutti RO). |
| **`read_smart_dev_info.py`** | Utility in sola lettura (`?mode=ro`) per interrogare `smart_signals`, `smart_wallets`, `dev_profiles` e `snapshots` su `memecoins.db` (`/coin` e `/smart`). | Chiamato on-demand da `paper_trader.py`. | `sqlite3` | **Legge:** `memecoins.db` (RO). |
| **`tg_alerts.py`** | Sistema centralizzato di alerting Telegram con cooldown per chiave e notifiche di recovery (`send_alert`, `clear_alert`). | Importato da `bot_watchdog.py`, `collector.py`, `tick_logger.py`, `wave2_trader.py`. | `requests`, `subprocess`, `json` | **Legge:** `paper.env`, `.env`, `config.env`, `bot.env`. **Legge/Scrive:** `/tmp/bot_alert_state.json`. |

---

## 2. Dettaglio Strategie e Logiche dei Wallet (V1 vs Wave 3.0: W1–W6)

### 2.1 Strategia V1 (`paper_trader.py`)

* **Segnale N1T (`check_n1_signal`):**
  * Serie di snapshot nelle ultime 4 ore con almeno **4 punti** (`len(series) >= 4`), freshness `<= 180s`.
  * Filtri minimi: `liq >= $3,000`, `vol5 >= $500`, `txns5 >= 5`, `avg_trade >= $40.0`, `buy_ratio >= 0.65`, breakout `last["px"] > prev_max * 1.01`.
* **Gestione Quote e Uscita:**
  * Hold fisso `1800s` (30m), `INITIAL_BUDGET_EUR = 150.0€`, `TRADE_SIZE_EUR = 20.0€`, `FIXED_FEE_EUR = 0.30€`, `FALLBACK_FRICTION = 0.06` (6%), `EUR_USD = 1.08`.

---

### 2.2 Strategia Wave 3.0 (`wave2_trader.py` e `wallets_config.py`)

Tutti i 6 wallet partono con `START_CAPITAL = 1000.0€` ciascuno, size fissa `10€`, usano esclusivamente quote Jupiter reali (`use_cache=False`) con filtro round-trip anti-honeypot (`MAX_ROUNDTRIP_LOSS = 0.18`) e registrano controlli di latenza asincroni a +2s/+3s in `wave2_latency.db`.
I vecchi preset `W1–W5` di Wave 2.4 sono stati rimossi in seguito all'audit out-of-sample; l'architettura **Wave 3.0** concentra il capitale su **2 varianti Breakout** e **4 varianti Frenzy**.

#### Tabella Riassuntiva Wallet W1–W6

| Wallet | Nome Wave 3.0 | Size | Hold | Motore Ingresso | Uscita Anticipata / Moonbag *(con conferma Jupiter)* |
| :--- | :--- | :---: | :---: | :--- | :--- |
| **💎 W1** | `Breakout Core` | `10€` | `30m` (1800s) | `N1` + SecOK + `Liq $25k–$60k` + `AvgTx <= $300` + `Age <= 15m` | `SL_25` (`-25%`) + `BE_50` (arm `+50%`, floor `+5%`) |
| **🛡️ W2** | `Breakout Clean` | `10€` | `30m` (1800s) | Come `W1` + `Vol5/Liq >= 1.0` + `BuyR <= 85%` | `SL_25` (`-25%`) + `BE_50` (arm `+50%`, floor `+5%`) |
| **🔥 W3** | `Frenzy Trail25` | `10€` | `15m` (900s) | `check_frenzy_signal`: `DP <= 3m`, `BR 55–75%`, `MC <= $100k` | `SL_20` (`-20%`) + `TRAIL_25` (arm `+35%`, dd `-25%`) |
| **🎯 W4** | `Frenzy Sniper` | `10€` | `15m` (900s) | `check_frenzy_signal`: `DP <= 5m`, `BR >= 60%`, `V/L >= 2x`, `MC <= $120k` | Solo `SL_20` (`-20%`) + `TIME_15M` (no Trailing) |
| **⚡ W5** | `Frenzy Raw` | `10€` | `15m` (900s) | `check_frenzy_signal`: **No DP**, `BR >= 60%`, `V/L >= 3x`, `MC <= $120k` | `SL_20` (`-20%`) + `TRAIL_25` (arm `+35%`, dd `-25%`) |
| **🌙 W6** | `Frenzy Moonbag` | `10€` | `15m` → `6h` | Identico a `W3` (`DP <= 3m`, `BR 55–75%`, `MC <= $100k`) | `SL_20` (`-20%`); su `TRAIL_25`/`TIME_15M` in profitto vende **75%** (`MB75`) + **25%** libero fino a `6h` (`TIME_6H`) |

#### Condizioni di Ingresso e Filtri Specifici

1. **Motore Breakout (`W1` Core + `W2` Clean):**
   * **Segnale N1:** `pt.check_n1_signal` (≥4 snapshot, freshness ≤180s, `px > prev_max * 1.01`, `buy_ratio >= 0.65`, `avg_trade >= $40`).
   * **Tetti anti-rug e anti-pool piatte:** **`$25,000 <= liq <= $60,000`** e **`avg_trade <= $300`**, `age <= 15.0m`, `mint_revoked` e `freeze_revoked` entrambi attivi (`SecOK`).
   * **Estensione `W2` (Clean):** richiede in aggiunta **`vol5 / liq >= 1.0`** e **`buy_ratio <= 0.85`**.

2. **Motore Frenzy condiviso (`check_frenzy_signal` — `W3`, `W4`, `W5`, `W6`):**
   * **Base comune:** `source` in `('pumpfun_grad', 'pumpswap')`, freshness `<= 120.0s`, `age <= 30.0m`, `liq >= $10,000`, `vol5 >= $15,000`, `txns5 >= 150`, `avg_trade` in `$20–$120`, `liq / mc <= 1.0`, momentum immediato (`cur_px > prev_px`), `mint_revoked != 0`, `freeze_revoked != 0`, `rugcheck_score <= 15.0`, assenza flag RugCheck tossici (`"low liquidity"`, `"copycat token"`, `"creator history of rugged"`).
   * **`W3` & `W6`:** `dex_paid == True` con `0 <= (ts - dp_ts) <= 180s` (`DP <= 3m`), `buy_ratio` in `0.55–0.75`, `mc <= $100,000`.
   * **`W4` (Sniper):** `dex_paid == True` con `0 <= (ts - dp_ts) <= 300s` (`DP <= 5m`), `buy_ratio >= 0.60`, `vol5 / liq >= 2.0`, `mc <= $120,000`.
   * **`W5` (Raw):** nessun vincolo `dex_paid`, `buy_ratio >= 0.60`, `vol5 / liq >= 3.0`, `mc <= $120,000`.

#### Gestione Uscite Live, Moonbag e Protezioni

Tutte le uscite anticipate innescate dai prezzi di DexScreener (`px_map`, polling ogni 2s) passano attraverso conferma obbligatoria su **Jupiter** (`_confirm_jup_sl_pct`, `use_cache=False`).

* **Breakout (`maybe_sl_breakout` — `W1`, `W2`):**
  * `BE_50`: arm a `+50%` (`1.50x`) confermato su Jupiter; se scende `<= +5%` (`1.05x`), chiude con `BE_50`.
  * `SL_25`: se `<= -25.0%` confermato su Jupiter, chiude con `SL_25`. Altrimenti chiude a `TIME_30M`.
* **Frenzy (`maybe_sl_frenzy` — `W3`, `W4`, `W5`, `W6`):**
  * `SL_20`: se `<= -20.0%` confermato su Jupiter, chiude con `SL_20`.
  * `TRAIL_25` (`W3`, `W5`, `W6`): arm a `+35%` (`1.35x`) confermato su Jupiter; chiude con `TRAIL_25` al drawdown `<= -25.0%` dal picco. `W4` disabilita il trailing (`use_trail=False`) e tiene fino a `TIME_15M`.
  * **Moonbag `W6` (`_try_moonbag_75` / `_apply_moonbag_75`):** se su `TRAIL_25` o `TIME_15M` la quote Jupiter sul 75% dei token è in profitto (`jup_px > entry_px`), vende il **75%**, imposta `t1_done = 1`, accredita `realized_eur` su `cash_eur` ed estende `exit_due_ts` a `entry_ts + 6h` (`HOLD_SECONDS_MOONBAG = 21600s`). Il 25% residuo rimane libero (senza SL/Trail) fino a `TIME_6H`.
* **Protezioni invariate:** Circuit Breaker in modalità shadow (`circuit_breaker_events`), retry/backoff su `close_full_position` (`*_RUG` / `*_DEXFB`), lock di singola istanza (`wave2_trader.lock`), transazioni atomiche `_wallet_tx` (`BEGIN IMMEDIATE`).

---

## 3. Architettura Database SQLite e Cache

Tutti i DB persistenti usano `PRAGMA journal_mode=WAL;`. La separazione tra I/O di rete (HTTP/WebSocket) e I/O disco (SQLite) è rigorosa per evitare `database is locked`.

| Database / Cache | Tabelle principali (e indici) | Chi Scrive (Writers) | Chi Legge (Readers) | Note |
| :--- | :--- | :--- | :--- | :--- |
| **`memecoins.db`** | `tokens` (`top10_clean_pct`, `insiders_detected`, `insider_pct`, `dex_paid`, `first_dex_paid_utc`, `has_boost`, `latest_holder_count`);<br>`snapshots` (`price_usd`, `liquidity_usd`, `volume_m5`, `buys_m5`, `sells_m5`, `age_minutes`, `holder_count`, `real_holder_count`);<br>`market_context`, `smart_wallets`, `smart_signals`, `dev_profiles`. | • `collector.py`<br>• `market_context_collector.py`<br>• `observe_smart_and_devs.py` | Tutti gli altri moduli (`?mode=ro`) | `collector.py` esegue tutte le fetch in memoria prima dell'`executemany` + `commit`. |
| **`wave2_w1.db` .. `wave2_w6.db`** | `state` (`cash_eur`); `positions` (`t1_done` usato su `W6` per `MB75`); `circuit_breaker_events`. | • `wave2_trader.py` (unico writer via `_wallet_tx`) | `wave2_ui.py`, `tick_logger.py`, `daily_report.py`, `sys_commands.py`, `telegram_bot.py`, `paper_trader.py` (`?mode=ro`) | Storico Wave 2.4 archiviato in `archive_wave24/`. |
| **`paper_trades.db`** *(V1)* | `state`, `positions`. | • `paper_trader.py` (standalone V1) | `paper_trader.py` | — |
| **`wave2_ticks.db`** | `ticks` (`pos_id`, `token`, `ts_sec`, `entry_px`, `price_usd`, `liq_usd`, `vol5_usd`, `buys5`, `sells5`, `mc_usd`). | • `tick_logger.py` | `wave2_trader.py`, `paper_trader.py`, `sys_commands.py` (`?mode=ro`) | `pos_id = tick_offset + id` (`0`..`600000`). |
| **`wave2_latency.db`** | `latency_logs` (`wallet`, `pos_id`, `side`, `q0_*`, `q3_*`, `slippage_3s_pct`). | • `wave2_trader.py` (`LAT_LOCK`) | `sys_commands.py` (`/lat`, `?mode=ro`) | Include `BUY`, `SELL` e `MB75`. |
| **`alpha_calls.db`** | `calls` (`call_ts`, `sender_username`, `mint`, `entry_*`, `m5_mult`..`h24_mult`, `peak_mult`). | • `alpha_listener.py` | `sys_commands.py`, `paper_trader.py` (`?mode=ro`) | — |
| **`/dev/shm/jup_cache.db`** | `quote_cache`, `quote_metrics`. | • `paper_trader.py` | `paper_trader.py`, `sys_commands.py` (`/health`) | RAM tmpfs, TTL 6s. |

---

## 4. Configurazione e Variabili d'Ambiente

* **File `.env`:** `paper.env`, `.env`, `config.env`, `bot.env`, `jup.env`, `alpha.env`.
* **Chiavi credenziali:** `TG_BOT_TOKEN`, `TG_CHAT_ID`, `JUP_API_KEY`, `HELIUS_API_KEY`, `HELIUS_API_KEY_2`, `TG_API_ID`, `TG_API_HASH`, `TG_STRING_SESSION`, `ALPHA_CHAT_ID`.
* **Parametri operativi:** `SOURCE_DB`, `PAPER_DB`, `WAVE2_LOCK_PATH`, `EUR_USD`, `INITIAL_BUDGET_EUR`, `TRADE_SIZE_EUR`, `FIXED_FEE_EUR`, `FALLBACK_FRICTION`, `HOLD_SECONDS`, `POLL_SECONDS`, `COLLECTOR_STALE_SECONDS`.

---

## 5. Comandi Rapidi di Manutenzione e Debug (VM di Produzione)

```bash
# Controllo sintassi Python
cd /home/azureuser/memecoin_bot && /home/azureuser/memecoin_bot/venv/bin/python -m py_compile *.py

# Verifica rapida W1-W6 in sola lettura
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

# Riavvio servizi core Wave 3.0
sudo systemctl restart memecoin-collector paper-tick-logger wave2-trader paper-telegram
```

### Comandi Telegram operativi (`paper-telegram.service`)
* **Monitoraggio Wallet & Strategia:** `/wallet`, `/open`, `/stats`, `/compare`, `/storico`, `/help`
* **Analisi Token & Mercato:** `/coin <mint|simbolo>`, `/daily [oggi|ieri|YYYY-MM-DD] [grad]`, `/mercato`, `/smart`, `/alpha [top|N]`
* **Diagnostica & Sistema:** `/status`, `/health`, `/disk`, `/lat`, `/logs <collector|wave2|telegram|ticks|market|alpha>`
* **Query & Amministrazione:** `/schema <db> [tabella]`, `/sql <db> SELECT ...`, `/backup`, `/restart`