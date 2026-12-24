## Dockerfile — ottimizzazione layer

Il Dockerfile è ottimizzato per il **layer caching**: le operazioni pesanti e stabili stanno in cima, quelle volatili in fondo.

- **`apt-get` in cima**: è il layer più pesante (~450 MB) e cambia raramente. Non viene rifatto se cambi solo il codice Python.
- **`--mount=type=cache,target=/root/.cache/pip`**: accelera le build successive. Se aggiungi una libreria al `requirements.txt`, scarica solo quella invece di riscaricare tutti i pacchetti.
- **`PIP_ROOT_USER_ACTION=ignore`**: silenzia i warning di sicurezza quando il container gira volutamente come root (vedi sotto per l'eccezione UID/GID).

## Gestione permessi — UID/GID e override

Su Linux, il container che gira come root crea file di proprietà di `root` sull'host (problemi di permessi in scrittura). Su Windows/macOS le variabili `UID`/`GID` non esistono e la direttiva `user: "${UID}:${GID}"` bloccherebbe l'avvio.

**Soluzione a file separati**:

- `docker-compose.yml`: pulito, agnostico rispetto al sistema operativo.
- `docker-compose.override.yml` (in `.gitignore`): inietta `user: "${UID}:${GID}"` solo localmente sulla macchina Linux di sviluppo.
- `.env` (in `.gitignore`): contiene `UID=1000` e `GID=1000` per mappare l'utente nativo dell'host dentro il container.
- `.devcontainer/devcontainer.json`: configurato con `"remoteUser": "root"` per consentire al debugger di VS Code di superare i vincoli di permessi e installare i componenti interni di debug.

Il Dockerfile crea l'utente `pipster` con UID/GID 1000 (`groupadd -g 1000`, `useradd -u 1000`), che è il default su Linux per il primo utente non-root.
Se il tuo UID/GID sono diversi, aggiorna `.env`.

## Graceful shutdown — `stop_grace_period`

Il servizio `ingestion` (e `bot` in produzione) ha:

```yaml
stop_grace_period: 30s
```

Docker invia `SIGTERM`, attende 30s, poi `SIGKILL`. Il worker ha `SHUTDOWN_TIMEOUT_SEC = 25s` (sotto il grace period di Docker) per chiudere WS, REST e Redis in ordine LIFO. Se non termina in 25s, il bootstrap forza la chiusura e `SIGKILL` a 30s chiude il container.

Vedi ADR-0010 (lifecycle, ownership, graceful shutdown) per il dettaglio delle decisioni.

## Persistenza Redis — volumi

Il volume `redis_data` è montato su `/data` nel container Redis. Il file di configurazione Redis usa `--appendonly yes` e `--save 60 1000` (snapshot ogni 60s se almeno 1000 chiavi cambiate). I dati sopravvivono a `docker compose down` (ma non a `down -v`, che rimuove i volumi).

Per l'ottimizzazione `vm.overcommit_memory` su host Linux, vedi `operations.md` §5.

## Configurazione e Logging

### Configurazione centralizzata (`core/config.py`)

`core/config.py` è l'unico punto in cui la configurazione dell'applicazione viene caricata e validata. Tutte le variabili sono dichiarate come campi `pydantic-settings` e validate **al boot**: se una è mancante o invalida, l'app non parte (fail-fast).

**Perché:** elimina gli `os.getenv()` sparsi, valida tipi e vincoli (`Literal`, `ge`/`le`, `pattern`) all'avvio invece che a runtime, e tratta i secret come `SecretStr` (non appaiono in log/repr/errori).

#### Uso

```python
# main.py, una sola volta
from core.config import load_settings

settings = load_settings()

# accesso tipizzato
symbol = settings.core.symbol        # str
port   = settings.redis.port         # int

# secret: get_secret_value() SOLO al punto di iniezione, mai in log
api_key = settings.bitget.api_key.get_secret_value()
```

#### Struttura

`Settings` è un `BaseModel` frozen con 5 sezioni. Ogni sezione ha un `env_prefix`; il nome della variabile in `.env` è `{PREFIX}{FIELD}` in maiuscolo.

| Sezione      | Prefix        | Campi                                                                         |
| ------------ | ------------- | ----------------------------------------------------------------------------- |
| `core`       | (nessuno)     | `SYMBOL`, `TIMEFRAME`, `INST_TYPE`, `WARMUP_CANDLES`, `LOG_LEVEL`, `LOG_JSON` |
| `redis`      | `REDIS_`      | `HOST`, `PORT`, `DB`, `SOCKET_TIMEOUT`, `SOCKET_CONNECT_TIMEOUT`              |
| `bitget`     | `BITGET_`     | `API_KEY`, `API_SECRET`, `PASSPHRASE`, `DEMO`, `PRIVATE`, `MAX_CANDLES`       |
| `rate_limit` | `RATE_LIMIT_` | `EXPECTED_WORKERS`, `SAFETY_FACTOR`, `COOLDOWN_SEC`                           |
| `queue`      | (nessuno)     | `QUEUE_MAXSIZE`, `PUT_TIMEOUT`                                                |

Esempi: `REDIS_HOST` → `settings.redis.host`; `BITGET_API_KEY` → `settings.bitget.api_key`; `QUEUE_MAXSIZE` → `settings.queue.queue_maxsize`.

#### Vincoli di validazione

- `TIMEFRAME` ∈ `{1m, 3m, 5m, 15m, 30m, 1h, 2h, 4h, 6h, 12h, 1d}`
- `INST_TYPE` ∈ `{SPOT, USDT-FUTURES, COIN-FUTURES, USDC-FUTURES}`
- `SYMBOL` matcha `^[A-Z0-9]+$` (no slash: `BTC/USDT` invalido, `BTCUSDT` corretto)
- `WARMUP_CANDLES` ∈ [0, 1000]
- `RATE_LIMIT_EXPECTED_WORKERS` **obbligatoria**, ≥ 1
- `BITGET_PRIVATE=true` richiede `BITGET_API_KEY`, `BITGET_API_SECRET`, `BITGET_PASSPHRASE` non vuote

#### SecretStr

`api_key`, `api_secret`, `passphrase` sono `SecretStr`. Il valore si accede con `.get_secret_value()` solo al punto di iniezione (creazione del client). Non appare mai in log, repr, traceback.

#### Tipo alias condivisi (Python 3.12+)

`Timeframe`, `InstType`, `LogLevel` sono `type X = Literal[...]` (PEP 695) in `core/config.py`. Riusali in funzioni e test che accettano questi valori:

```python
from core.config import Timeframe, InstType

def _make_settings(*, timeframe: Timeframe = "1m", inst_type: InstType = "SPOT"):
    ...
```

Senza alias, Pylance rifiuta `str` passato a `Literal[...]` (è il motivo del warning "Argument of type str cannot be assigned to parameter timeframe").

#### Aggiungere un nuovo campo

1. Aggiungi il campo alla sezione giusta in `core/config.py`:
   ```python
   # esempio: nuovo campo in CoreSettings
   max_retries: int = Field(default=3, ge=0)
   ```
2. Aggiungi la variabile in `.env.example` e `.env` (nome `{PREFIX}{FIELD}` in maiuscolo).
3. Usa `settings.{sezione}.{campo}` nel punto di consumo.

#### Test

`tests/unit/core/test_config.py` copre validazione, prefix isolation, caricamento da file `.env`, `SecretStr` masking, frozen. Usa `load_settings(_env_file=None)` per testare senza `.env` (legge solo env vars).

### Logging strutturato (`core/logging_setup.py`)

`core/logging_setup.py` è l'unico punto in cui il root logger viene configurato. I moduli usano solo `logger = logging.getLogger(__name__)` (o un nome stabile come `logging.getLogger("exchanges.bitget.main")`) e **mai** `logging.basicConfig()`.

**Perché:** configurazione centralizzata, scelta testo/JSON con un solo parametro, silenziamento controllato dei logger rumorosi.

#### Formati

| `LOG_JSON`        | Formato                                             | Uso                                 |
| ----------------- | --------------------------------------------------- | ----------------------------------- |
| `false` (default) | `2026-12-20 10:00:00 [INFO] module: message`        | Sviluppo, leggibilità               |
| `true`            | JSON one-line `{"ts": "...", "level": "INFO", ...}` | Produzione, aggregatori (Loki, ELK) |

JSON payload: `ts` (ISO 8601 UTC), `level`, `logger`, `message`, `module`, `func`, `line`. Opzionali: `exc` (se `exc_info`), `stack` (se `stack_info`). Extra via `extra={"k": v}` finiscono nel payload; valori non serializzabili sono convertiti con `repr()`.

#### Logger rumorosi

`asyncio`, `websockets`, `aiohttp`, `redis`, `urllib3` sono forzati a `WARNING`, indipendentemente dal livello del root. Un `INFO` del root non mostra il debug di aiohttp.

#### Uso

```python
# main.py, dopo load_settings()
from core.logging_setup import configure

configure(
    level=settings.core.log_level,
    json_format=settings.core.log_json,
)
```

`configure()` è idempotente con `force=True` (default): rimuove gli handler esistenti prima di aggiungerne uno nuovo. Utile nei test per ripartire da zero.

#### Lazy formatting

```python
logger.info("Avvio ingestion: %s %s %s", symbol, timeframe, inst_type)  # ✅
# NON: logger.info(f"Avvio ingestion: {symbol} {timeframe} {inst_type}")
```

Il formatter chiama `record.getMessage()`, che risolve i placeholder `%s`. La formattazione lazy evita di costruire stringhe inutili se il log è sotto il livello.

### Ordine di bootstrap in `main.py`

Regola: **`load_settings()` → `configure()` → tutto il resto**.

```python
async def main(...) -> int:
    settings = load_settings()              # 1. config validata
    configure(level=..., json_format=...)   # 2. logging pronto
    logger = logging.getLogger(...)         # 3. ora si può loggare
    logger.info("Avvio ...", ...)           # 4.
    redis_client = ...                      # 5. crea risorse
```

**Perché conta:**

- Se `configure()` viene chiamato dopo `load_settings()` ma prima dei componenti, i log dei componenti sono formattati correttamente.
- Se `configure()` viene chiamato dopo la creazione di un componente, i log di quel componente vanno al logger di default di Python (`WARNING:root:...`) e si confondono con quelli configurati.
- Se `load_settings()` fallisce (`ValidationError`), il logging non è ancora configurato: l'errore è stampato su stderr nel blocco `__main__`, non via logger.

#### Blocco `__main__`

```python
if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except ValidationError as e:
        print(
            f"Configurazione non valida:\n{e}\n"
            f"Vedi docs/guides/deployment.md per le variabili richieste.",
            file=sys.stderr,
        )
        sys.exit(1)
```

Cattura `ValidationError` e stampa un messaggio pulito su stderr (no traceback). Il traceback di pydantic è utile in sviluppo ma rumoroso in produzione.

#### Flag di `main()` (testabilità)

| Flag                      | Default | Effetto                                                                                           |
| ------------------------- | ------- | ------------------------------------------------------------------------------------------------- |
| `settings`                | `None`  | Se None, chiama `load_settings()` internamente                                                    |
| `stop_event`              | `None`  | Se None, crea un `asyncio.Event()` proprio                                                        |
| `install_signal_handlers` | `True`  | Installa SIGTERM/SIGINT via `loop.add_signal_handler`                                             |
| `configure_logging`       | `True`  | Chiama `configure()` con la config. I test passano `False` per non toccare il root logger globale |

### Riferimento variabili d'ambiente

| Variabile                      | Default      | Vincoli / Note                       |
| ------------------------------ | ------------ | ------------------------------------ |
| `SYMBOL`                       | `BTCUSDT`    | `^[A-Z0-9]+$`                        |
| `TIMEFRAME`                    | `1m`         | `Literal` (vedi sopra)               |
| `INST_TYPE`                    | `SPOT`       | `Literal` (vedi sopra)               |
| `WARMUP_CANDLES`               | `1000`       | [0, 1000]                            |
| `LOG_LEVEL`                    | `INFO`       | DEBUG/INFO/WARNING/ERROR/CRITICAL    |
| `LOG_JSON`                     | `false`      | `true` → `JsonFormatter`             |
| `REDIS_HOST`                   | `localhost`  |                                      |
| `REDIS_PORT`                   | `6379`       | [1, 65535]                           |
| `REDIS_DB`                     | `0`          | ≥ 0                                  |
| `REDIS_SOCKET_TIMEOUT`         | `10.0`       | > 0                                  |
| `REDIS_SOCKET_CONNECT_TIMEOUT` | `10.0`       | > 0                                  |
| `BITGET_API_KEY`               | `""`         | `SecretStr`                          |
| `BITGET_API_SECRET`            | `""`         | `SecretStr`                          |
| `BITGET_PASSPHRASE`            | `""`         | `SecretStr`                          |
| `BITGET_DEMO`                  | `false`      | `true` → endpoint demo               |
| `BITGET_PRIVATE`               | `false`      | `true` → richiede le tre credenziali |
| `BITGET_MAX_CANDLES`           | `1000`       | [1, 1000]                            |
| `RATE_LIMIT_EXPECTED_WORKERS`  | **required** | ≥ 1, vedi ADR-0004                   |
| `RATE_LIMIT_SAFETY_FACTOR`     | `0.8`        | (0, 1]                               |
| `RATE_LIMIT_COOLDOWN_SEC`      | `5.0`        | ≥ 0                                  |
| `QUEUE_MAXSIZE`                | `2000`       | ≥ 1, vedi ADR-0013                   |
| `PUT_TIMEOUT`                  | `30.0`       | > 0, vedi ADR-0013                   |

### Python 3.12

Il progetto richiede Python 3.12+ (upgrade da 3.11):

- `type Timeframe = Literal[...]` (PEP 695) — type alias moderni per `config.py`
- `LogRecord.taskName` escluso dal payload JSON (`_RESERVED_ATTRS` in `logging_setup.py`)
- Dockerfile: `FROM python:3.12-slim`
- `requirements.txt`: rigenerato con `pip freeze` **dentro** il container 3.12 (i wheel sono specifici per versione Python)

### Troubleshooting

| Sintomo                                                                   | Causa                                                              | Fix                                                                          |
| ------------------------------------------------------------------------- | ------------------------------------------------------------------ | ---------------------------------------------------------------------------- |
| `ValidationError: expected_workers — Field required` all'avvio            | `RATE_LIMIT_EXPECTED_WORKERS` assente                              | Aggiungi la variabile in `.env` (vedi ADR-0004)                              |
| `ValidationError: BITGET_PASSPHRASE obbligatoria con BITGET_PRIVATE=true` | `BITGET_PRIVATE=true` senza le tre credenziali                     | Imposta `BITGET_API_KEY`, `BITGET_API_SECRET`, `BITGET_PASSPHRASE`           |
| `LOG_JSON=true` ma log in testo                                           | `configure_logging=False` in `main()` o `configure()` non chiamato | Verifica che `configure()` sia invocato dopo `load_settings()`               |
| Log di `aiohttp` a livello DEBUG inondano l'output                        | root a DEBUG, `_NOISY_LOGGERS` non applicato                       | Verifica che `configure()` sia stato chiamato (non `logging.basicConfig`)    |
| Variabile in `.env` ignorata silenziosamente                              | Nome sbagliato (es. `PIPSTER_LOG_LEVEL` invece di `LOG_LEVEL`)     | Confronta con il riferimento sopra; `extra="ignore"` non segnala nomi errati |

## Healthcheck HTTP

Il worker espone due endpoint HTTP per healthcheck e visibilità:

| Endpoint      | Risposta                                                  | Uso                                      |
| ------------- | --------------------------------------------------------- | ---------------------------------------- |
| `GET /health` | 200 + `"healthy"`/`"degraded"` oppure 503 + `"unhealthy"` | Docker `HEALTHCHECK`, K8s liveness probe |
| `GET /status` | JSON `{"state": "...", "details": {...}}`                 | Debug umano (`curl`, browser)            |

### Stati

| Stato       | HTTP | Significato                                                  |
| ----------- | ---- | ------------------------------------------------------------ |
| `healthy`   | 200  | event loop alive, coda < 90%                                 |
| `degraded`  | 200  | event loop alive, coda ≥ 90% (backpressure imminente)        |
| `unhealthy` | 503  | event loop non risponde (deadlock) o `check_fn` ha sollevato |

Il check "event loop alive" è implicito: se `/health` risponde, l'event loop sta ciclando. Se il worker è in deadlock, il server HTTP non risponde e lo fa cadere il `timeout` del healthcheck.

### Chi chiama cosa

- **`/health`** → **automatismi** (Docker HEALTHCHECK, K8s liveness/readiness probe). Output testuale, minimal, consumato da un processo che decide up/down. **Non** usarlo per debug umano: non contiene `details`.

- **`/status`** → **umani** (on-call, operatore, trader). JSON dettagliato con contatori, stato CB, warmup, lag, clock offset. Pensato per essere letto con `curl | jq` durante un incident.

**Stesso `check_fn`**: entrambi chiamano `worker.is_healthy()` (via la composizione in `main.py`), quindi `state` e `http_status` sono identici.
La differenza è solo nel formato: `/health` ritorna `state` come stringa, `/status` ritorna `state` + `details`. Se `is_healthy()` dice `degraded`, entrambi rispondono 200 con stato `degraded`; se dice `unhealthy`, entrambi 503.

**Non** hanno chiamanti diversi in senso di logica di valutazione: chi chiama `/status` ottiene esattamente la stessa decisione healthy/unhealthy di chi chiama `/health`. Solo `/status` espone i dettagli.

**Monitor esterno (iniettato da `main.py`):**

| Campo            | Fonte                           | Descrizione                                                                                                                                                                                                                                                                                          |
| ---------------- | ------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `event_loop_lag` | `LoopLagMonitor.metrics_lag_ms` | Dict annidato: `max_lag_60s`, `mean_lag_60s`, `stddev_lag_60s`, `max_lag_300s`, `mean_lag_300s`, `stddev_lag_300s` (ms). Finestre: ultimi 60s / 300s. `mean`/`stddev` via Welford online. Se finestra non ha ancora abbastanza campioni → chiave assente (niente errori). Atteso: `max_lag_60s < 10` |

**LoopLagMonitor**: `main.py` avvia un `LoopLagMonitor` (default: campione ogni 2.5s, finestre 60s e 300s, `MAX_SAMPLES=1000` con clamping + warning se `interval_sec` troppo piccolo). `metrics_lag_ms` produce un dict `{max_lag_60s, mean_lag_60s, stddev_lag_60s, max_lag_300s, ...}` iniettato in `/status` via composizione (`_health_check()` in `main.py`), non nel worker: il monitor è infrastruttura di osservabilità, non logica di dominio.
Il worker non lo conosce.

### Configurazione

| Variabile     | Default | Descrizione                                    |
| ------------- | ------- | ---------------------------------------------- |
| `HEALTH_PORT` | `8080`  | Porta HTTP del server (0 = effimera, per test) |

Bind: `0.0.0.0` (K8s ready). In dev la porta è esposta all'host dal `docker-compose.override.yml` per debug (`curl localhost:8080/status`).

### Docker Compose

Solo servizio `ingestion` (non `bot` dev, che gira con `sleep infinity`):

```yaml
healthcheck:
  test:
    [
      "CMD",
      "python",
      "-c",
      "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health')",
    ]
  interval: 30s
  timeout: 5s
  start_period: 150s
  retries: 3
```

**Perché questi valori:**

- **`python -c` + `urllib.request`**: `python:3.12-slim` non ha `curl`. `urllib.request` è stdlib → zero dipendenze. `urlopen` su HTTP 503 solleva `HTTPError` → exit ≠ 0 → failure; su 200 → exit 0 → healthy.
- **`interval: 30s`**: tempo tra un check e il successivo (non dall'avvio). 30s = reattivo per un worker a ~1 candela/s, lento da non generare rumore su blip temporanei.
- **`timeout: 5s`**: se il comando `test:` non termina in 5s, Docker lo killa e registra failure. `urlopen` non ha timeout di default → senza questo, un event loop in deadlock bloccherebbe il check all'infinito.
- **`start_period: 150s`**: i fallimenti dentro questa finestra non contano per `retries`. Copre warm-up + gap fill dopo restart lungo (paginazione REST, rate limiter, latenza rete). Margine ampio sui casi peggiori.
- **`retries: 3`**: 3 fallimenti consecutivi dopo `start_period` → `unhealthy`. Tempo totale `150 + 3×30 = 240s` dal boot.
- **`127.0.0.1`** (non `localhost`): evita risoluzione DNS; sempre disponibile nel container.

### Cosa NON fa

**In Docker Compose, `healthcheck` non causa auto-restart.** Un container `unhealthy` è mostrato in `docker ps` ma non riavviato. `restart: unless-stopped` scatta solo su **exit del processo**, non su unhealthy.

Quindi in Compose l'healthcheck serve per **visibilità** (`docker ps` / `docker inspect`) e per `depends_on: condition: service_healthy` di eventuali servizi downstream. **L'auto-restart di un worker bloccato arriva solo con K8s** (liveness probe, D+). Il crash del WS (watchdog, ADR-0010) fa exit 1 → `restart: unless-stopped` riavvia: non dipende dall'healthcheck.

### Test manuale

```bash
# Dentro il container (verifica che il server risponda)
docker exec pipster_ingestion python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/health').read().decode())"
# → "healthy"

# Da host (dev, con override che espone la porta 8080)
curl http://localhost:8080/health
curl http://localhost:8080/status | jq

# Stato healthcheck visto da Docker
docker inspect --format='{{.State.Health.Status}}' pipster_ingestion
docker inspect --format='{{json .State.Health}}' pipster_ingestion | jq
```

### K8s (futuro, D+)

`/health` è già nel formato atteso da K8s:

```yaml
livenessProbe:
  httpGet:
    path: /health
    port: 8080
  initialDelaySeconds: 30
  periodSeconds: 30
  failureThreshold: 3
readinessProbe:
  httpGet:
    path: /health
    port: 8080
  periodSeconds: 10
```

Nessuna modifica lato worker: l'endpoint risponde con 200/503 come K8s si aspetta. `livenessProbe` (a differenza di Compose) **killa e ricrea** il pod su failure → è lì che l'auto-restart avviene.

### Cosa manca (C4)

- `/metrics` (Prometheus) — sarà lo stesso server, endpoint aggiuntivo. Predisposto: `HealthServer` monta su `web.Application()` dove `router.add_get("/metrics", ...)` è una riga.
- Alert su `degraded` persistente (C6).
