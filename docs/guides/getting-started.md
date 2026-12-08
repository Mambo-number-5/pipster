# Getting Started

> Guida operativa per avviare Pipster in locale o in un ambiente di sviluppo.
> Per l'architettura: `docs/architecture/overview.md`.
> Per l'ingestion engine: `ingestion.md`.
> Per i client exchange: `exchanges/<exchange>/`.

## 1. Prerequisiti

| Componente     | Versione minima | Note                                                    |
| -------------- | --------------- | ------------------------------------------------------- |
| Python         | 3.11            | `asyncio.Task`, `X` or `Y` union types                  |
| Docker         | 24.x            | Compose v2 (`docker compose`, non `docker-compose`)     |
| Docker Compose | 2.20            | `stop_grace_period`, `profiles`                         |
| Redis          | 7.x             | Immagine `redis/redis-stack-server` (include RedisJSON) |

**Non serve** installare Python o Redis sull'host: tutto gira in Docker. Il devcontainer (`.devcontainer/devcontainer.json`) fornisce l'ambiente di sviluppo completo (Python, estensioni VS Code, debugger).

## 2. Clonare e preparare

```bash
git clone <repo>
cd pipster
cp .env.example .env
```

Apri `.env` e compila le sezioni descritte in §3.

**Struttura del repository** (semplificata):

```text
pipster/
├── core/                       # layer agnostici
│   ├── base_ingestion.py       # BaseIngestionWorker
│   ├── http_client.py          # AsyncHttpClient
│   ├── ws_client.py            # AsyncWsClient
│   ├── rate_limiter.py         # RateLimitManager + ResilientRateLimiter
│   ├── models.py               # Candle, Liquidation
│   └── exceptions.py           # eccezioni condivise
├── exchanges/                  # adapter exchange-specifici
│   └── bitget/
│       ├── main.py             # ← bootstrap, entry point
│       ├── bitget_rest.py
│       ├── bitget_ws.py
│       └── ingestion.py        # BitgetIngestionWorker
├── tests/
│   ├── unit/                   # logica pura, mock
│   ├── integration/            # Redis reale, client mockati
│   └── contract/               # contro endpoint reali (opt-in)
├── docker/
│   └── bot.Dockerfile
├── docker-compose.yml
├── docker-compose.override.yml
├── .env
├── .env.example
└── main.py                     # (rimosso: ora in exchanges/bitget/main.py)
```

## 3. Configurazione

### 3.1 `.env` — variabili comuni

Queste variabili sono **agnostiche**: valgono per qualunque exchange.

```env
# Mercato
SYMBOL=BTCUSDT
TIMEFRAME=1m
INST_TYPE=SPOT

# Ingestion
WARMUP_CANDLES=1000
RATE_LIMIT_EXPECTED_WORKERS=1
RATE_LIMIT_FALLBACK_SAFETY_FACTOR=0.8
RATE_LIMIT_FALLBACK_COOLDOWN_SEC=5.0

# Redis
REDIS_HOST=localhost
REDIS_PORT=6379
REDIS_DB=0

# Logging
PIPSTER_LOG_LEVEL=INFO
```

**`RATE_LIMIT_EXPECTED_WORKERS` è obbligatoria.** Senza, il bootstrap esce con exit 1 e messaggio esplicito. Vedi `core/rate-limiting.md` §4. In sviluppo (1 worker) metti `1`. In produzione, il numero di worker concorrenti che condividono il rate limiter (ADR-0004).

**Default nel codice**: `os.getenv("SYMBOL", "BTCUSDT")` etc. Se una variabile manca, il default vive nel codice, non nel `.env`. Il `.env` è la "mappa" di ciò che è configurabile.

### 3.2 Bitget

Aggiungi al `.env`:

```env
BITGET_API_KEY=bg_xxxxxxxxxxxxx
BITGET_API_SECRET=xxxxxxxxxxxxxxxx
BITGET_PASSPHRASE=xxxxxxxx
BITGET_DEMO=false
BITGET_MAX_CANDLES=1000
```

**Credenziali**:

- **Produzione**: pannello Bitget → API Key Management. Permessi **read-only** sono sufficienti per l'ingestion (endpoint pubblici non richiedono auth; le API key servono solo per il login WS privato, oggi non usato).
- **Demo**: pannello Bitget → switch a Demo mode → API Key Management → crea Demo API Key. Le chiavi demo funzionano solo con `BITGET_DEMO=true`.

**Valori ammessi**:

| Variabile   | Valori                                                              | Note                                       |
| ----------- | ------------------------------------------------------------------- | ------------------------------------------ |
| `INST_TYPE` | `SPOT`, `USDT-FUTURES`, `COIN-FUTURES`, `USDC-FUTURES`              | Case-insensitive in ingresso, normalizzato |
| `TIMEFRAME` | `1m`, `3m`, `5m`, `15m`, `30m`, `1h`, `2h`, `4h`, `6h`, `12h`, `1d` | Mapping V3 automatico                      |

Valori fuori da questi insiemi causano `ValueError` all'avvio, con messaggio che elenca i valori ammessi. La fonte di verità è in `exchanges/bitget/ingestion.py` (`_INTERVAL_V3`, `_INST_TYPE_V3`).

**Nota su `BITGET_MAX_CANDLES`**: limite hard di Bitget V3 = 1000. Se imposti un valore maggiore, il client logga un WARNING e clampa a 1000.

### 3.3 Redis — host e porta

`REDIS_HOST=localhost` va bene per eseguire test da host (o dentro un devcontainer che espone la porta).

Nel `docker-compose.yml`, il servizio `ingestion` **sovrascrive** questa variabile con `REDIS_HOST=redis` (hostname del servizio nel network Docker).
Questo è l'unico caso di override nel compose: l'hostname dipende dall'orchestrazione, non dalla configurazione.

## 4. Avvio

### 4.1 Sviluppo (container di sviluppo con debugger)

```bash
docker compose up -d redis          # solo Redis
docker compose up -d bot            # devcontainer (sleep infinity)
```

Apri VS Code → "Reopen in Container" → seleziona `bot`. Il container `pipster_bot` diventa il tuo ambiente di lavoro: Python, estensioni, debugger.

Dal terminale integrato (dentro il container):

```bash
# Esegui i test
python -m unittest discover -s tests/unit -v

# Avvia l'ingestion manualmente
python -m exchanges.bitget.main
```

Per il debugger, seleziona il profilo **Debug current file** (o **Debug current test file**) in `launch.json` e premi F5 sul file desiderato.

### 4.2 Ingestion (container dedicato, senza devcontainer)

```bash
docker compose --profile ingest up -d
```

Il profilo `ingest` attiva il servizio `ingestion`. Comando eseguito:
`python -m exchanges.bitget.main`. Configurazione: `env_file: .env` + override `REDIS_HOST=redis`. Shutdown: `stop_grace_period: 30s`.

Log in tempo reale:

```bash
docker logs -f pipster_ingestion
```

### 4.3 Stop

```bash
docker compose --profile ingest stop ingestion     # graceful (SIGTERM)
docker compose --profile ingest down               # rimuove anche container
```

Il worker riceve `SIGTERM`, setta `stop_event`, chiude WS → REST → Redis nell'arco di 25s (limite `SHUTDOWN_TIMEOUT_SEC`). Se non basta, `SIGKILL` a 30s.

## 5. Verifica

### 5.1 Log di avvio

Attesi nell'ordine (con `PIPSTER_LOG_LEVEL=INFO`):

```text
Avvio ingestion: BTCUSDT 1m SPOT (demo=false, workers=1)
Warm-up: verifica stato per BTCUSDT 1m (spot)
Warm-up: nessuno storico in DB, scarico ultime 1000 candele
Warm-up: 1000 candele aggiunte (pagina di 1000)
Warm-up completato, avvio live
Sottoscrizione WS kline: spot / BTCUSDT / 1m
WebSocket connesso: wss://ws.bitget.com/v3/ws/public
```

Se il warm-up logga `Warm-up fallito, proseguo in modalità degradata`, il worker parte senza storico. Verifica l'errore specifico nel traceback successivo.

### 5.2 Redis: stream delle candele

```bash
docker exec -it pipster_redis redis-cli -n 0 \
    XRANGE stream:market:spot:BTCUSDT:1m - + COUNT 5
```

Atteso: 5 elementi con ID `{timestamp}-0` e campi `symbol`, `timestamp`, `open`, `high`, `low`, `close`, `volume_base`, `volume_quote`.

Verifica che i timestamp siano in ordine crescente e che le candele più recenti abbiano un timestamp vicino a "adesso" (entro pochi timeframe).

### 5.3 Redis: hash della candela live

```bash
docker exec -it pipster_redis redis-cli -n 0 \
    HGETALL live:market:spot:BTCUSDT:1m
```

Atteso: la candela in formazione, aggiornata a ogni tick WS. Il campo `timestamp` è l'inizio del timeframe corrente. `is_closed` è `0`.

Se l'hash è vuoto ma lo stream si popola, il WS potrebbe non ricevere tick in questo momento (mercato fermo). Normale.

### 5.4 Numero di candele

```bash
docker exec -it pipster_redis redis-cli -n 0 \
    XLEN stream:market:spot:BTCUSDT:1m
```

Con `MAXLEN 1000 approximate`, il valore oscilla intorno a 1000. Se cresce illimitato, `stream_maxlen` non è impostato correttamente.

## 6. Troubleshooting

### `RATE_LIMIT_EXPECTED_WORKERS non impostata`

Il `.env` non contiene la variabile. Aggiungi `RATE_LIMIT_EXPECTED_WORKERS=1`.
Vedi `core/rate-limiting.md` §4.

### `inst_type 'XYZ' non supportato`

`INST_TYPE` ha un valore fuori dall'elenco ammesso. Il messaggio di errore elenca i valori validi. Modifica il `.env`.

### `timeframe '7m' non mappato per V3`

Analogamente per `TIMEFRAME`. Bitget V3 non supporta 7m. I valori ammessi sono nella sezione §3.2.

### Warm-up fallito, "degraded mode"

Il worker parte ma senza storico. Cause comuni:

- **REST down**: `docker logs` mostra `ConnectionError` o timeout.
- **Simbolo inesistente**: `SYMBOL=BTCUSDTX` (typo). Bitget risponde `40034` (symbol not exist). Verifica il simbolo su Bitget.
- **`INST_TYPE` sbagliato**: `BTCUSDT` esiste sia su SPOT che USDT-FUTURES, ma se chiedi `COIN-FUTURES` per un simbolo che non esiste in quella categoria, Bitget risponde `40034`.

### WS connesso ma nessun messaggio

Il canale è `kline` per `INST_TYPE` e `SYMBOL` configurati. Se il simbolo è inattivo o il timeframe è molto lungo (1d), i tick possono arrivare raramente. Normale per coppie a bassa liquidità.

Se il mercato è attivo e non arriva nulla, verifica il log della subscribe:

```
Sottoscrizione WS kline: spot / BTCUSDT / 1m
```

Se `inst_type` o `interval` sono sbagliati, la subscribe fallisce lato server. Controlla che corrispondano a quanto Bitget si aspetta.

### Watchdog: "WebSocket disconnesso"

Dopo 3 check consecutivi (90s) di `is_connected == False`, il watchdog solleva `RuntimeError` e il container si riavvia. Cause:

- **Rete instabile**: `_reconnect_loop` non riesce a riconnettersi.
- **IP bannato da Bitget**: troppe connessioni in poco tempo (limite 300 connessioni/IP/5min). Verifica i log di Bitget.
- **Bug nel `_reconnect_loop`**: raro, ma possibile. Il riavvio del container è la mitigazione.

### `Duplicato/Out of order bloccato` a DEBUG

Normale. Accade dopo un restart del worker (gap fill ridondante) o quando una candela live viene ripushata dal server. Ignorabile.

### Il container si riavvia continuamente

`restart: unless-stopped` fa riavviare il container a ogni exit code diverso da 0. Controlla:

```bash
docker logs pipster_ingestion --tail 50
```

Le ultime righe dicono perché il processo è uscito. Errori comuni: `.env` incompleto, credenziali invalide (se `BITGET_DEMO=true` con chiavi di produzione, o viceversa), Redis non raggiungibile.

### Il devcontainer non parte

Il `devcontainer.json` monta `.vscode-server` da una directory host per evitare re-download del server ad ogni `docker compose down`. Se la directory non esiste o ha permessi errati:

```bash
mkdir -p .vscode-server
sudo chown -R $UID:$GID .vscode-server
```

Verifica `.gitignore` contenga `.vscode-server/` (non deve essere committata).

## 7. Test

### 7.1 Unit test

```bash
python -m unittest discover -s tests/unit -v
```

Non richiedono Redis né rete. Mock delle dipendenze esterne.

### 7.2 Integration test

```bash
python -m unittest discover -s tests/integration -v
```

Richiedono Redis su `REDIS_HOST:REDIS_PORT` (default `localhost:6379`), db 15
isolato. `flushdb` all'inizio e alla fine di ogni test. **Non** toccano il db 0
(dati di produzione).

### 7.3 Contract test (opt-in)

Verificano il formato delle risposte contro endpoint reali. Skippati di default:

```bash
BITGET_CONTRACT_TEST=1 python -m unittest discover -s tests/contract -v
```

Non girano in CI: dipendono dalla rete esterna. Eseguirli manualmente dopo modifiche ai client, o periodicamente per rilevare cambi di formato da parte di Bitget.

### 7.4 Test con debugger

Apri il file, seleziona in `launch.json`:

- **Debug current test file**: esegue il file unittest con breakpoint.
- **Contract test (current file)**: aggiunge `BITGET_CONTRACT_TEST=1`.

## 8. Prossimi passi

- **Architettura**: `docs/architecture/overview.md`
- **Ingestion engine**: `ingestion.md`
- **Layer trasporto**: `core/transport.md`
- **Rate limiting**: `core/rate-limiting.md`
- **Client Bitget**: `exchanges/bitget/bitget-rest.md`,
  `exchanges/bitget/bitget-ws.md`
- **ADR**: `docs/architecture/decisions/`
- **Roadmap**: `docs/roadmap.md`

## 9. Riferimenti

- Docker Compose: [profiles](https://docs.docker.com/compose/profiles/),
  [stop_grace_period](https://docs.docker.com/compose/compose-file/05-services/#stop_grace_period)
- Bitget API: [Quick Start](https://www.bitget.com/api-doc/common/intro),
  [WebSocket](https://www.bitget.com/api-doc/common/websocket-intro)
- Python asyncio: [loop.add_signal_handler](https://docs.python.org/3/library/asyncio-eventloop.html#asyncio.loop.add_signal_handler)

---

## Note sulla guida

**Struttura "agnostica + sezione exchange"**: §1-2 (§Prerequisiti, §Clonare), §4 (§Avvio), §5 (§Verifica), §6 (§Troubleshooting) sono **identici** per qualunque exchange. §3 ha sottosezioni per exchange (3.1 comune, 3.2 Bitget). Quando aggiungerai Bybit, inserisci §3.3 e §4.2 diventa "Avvio Bitget / Avvio Bybit" (comandi diversi per `-m exchanges.bitget.main` vs `-m exchanges.bybit.main`).

**Dove vengono le "inferenze dal codice"**: §3.2 (valori ammessi per `INST_TYPE` e `TIMEFRAME`) rimanda esplicitamente a `exchanges/bitget/ingestion.py` (`_INTERVAL_V3`, `_INST_TYPE_V3`). Se domani Bitget aggiunge un timeframe, la guida non va toccata — la fonte di verità è il codice, e la guida rimanda lì. Stesso pattern per `BITGET_MAX_CANDLES` (rimanda a `BitgetRestClient.__init__`).

**Troubleshooting come tabella di sintomi → causa → fix**: ogni voce è un errore reale che abbiamo visto o possiamo prevedere dai test/contract. Se in futuro ne emergono altri, si aggiungono qui.

```

```
