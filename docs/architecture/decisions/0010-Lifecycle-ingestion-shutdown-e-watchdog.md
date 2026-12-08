# ADR-0010: Lifecycle del worker — ownership delle risorse, graceful shutdown e watchdog

**Data**: 2026-11-11  
**Stato**: Accettato  
**Decisori**: [owner del progetto]

## Contesto

Il worker di ingestion (`BaseIngestionWorker` + sottoclassi) gira in un container Docker, orchestrato da `docker-compose`. Al momento attuale il worker:

1. **Crea da sé** la connessione Redis, dentro `run()`.
2. **Crea da sé** il rate limiter, con parametri Bitget-specifici (violazione SRP, già segnalata in A4).
3. **Non gestisce** `SIGTERM`/`SIGINT`. Quando Docker esegue `stop`, invia `SIGTERM`, attende 10 secondi, poi `SIGKILL`. Se il worker non chiude Redis entro 10s, il container viene ucciso senza cleanup: connessioni appese, stream Redis con messaggi pendenti, log di warning dal runtime.
4. **Dipende da un loop di riconnessione che non controlla**. `AsyncWsClient._reconnect_loop` è un task infinito. Se crasha per un bug non previsto, il worker resta in `await self._stop_event.wait()` per sempre, senza sapere che la connessione è morta.

Serve formalizzare le decisioni su chi crea/chiude le risorse, come si reagisce a `SIGTERM`, quanto tempo si concede al cleanup, e come ci si accorge che il WS è morto.

## Decisione

### 1. Ownership delle risorse

**Il bootstrap (`main.py`) crea e chiude tutte le risorse di lunga durata.** Il worker le riceve iniettate e non le chiude mai.

| Risorsa                                               | Chi crea                | Chi chiude                                        |
| ----------------------------------------------------- | ----------------------- | ------------------------------------------------- |
| `redis.Redis`                                         | bootstrap               | bootstrap                                         |
| `BitgetRestClient` (e la sua `aiohttp.ClientSession`) | bootstrap               | bootstrap                                         |
| `BitgetWsClient` (e il suo `_reconnect_loop`)         | bootstrap               | bootstrap                                         |
| `RateLimitManager` / `ResilientRateLimiter`           | bootstrap (via factory) | nessuno (stateless dal punto di vista del worker) |
| `BaseIngestionWorker`                                 | bootstrap               | bootstrap (via `run()` return)                    |

Il worker riceve le dipendenze già pronte:

```python
worker = BitgetIngestionWorker(
    symbol, timeframe, inst_type,
    redis_client=redis_client,
    rest_client=rest_client,
    ws_client=ws_client,
    stop_event=stop_event,
)
```

`BaseIngestionWorker.run()` **non chiude** il Redis che non ha aperto. Il `finally` di `run()` setta solo `stop_event`. Il cleanup delle risorse è nel `finally` del bootstrap:

```python
try:
    await worker.run()
finally:
    await rest_client.close()
    await ws_client.stop()
    await redis_client.aclose()
```

### 2. Gestione di `SIGTERM` e `SIGINT`

Il bootstrap installa gli handler con `loop.add_signal_handler`, che settano un `asyncio.Event` passato al worker:

```python
stop_event = asyncio.Event()

def _on_signal() -> None:
    logger.info("Segnale di stop ricevuto")
    stop_event.set()

for sig in (signal.SIGTERM, signal.SIGINT):
    loop.add_signal_handler(sig, _on_signal)
```

Il worker **non installa** handler propri. Controlla `stop_event` in `run()` e nei loop intern (`listen_websocket_stream` fa `await self._stop_event.wait()` invece di un `while self.running`).

Motivo: un solo punto di controllo dei segnali, coerente con `main.py`. Se più componenti installassero handler, il comportamento sarebbe imprevedibile (l'ultimo vince, o si sovrascrivono).

### 3. Timeout di shutdown

`docker-compose.yml` configura `stop_grace_period: 30s` per il servizio `ingestion`. Il timeout di default (10s) è troppo stretto per un sistema che deve:

1. Fermare il `_reconnect_loop` del WS.
2. Chiudere il socket WS (`await ws.close()`, può richiedere 1-2s).
3. Chiudere la sessione `aiohttp` (1-2s).
4. Chiudere Redis (1-2s).
5. Svuotare eventuali code pendenti.

Il bootstrap attende stop_event; quando è settato, applica asyncio.wait_for sulla fase di shutdown del worker (non sull'intera esecuzione). Se lo shutdown non termina in 30s, cancella il task del worker e chiude le risorse. Se anche quello non basta, `SIGKILL` a 35s.

Documentiamo che **`SIGKILL` dopo 35s è accettabile**: la perdita massima è 1 candela live (l'ultima ricevuta dal WS, non ancora confermata). Il warm-up è idempotente (su restart, `_get_last_redis_timestamp` recupera lo stato e `_fill_gap` colma il buco).

### 4. Watchdog del WebSocket

Il watchdog vive **nel `BitgetWsClient`**, non nel `BaseIngestionWorker`.

Motivo: il base worker è agnostico e non conosce il concetto di "connessione WS" — il worker potrebbe usare REST polling (futuro), o canali multipli. Il client WS è l'unico che sa:

- se il suo `_reconnect_loop` è vivo (`self._listen_task.done()`),
- se il socket è aperto (`self.is_connected`),
- da quanto tempo non riceve messaggi (già monitorato da `_silence_watchdog` per il ping, ma quello è interno alla connessione).

Il watchdog è un task dedicato nel `BitgetWsClient`:

```python
async def _watchdog(self) -> None:
    """Solleva un errore fatale se il client resta disconnesso troppo a lungo."""
    consecutive_failures = 0
    while self._running:
        await asyncio.sleep(self._watchdog_interval)   # 30s default
        if self._client.is_connected:
            consecutive_failures = 0
            continue
        consecutive_failures += 1
        logger.warning(
            "Watchdog WS: client disconnesso (consecutive=%d/%d)",
            consecutive_failures, self._watchdog_max_failures,
        )
        if consecutive_failures >= self._watchdog_max_failures:   # 3 di default
            logger.error("Watchdog WS: soglia superata, forzo crash del worker")
            raise RuntimeError("WebSocket disconnesso persistentemente")
```

Il task è lanciato in `start()` e cancellato in `stop()`. **L'eccezione sollevata dal watchdog fa terminare `run()`** del worker: il `finally` del bootstrap chiude le risorse, il container viene riavviato dal `restart: unless-stopped`.

Parametri:

- `_watchdog_interval = 30s` (frequenza dei check, coerente con il `ping_interval`).
- `_watchdog_max_failures = 3` (90s di silenzio prima di dichiarare il worker morto).

**90s è la soglia**: tollera un blip di 30-60s (che `_reconnect_loop` copre già), ma non un guasto silenzioso.

## Alternative considerate

### 1. Worker crea e chiude le proprie risorse (status quo)

**Pro**: il worker è autosufficiente, il bootstrap è minimale.

**Contro**: viola SRP (il worker sa di Redis, rate limiter, credenziali). Impedisce il testing (mock richiederebbe monkey-patching del costruttore). Rende impossibile condividere Redis tra più componenti (es. ingestion + strategy nello stesso processo).

**Scartata**.

### 2. Ogni componente installa il proprio signal handler

**Pro**: ogni componente reagisce in modo indipendente.

**Contro**: `loop.add_signal_handler` è singleton per segnale: l'ultimo registrato vince. Comportamento imprevedibile. Inoltre `signal.signal` (sync) e `loop.add_signal_handler` (async) non sono intercambiabili. Complessità senza beneficio.

**Scartata**.

### 3. Watchdog nel `BaseIngestionWorker`

**Pro**: un solo posto per tutti i worker.

**Contro**: il base worker dovrebbe conoscere un'interfaccia `is_connected()` che non tutti i worker potrebbero avere (es. REST polling). Aggiungerebbe un metodo astratto "opzionale", che non è una buona astrazione. Inoltre il watchdog WS-specifico dipende da `_reconnect_loop`, dettaglio del client WS.

**Scartata**: il watchdog è una proprietà del client WS, non del worker.

### 4. Timeout di shutdown a 10s (default Docker)

**Pro**: nessuna configurazione aggiuntiva.

**Contro**: 10s non bastano per chiudere socket WS (timeout di rete), sessione aiohttp, Redis. Il container verrebbe ucciso con `SIGKILL` mentre le chiusure sono in corso, lasciando connessioni zombie lato server (Bitget le conta nei 300/5min per IP, e le può accumulare).

**Scartata**: 30s con margine (25s di attesa + 5s di kill grace) è il minimo sicuro.

### 5. Watchdog con intervallo = `max_reconnect_delay` (150s)

**Pro**: coerente con il backoff massimo del client.

**Contro**: 150s × 3 = 450s (7.5 min) prima di dichiarare il worker morto. Troppo lento per un container in produzione: 7 minuti di dati persi prima che un health check lo rilevi. Inoltre `max_reconnect_delay` è un parametro del loop di riconnessione, non del watchdog: usarli accoppiati confonde due responsabilità.

**Scartata**: 30s × 3 = 90s è la soglia empirica ragionevole.

## Conseguenze

**Positive**

- **SRP rispettato**: il worker è un orchestratore, non un factory.
- **Testabilità**: le dipendenze si iniettano, i test non richiedono Redis reale.
- **Graceful shutdown**: Docker `stop` chiude il worker in 25s, senza connessioni appese.
- **Resilienza**: un crash silenzioso del WS viene rilevato in 90s e causa il riavvio del container.
- **Coerenza con ADR-0005/0006/0009**: composizione, DI, factory. Il bootstrap è l'unico punto in cui l'assemblaggio avviene.

**Negative**

- Il bootstrap (`main.py`) diventa più lungo: crea Redis, rate limiter, REST client, WS client, worker. Ma è lineare e leggibile (~40 righe).
- La configurazione Docker richiede `stop_grace_period: 30s` per il servizio `ingestion`. Va documentato in `deployment.md`.
- Il watchdog aggiunge un task asincrono per worker. Costo trascurabile (1 wakeup ogni 30s).

**Neutre**

- `SIGKILL` dopo 30s resta possibile (se il worker è bloccato in un `await` che non risponde). In quel caso, la perdita massima è 1 candela live; il warm-up successivo recupera lo stato.
- Il `RateLimitManager` è creato dal bootstrap e non chiuso dal worker: non ha risorse da liberare (è solo uno script Lua su Redis). Se in futuro avrà stato locale (fallback), il bootstrap dovrà gestirlo come le altre risorse.
- Il watchdog è nel `BitgetWsClient`. Se in futuro il worker userà REST polling puro, il watchdog non si applica (non c'è WS da monitorare).

## Riferimenti

- Moduli: `core/base_ingestion.py`, `exchanges/bitget/bitget_ws.py`, `main.py`
- Guide: `docs/guides/ingestion.md` (da creare in A12), `docs/guides/deployment.md`
- ADR correlati: ADR-0005 (composizione), ADR-0006 (transport)
- Docker: [stop_grace_period](https://docs.docker.com/compose/compose-file/compose-file-v3/#stop_grace_period)
- Python: [loop.add_signal_handler](https://docs.python.org/3/library/asyncio-eventloop.html#asyncio.loop.add_signal_handler)
