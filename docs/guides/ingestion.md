# Ingestion Engine

> Stato: completo per l'ingestion candele. Il worker per liquidations è in roadmap.
>
> Decisioni architetturali: ADR-0010 (lifecycle, ownership, graceful shutdown).
> Layer sottostanti: `core/transport.md`, `core/rate-limiting.md`.
> Exchange-specifico: `exchanges/bitget/bitget-rest.md`, `bitget-ws.md`.

## 1. Cos'è

L'ingestion engine è il sottosistema che porta i dati di mercato dall'exchange a Redis, con continuità e deduplicazione. Riceve candele da due fonti:

- **REST**: candele storiche, per popolare il database al primo avvio (warm-up) e per colmare buchi temporali durante il live (gap filling).
- **WebSocket**: candele live, pushate dall'exchange quando ci sono trade o a fine timeframe.

L'obiettivo non è "scaricare tutto": è garantire che lo stream Redis contenga **tutte le candele chiuse**, in ordine cronologico, senza duplicati, senza buchi.

## 2. Architettura a due livelli

```
┌─────────────────────────────────────────────────────────────────┐
│                    BitgetIngestionWorker                        │
│  (exchange-specifico: mapping V3, parsing WS, watermark)        │
└───────────────────────────────┬─────────────────────────────────┘
                                │ eredita
┌───────────────────────────────▼─────────────────────────────────┐
│                    BaseIngestionWorker                          │
│  (agnostico: warm-up, gap filling, push_to_redis, run)          │
└───────────────────────────────┬─────────────────────────────────┘
                                │ usa (iniettati)
┌───────────────────────────────▼─────────────────────────────────┐
│  Redis client  │  REST client  │  WS client  │  rate_limiter     │
└─────────────────────────────────────────────────────────────────┘
```

**`BaseIngestionWorker`** implementa la logica comune a ogni exchange:

- Ciclo `run()`: warm-up → live.
- `push_to_redis`: XADD con ID = timestamp, idempotente per costruzione.
- `process_live_candle`: routing hash/stream + gap detection.
- `_fill_gap`, `_warmup_storico`, `_fetch_and_push`: paginazione REST.
- Gestione dello stop (via `stop_event` iniettato).

**`BitgetIngestionWorker`** implementa i tre metodi astratti:

- `sync_time()`: allinea il clock al server Bitget.
- `fetch_historic_klines()`: chiama `BitgetRestClient.get_candles` e converte le righe V3 in `Candle`.
- `listen_websocket_stream()`: sottoscrive `kline` via `BitgetWsClient`, orchestra il lifecycle del WS con `asyncio.wait`, gestisce il parsing dei messaggi e il watermark.

Il base worker **non conosce Bitget**. Non sa cosa sia un `SubscribeReq`, un `WsEnvelope`, un `interval` V3. Riceve `rest_client` e `ws_client` iniettati e si limita a orchestrarli.

## 3. Ciclo di vita di un worker

```
                           ┌──────────────┐
                           │  Bootstrap   │  (exchanges/bitget/main.py)
                           │  crea le     │
                           │  risorse     │
                           └──────┬───────┘
                                  │ inietta
                           ┌──────▼───────┐
                           │ worker.run() │
                           └──────┬───────┘
                                  │
              ┌───────────────────┼───────────────────┐
              │                   │                   │
              ▼                   ▼                   ▼
      ┌──────────────┐    ┌──────────────┐    ┌──────────────┐
      │  WARM-UP     │    │  LIVE        │    │  SHUTDOWN    │
      │  (REST)      │───▶│  (WS)        │───▶│  (cleanup)   │
      └──────────────┘    └──────┬───────┘    └──────────────┘
                                 │
                                 ├──▶ process_live_candle()
                                 │      ├─ candle aperta → hash
                                 │      └─ candle chiusa → stream
                                 │
                                 └──▶ gap detection
                                        └─ _fill_gap() via REST
```

### 3.1 Warm-up

Prima di aprire il WebSocket, il worker controlla lo stato in Redis:

- **Redis vuoto** (`_get_last_redis_timestamp() == None`): scarica le ultime `warmup_candles` candele via REST (default 1000, max 1000 per Bitget V3) e le scrive nello stream. È il "bootstrap del database".
- **Redis popolato**: legge l'ultimo timestamp e chiama `_fill_gap(from_ts=last_ts)`. Scarica tutto ciò che manca dall'ultima candela in DB fino al presente. È il "recupero dopo un restart".

Se il warm-up fallisce (REST down, simbolo inesistente), il worker logga un WARNING e **prosegue in modalità degradata**: parte il live senza storico. Il gap successivo (quando arriva la prima candela live) riattiva il gap filling.
Non è il comportamento ideale, ma è meglio di un worker che non parte.

### 3.2 Live

Il worker sottoscrive il canale `kline` e riceve messaggi WS. Ogni messaggio è una `WsEnvelope` con `data` contenente una o più candele V3 (campi nominati: `start`, `open`, `high`, `low`, `close`, `volume`, `turnover`).

> Tra la callback WS e il consumer che scrive su Redis c'è una coda bounded (default 2000 messaggi, timeout 30s). Se Redis è lento, il producer rallenta (backpressure end-to-end). Se Redis è irraggiungibile e la coda si riempie, il worker crasha con `BackpressureTimeout` e il bootstrap riavvia.

Per ogni candela ricevuta, `BitgetIngestionWorker` la converte in `Candle` con `is_closed=False` (il WS non marca mai la chiusura; tocca al worker dedurla) e la passa a `_handle_kline`, che applica il **watermark**:

- Se la nuova candela ha `timestamp > _live_candle.timestamp`, la precedente è **chiusa**: la marca `is_closed=True`, la passa a `process_live_candle`, che la scrive nello stream.
- La nuova candela diventa la `_live_candle` corrente e viene scritta nell'hash come "live" (aggiornamento continuo, non storico).

Il meccanismo si basa sul fatto che Bitget pusha la stessa candela più volte durante la sua formazione (una volta per trade o ogni ~1s) con lo stesso `start`. Quando arriva una `start` diversa (la successiva), la precedente è chiusa.

> **Liveness a tre livelli.**
>
> | Meccanismo                                                       | Dove             | Rileva                                                    | Azione                                                      |
> | ---------------------------------------------------------------- | ---------------- | --------------------------------------------------------- | ----------------------------------------------------------- |
> | `ping_origin_protocol=True` (proto WS ping/pong)                 | `AsyncWsClient`  | TCP half-open                                             | Chiude socket → reconnect                                   |
> | `_silence_watchdog` (`silence_timeout`, 60s in `BitgetWsClient`) | `AsyncWsClient`  | **Session-level silence** (nessun frame, né dati né pong) | Chiude socket → reconnect                                   |
> | `_watchdog` (30s × 3 = 90s di `is_connected == False`)           | `BitgetWsClient` | Server irraggiungibile in modo persistente                | `WatchdogTriggeredError` → crash worker → restart container |
>
> `_silence_watchdog` è alimentato da **tutti** i frame in arrivo, non solo
> dalle candele. Con Bitget, `_ping_loop` invia `"ping"` ogni 30s e Bitget
> risponde `"pong"`; il pong aggiorna `_last_message_time` e tiene vivo il
> watchdog anche in assenza di dati (coppie illiquide). Il timeout scatta
> solo se **nessun frame** arriva per `silence_timeout` secondi.
>
> **Relazione con ADR-0013 (backpressure coda).** `put_timeout` (30s) < `silence_timeout` (60s) < watchdog (90s).
> Se il consumer è lento, `BackpressureTimeout` scatta prima della silence detection.
> Se il WS è muto, `_silence_watchdog` scatta prima del watchdog.
> I tre si escludono a vicenda nel caso reale.
>
> Vedi ADR-0010 (watchdog in `BitgetWsClient`, composizione trasporto/exchange).

### 3.3 Flush della candela live

Per coppie poco liquide, il server può non pushare tick per un intero timeframe. La `_live_candle` resterebbe "aperta" per sempre, e quella candela non finirebbe mai nello stream.

`_periodic_flush` (un task di background) ogni `min(tf_sec, 10)` secondi verifica:

```
if now >= _live_candle.timestamp + tf_ms:
    chiudi _live_candle, pusha, azzera
```

`now` è `last_server_ts` (dall'ultimo `ts` dell'envelope) se disponibile, altrimenti `get_synced_now_ms()` (clock del client REST, allineato al server). Questo garantisce che anche l'ultima candela di un mercato fermo arrivi nello stream.

### 3.4 Shutdown

Alla ricezione di `SIGTERM` (Docker `stop`) o `SIGINT`:

1. `main.py` setta `stop_event`.
2. `listen_websocket_stream` è in `await asyncio.wait([ws_task, stop_task])`: `stop_task` (che attende `stop_event`) termina, il worker cancella `ws_task`, chiama `ws_client.stop()`, esce.
3. `main.py` chiude le risorse in ordine LIFO (WS → REST → Redis).
4. Exit code 0 se tutto pulito, 1 se timeout/errore.

Il timeout è `SHUTDOWN_TIMEOUT_SEC = 25` secondi, sotto il
`stop_grace_period: 30s` di Docker. Se il worker non termina in 25s, il bootstrap forza la chiusura e `SIGKILL` a 30s chiude il container.

## 4. Il modello dati in Redis

Due strutture, due scopi.

### 4.1 Stream: candele chiuse

```
stream:market:{market_type}:{symbol}:{timeframe}
```

Esempio: `stream:market:spot:BTCUSDT:1m`.

Ogni elemento è una candela **chiusa**. La chiave del messaggio è il timestamp:

```
XADD stream:market:spot:BTCUSDT:1m 1690000000000-0 ...
```

L'ID di Redis è `{timestamp}-0`. Questo dà **idempotenza nativa**:

- Reinserire la stessa candela → Redis rifiuta con "ID specified in XADD is equal or smaller". Il worker cattura l'errore e ritorna 0 (duplicato).
- Inserire una candela più vecchia dell'ultima → stesso errore, scartata.

Nessuna logica di deduplicazione applicativa: si usa Redis come guardiano.

**`MAXLEN`**: `stream_maxlen` con `approximate=True` mantiene lo stream limitato (trimming O(1) invece di O(N)). Con 1000 candele su 1m copri ~16 ore di storia recente. Il cold layer (Fase D) archivierà tutto su Parquet/S3.

### 4.2 Hash: candela in formazione

```
live:market:{market_type}:{symbol}:{timeframe}
```

Esempio: `live:market:spot:BTCUSDT:1m`.

Contiene **una sola** candela: quella attualmente in formazione. Aggiornata con `HSET` a ogni tick WS. È volatile: se il worker muore, la live si perde.
Non è un problema: al restart, il warm-up ricostruisce lo stream e la live riparte dal primo tick successivo.

**Perché separare hash e stream?** Lo stream è "storia immutabile", l'hash è "stato corrente". I consumer downstream (strategie, risk manager) leggono lo stream per serie storiche e l'hash per "prezzo corrente". Se la live stesse
nello stream, ogni tick creerebbe una nuova entry e lo stream diventerebbe rumore.

## 5. Meccaniche del BaseIngestionWorker

### 5.1 `push_to_redis`

```python
await self.redis.xadd(
    name=self.redis_stream,
    fields=candle.to_redis_stream_fields(self.symbol),
    id=f"{candle.timestamp}-0",
    maxlen=self.stream_maxlen,
    approximate=self.stream_approximate,
)
```

Cattura `ResponseError` con "ID specified" → ritorna 0 (duplicato/out-of-order).
Successo → aggiorna `self.last_saved_timestamp` → ritorna 1.

`last_saved_timestamp` è la **cache in memoria** dell'ultimo timestamp salvato. Evita di leggere da Redis a ogni push. Viene inizializzata lazy da
`_get_last_redis_timestamp()` al primo `process_live_candle` (chiamata XREVRANGE con count=1).

### 5.2 `process_live_candle`

Riceve una candela e la instrada:

- **`is_closed=False`** → `HSET` sull'hash live. Nessuna logica di deduplicazione, l'ultimo tick vince.
- **`is_closed=True`** → controlla:

1. `last_saved_timestamp == 0` → leggi da Redis (prima volta).
2. `candle.timestamp <= last_saved_timestamp` → scarta (duplicato o out-of-order).
3. `candle.timestamp - last_saved_timestamp > tf_ms` → **gap**: c'è una candela mancante. Chiama `_fill_gap(from_ts=last_saved, to_ts=candle.ts)`.
4. Altrimenti: `push_to_redis`.

Il gap fill è **bloccante**: se il REST è lento, il live processing attende.
Non è un problema concreto (Bitget REST ~50ms, gap tipici di poche candele dopo un restart) ma è il motivo per cui C1 (backpressure) è in roadmap: con carichi alti servirà una coda bounded.

### 5.3 `_fill_gap`

Paginazione REST fino a colmare il gap:

```python
current_start = from_ts
for i in range(max_iterations=100):
    added, last_ts, page_len = await _fetch_and_push(current_start, limit, to_ts)
    if page_len == 0: break            # pagina vuota → fine
    if last_ts >= to_ts: break         # raggiunto il limite superiore
    if page_len < limit: break         # ultima pagina
    current_start = ((last_ts // tf_ms) + 1) * tf_ms   # prossima finestra
```

`_fetch_and_push` è il cuore:

```python
data = await retry_async(
    lambda: self.fetch_historic_klines(since_timestamp, limit),
    max_retries=5, base_delay=1.33,
)
data.sort(key=lambda c: c.timestamp)
for kline in data:
    if to_ts and kline.timestamp >= to_ts: break
    if since_timestamp and kline.timestamp <= since_timestamp: continue
    if not kline.is_closed: continue
    added += await self.push_to_redis(kline)
```

Pulisce i bordi (esclude il timestamp di `from_ts`, si ferma a `to_ts`),
salta candele aperte, ritorna `(added, last_ts, page_len)`.

### 5.4 `_warmup_storico`

```python
last_ts = await self._get_last_redis_timestamp()
if last_ts:
    await self._fill_gap(from_ts=last_ts, to_ts=None)   # recupera il gap
else:
    await self._fetch_and_push(since_timestamp=None, limit=self.warmup_candles)
```

`to_ts=None` significa "fino a quando il server restituisce pagine piene", cioè fino al presente. Il warm-up non ha un limite superiore esplicito: si ferma quando il REST non ha più dati.

Se qualcosa fallisce (REST, parsing), cattura l'eccezione, logga WARNING, prosegue. Il worker avvia il live anche senza storico.

## 6. Il contratto di sottoclasse

Per aggiungere un exchange, si implementano tre metodi:

```python
class XyzIngestionWorker(BaseIngestionWorker):

    async def sync_time(self) -> None:
        """Sincronizza il clock con il server dell'exchange."""

    async def fetch_historic_klines(
        self, since_timestamp: int | None = None, limit: int = 200,
    ) -> list[Candle]:
        """Scarica una pagina di candele, ordinate, come `Candle` chiuse."""

    async def listen_websocket_stream(self) -> None:
        """Sottoscrive il canale candele, orchestra il WS, gestisce stop_event."""
```

**Contratto `fetch_historic_klines`**:

- Ritorna `Candle` con `is_closed=True`.
- Ordinate per timestamp crescente (il base worker riordina comunque, ma è cortesia).
- Se la risposta è vuota, ritorna `[]` (non solleva).
- Se la risposta è malformata, scarta la riga e continua (non solleva).
- Il `limit` massimo è responsabilità del worker specifico (Bitget: 1000, clampato da `rest_client.max_candles_per_request`).

**Contratto `listen_websocket_stream`**:

- Sottoscrive e avvia il client WS.
- Attende `stop_event` (o il crash del WS).
- Al termine (normale o eccezione), chiude il client WS.
- Se il WS crasha con un'eccezione (watchdog, errore di rete), la propaga al chiamante (il base worker la lascia risalire a `run()`, che la propaga al bootstrap).

**Contratto `sync_time`**:

- Aggiorna l'offset interno del client REST (delegato: `await self.rest_client.sync_server_time()`).
- Idempotente: può essere chiamato più volte.

## 7. Specificità Bitget

Tutto ciò che è Bitget-specifico vive in `exchanges/bitget/`:

- **`bitget_rest.py`**: firma HMAC V3, clock sync NTP, errori business (40006/40008/40009/40725), rate limiter iniettato. Vedi `bitget-rest.md`.
- **`bitget_ws.py`**: login, subscribe, unsubscribe, routing, throttle 10 msg/s, watchdog 90s. Vedi `bitget-ws.md`.
- **`ingestion.py`**: `BitgetIngestionWorker`, con i mapping `_INTERVAL_V3` e `_INST_TYPE_V3`, parsing `WsEnvelope` → `Candle`, watermark.
- **`main.py`**: bootstrap (crea Redis, rate_limiter, client, worker; installa signal handler).

### 7.1 Mapping V3 (ADR-0007)

Un solo mapping per tutti i prodotti (spot, futures):

```python
_INTERVAL_V3 = {
    "1m": "1m", "3m": "3m", "5m": "5m", "15m": "15m", "30m": "30m",
    "1h": "1H", "2h": "2H", "4h": "4H", "6h": "6H",
    "12h": "12H", "1d": "1D",
}
_INST_TYPE_V3 = {
    "SPOT": "spot",
    "USDT-FUTURES": "usdt-futures",
    "COIN-FUTURES": "coin-futures",
    "USDC-FUTURES": "usdc-futures",
}
```

La distinzione V2 tra SPOT (`1min`) e futures (`1m`) è scomparsa in V3.

### 7.2 Parsing REST

`BitgetRestClient.get_candles` ritorna `list[list[str]]` con 7 elementi:
`[timestamp, open, high, low, close, base_vol, turnover]`. Sempre 7, per tutti i prodotti. `BitgetIngestionWorker.fetch_historic_klines` converte:

```python
Candle(
    timestamp=int(row[0]), open=float(row[1]), high=float(row[2]),
    low=float(row[3]), close=float(row[4]),
    volume_base=float(row[5]), volume_quote=float(row[6]),
    is_closed=True,   # REST V3 ritorna solo candele chiuse
)
```

Righe malformate (campi mancanti, `NaN`, `inf`) scartate con warning.
La validazione OHLC è in `Candle.is_valid()`.

### 7.3 Parsing WS

`WsEnvelope.from_json` estrae la busta. `_parse_kline_item` converte i campi nominati V3 (`start`, `open`, ..., `turnover`) in `Candle` con `is_closed=False`.
Stessa validazione di `Candle.is_valid()`.

### 7.4 Clock

`BitgetIngestionWorker.__init__` passa `clock=rest_client._clock.now_ms` al base worker. Questo significa che `get_synced_now_ms()` e `last_server_ts` usano il clock allineato al server Bitget, non `time.time()`. Coerenza tra
timestamp di candele e "adesso" per il flush.

## 8. Configurazione

Tutte le variabili da `.env` (lette da `exchanges/bitget/main.py`):

| Variabile                     | Default            | Descrizione                                  |
| ----------------------------- | ------------------ | -------------------------------------------- |
| `SYMBOL`                      | `BTCUSDT`          | Simbolo da tracciare                         |
| `TIMEFRAME`                   | `1m`               | Timeframe (`1m`, `5m`, `1h`, ...)            |
| `INST_TYPE`                   | `SPOT`             | Tipo strumento (`SPOT`, `USDT-FUTURES`, ...) |
| `BITGET_DEMO`                 | `false`            | Usa endpoint demo                            |
| `WARMUP_CANDLES`              | `1000`             | Candele di warm-up (max 1000)                |
| `RATE_LIMIT_EXPECTED_WORKERS` | **(obbligatoria)** | Numero worker (ADR-0004)                     |
| `REDIS_HOST`/`PORT`/`DB`      | —                  | Connessione Redis                            |
| `PIPSTER_LOG_LEVEL`           | `INFO`             | Livello log                                  |

`RATE_LIMIT_EXPECTED_WORKERS` è obbligatoria: l'assenza causa errore all'avvio con messaggio esplicito. Vedi `core/rate-limiting.md` §4.

## 9. Troubleshooting

| Sintomo                                               | Causa probabile                                    | Fix                                          |
| ----------------------------------------------------- | -------------------------------------------------- | -------------------------------------------- |
| `RATE_LIMIT_EXPECTED_WORKERS non impostata` all'avvio | Variabile mancante in `.env`                       | Aggiungi `RATE_LIMIT_EXPECTED_WORKERS=1`     |
| Warm-up fallito, "proseguo in modalità degradata"     | REST down, simbolo inesistente, clock sync fallito | Verifica log, controlla `SYMBOL`/`INST_TYPE` |
| WS connesso ma nessun messaggio                       | Canale errato (spot vs futures), simbolo inattivo  | Verifica `INST_TYPE` nel log della subscribe |
| Watchdog: "WebSocket disconnesso" dopo 90s            | `_reconnect_loop` non riesce a riconnettersi       | Rete, DNS, IP bannato da Bitget              |
| Stream vuoto, hash popolato                           | Le candele non si chiudono mai (tf troppo lungo?)  | Normale per tf alti, aspetta il flush        |
| `Duplicato/Out of order bloccato`                     | Restart del worker, gap fill ridondante            | Normale, ignorabile (DEBUG)                  |

## 10. Riferimenti

- Moduli: `core/base_ingestion.py`, `exchanges/bitget/ingestion.py`, `exchanges/bitget/main.py`
- Test: `tests/integration/core/test_baseingestion_engine.py`, `tests/unit/exchanges/bitget/test_bitget_ingestion.py`, `tests/integration/exchanges/bitget/test_bitget_ingestion_integration.py`
- ADR: ADR-0007 (clock sync + eccezioni), ADR-0008 (rate limiting), ADR-0010 (lifecycle, ownership, graceful shutdown), ADR-0013 (backpressure coda bounded)
- Guide: `core/transport.md`, `core/rate-limiting.md`, `exchanges/bitget/bitget-rest.md`, `exchanges/bitget/bitget-ws.md`
