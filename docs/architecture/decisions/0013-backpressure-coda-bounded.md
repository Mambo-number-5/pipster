# ADR-0013: Backpressure con coda bounded nel worker di ingestion

**Data**: 2026-12-04
**Stato**: Accettato
**Decisori**: [owner]

## Contesto

Il worker di ingestion riceve messaggi dal WebSocket tramite la callback `_on_ws_message`, che processa la candela e la scrive su Redis in modo sincrono. Se Redis è lento (rete, GC, swap), il processing rallenta, il listen loop del WebSocket aspetta, e il buffer TCP del server si riempie. Se Redis è irraggiungibile, il worker resta in un loop di errori loggati senza mai fermarsi (mitigato da ADR-0012, che crasha dopo N errori consecutivi).

Restano tre problemi:

1. **Memoria illimitata**: se la callback accumula messaggi in un buffer interno (o se un futuro refactor introduce una coda unbounded), un Redis down prolungato causa OOM.
2. **Backpressure assente**: il server WS continua a pushare a piena velocità anche quando il consumer è saturo; senza un meccanismo che rallenti il producer, il buffer TCP cresce fino alla disconnessione.
3. **Crash su traffico alto**: ADR-0012 crasha dopo N errori Redis. Con traffico basso (1 candela/s) servono ~30s (3 × `socket_timeout`). Con traffico alto (burst di liquidazioni, order book) lo stesso contatore raggiunge la soglia in pochi secondi, ma il worker ha già accumulato messaggi non processati.

Serve un meccanismo che (a) limiti la memoria, (b) propaghi la pressione al producer, (c) faccia fallire il worker in modo osservabile se la dipendenza a valle è irraggiungibile persistentemente.

## Decisione

Introdurre una **coda bounded** tra la callback WS e il consumer che scrive su Redis, implementata come **componente generico** in `core/queue.py`, non nel worker exchange-specifico.

### Componente: `BoundedMessageQueue`

```python
# core/queue.py
class BoundedMessageQueue(Generic[T]):
    """Coda bounded tra producer async e consumer, con backpressure e timeout fatale.

    - put(msg): accoda con timeout. Su timeout, solleva BackpressureTimeout.
    - consume(handler): loop infinito; re-raise FatalWorkerError, log altre eccezioni.
    """

    def __init__(self, maxsize: int, put_timeout: float, name: str):
        self._queue: asyncio.Queue[T] = asyncio.Queue(maxsize=maxsize)
        self._put_timeout = put_timeout
        self._name = name

    async def put(self, msg: T) -> None: ...
    async def consume(self, handler: Callable[[T], Awaitable[None]]) -> None: ...
```

La classe non conosce Redis, Bitget, candele. Sa solo che esiste un producer async e un handler async.

### Nuova eccezione: `BackpressureTimeout(FatalWorkerError)`

In `core/exceptions.py`:

```python
class BackpressureTimeout(FatalWorkerError):
    """La coda bounded è rimasta piena oltre il timeout: la dipendenza a valle non risponde."""
```

Generica per scelta: il componente non sa cosa c'è a valle (Redis oggi, altro domani). Il worker concreto può wrapparla in `RedisUnavailableError` o lasciarla propagare — in entrambi i casi è `FatalWorkerError`, quindi la catena di propagazione è identica.

### Parametri (configurabili per-worker)

| Parametro       | Default | Calibrato su                                                                          |
| --------------- | ------- | ------------------------------------------------------------------------------------- |
| `queue_maxsize` | 2000    | 1 msg/s × 33 min, oppure burst di 2000 in un canale ad alta frequenza                 |
| `put_timeout`   | 30s     | Tempo massimo di coda piena prima di dichiarare la dipendenza a valle irraggiungibile |

I default sono calibrati sul caso candele. Per canali ad alta frequenza (liquidations, order book) vanno tarati sul burst peggiore atteso, mantenendo il vincolo `put_timeout ≤ tempo massimo di degrado accettabile prima del crash`.

### Uso nel worker

```python
# exchanges/bitget/ingestion.py
self._queue = BoundedMessageQueue[str](
    maxsize=self._queue_maxsize,
    put_timeout=self._put_timeout,
    name=f"{self.symbol}:{self.timeframe}",
)

async def _on_ws_message(self, raw: str) -> None:
    await self._queue.put(raw)   # solleva BackpressureTimeout su timeout

async def _process_ws_message(self, raw: str) -> None:
    # l'attuale _on_ws_message (parsing + watermark)
    ...

# in listen_websocket_stream:
consumer_task = asyncio.create_task(self._queue.consume(self._process_ws_message))
done, _ = await asyncio.wait(
    [ws_task, consumer_task, stop_task], return_when=asyncio.FIRST_COMPLETED,
)
```

Il backpressure è end-to-end: coda piena → `put` bloccata → callback WS bloccata → listen loop bloccato → TCP buffer del server riempito → server rallenta. Nessun messaggio perso finché la coda si svuota.

### Interazione con ADR-0012

I due meccanismi sono complementari e hanno la stessa azione finale (crash + restart):

| Scenario                   | Trigger                                                                                        |
| -------------------------- | ---------------------------------------------------------------------------------------------- |
| Redis down, traffico basso | Contatore errori (3 × `socket_timeout`) → `RedisUnavailableError`                              |
| Redis down, traffico alto  | Put timeout (`put_timeout`) → `BackpressureTimeout`, oppure contatore, quello che scatta prima |
| Redis lento ma funzionante | Coda si riempie temporaneamente, poi si svuota; nessun crash                                   |

Il contatore di ADR-0012 resta perché copre il caso "Redis down ma WS silenzioso" (nessun messaggio da processare, coda non si riempie, nessun put timeout).

### Riusabilità per altri worker

La decisione è **architetturale del layer di ingestion**, non del worker candele. Ogni worker che riceve da WebSocket e scrive su Redis (candele, liquidazioni, in futuro order book o trades) adotta lo stesso pattern con parametri `queue_maxsize` e `put_timeout` configurabili per-worker.

L'implementazione è già in `core/queue.py`, quindi i nuovi worker non richiederanno un nuovo ADR: erediteranno `BoundedMessageQueue` e questa decisione. Se in futuro il pattern dovesse divergere (es. un worker che non crasha ma degrada), quella sarà una nuova decisione, e ADR-0013 resterà valido per i worker che crashano.

## Alternative considerate

1. **Coda unbounded**: nessun blocco del producer, ma OOM garantito in caso di Redis down prolungato. Scartata.
2. **Solo contatore errori (ADR-0012)**: non limita la memoria, non propaga backpressure, crasha dopo N errori ma non protegge da un burst di messaggi non processati. Scartata come unica soluzione.
3. **Drop-oldest o drop-newest** quando la coda è piena: nessun blocco, ma perdita silenziosa di candele/liquidazioni e incoerenza nello stream. Scartata.
4. **Implementazione in `BitgetIngestionWorker`**: pro, nessuna astrazione. Contro, duplicazione quando arrivano altri worker, e la logica non è testabile in isolamento dal worker. Scartata: il componente è genuinamente generico (non sa nulla di Bitget né di candele) inoltre altri worker sono già pianificati.
5. **Coda bounded + timeout, in `core/queue.py`** (scelta): memoria limitata, backpressure end-to-end, crash osservabile, riusabile.

## Conseguenze

**Positive**:

- memoria bounded;
- backpressure end-to-end;
- crash osservabile quando la dipendenza a valle non risponde con traffico alto;
- nessuna perdita silenziosa;
- componente testabile in isolamento;
- riusabile dalle liquidazioni e da futuri worker.

**Negative**:

- un consumer lento blocca il listen loop (voluto);
- `put_timeout` è un parametro da calibrare per canale;
- il worker crasha anche quando Redis è down ma il WS è silenzioso (il contatore ADR-0012 fa lo stesso, ma la coda bounded + timeout lo rende più rapido su traffico alto).

**Neutre**:

- il failure threshold di ADR-0012 resta attivo come seconda linea di difesa.
- `BackpressureTimeout` e `RedisUnavailableError` sono entrambi `FatalWorkerError`, quindi la catena di propagazione (`_invoke_callback` → worker → bootstrap → exit 1) è identica.
- L'implementazione della coda è in `core/queue.py` (agnostica); il wiring è nel `BaseIngestionWorker` via `_orchestrate_live`. I nuovi worker erediteranno il pattern senza nuovo ADR.

## Riferimenti

- Moduli: `core/queue.py` (nuovo), `core/exceptions.py`, `exchanges/bitget/ingestion.py`
- ADR: ADR-0012 (failure threshold Redis), ADR-0010 (lifecycle worker)
- Guide: `docs/guides/ingestion.md` §3 (ciclo di vita)
- Documentazione: [asyncio.Queue](https://docs.python.org/3/library/asyncio-queue.html)
