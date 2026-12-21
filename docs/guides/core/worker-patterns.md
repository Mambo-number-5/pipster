# Worker Pattern — Consumer Groups, PEL, DLQ

> Stato: **prototipo validato** (sincrono). Da migrare ad asyncio quando aprirà il Risk Manager.
>
> Codice: `core/redis_client.py`, `core/worker.py`
> Test: `tests/stress/worker_scalability.py`
> Documento correlato: `docs/guides/ingestion.md` (l'ingestion usa stream semplici, non consumer groups — sono pattern diversi).

## 1. Cosa fa

Consumo **resiliente** da Redis Streams con **Consumer Groups** (At-Least-Once Delivery). Garantisce che nessun messaggio vada perso anche in caso di crash del consumer, e isola i messaggi "velenosi" in una Dead Letter Queue.

Il pattern è indipendente dal dominio: nel prototipo è usato per "segnali di trading", ma è riusabile per qualsiasi flusso che richieda consumer multipli concorrenti sullo stesso stream.

## 2. Ciclo di vita del messaggio

```
XADD stream {...}
    │
    ▼
XREADGROUP group consumer > (nuovo)
    │
    ├─ messaggio letto → entra nella PEL del consumer
    │
    ├─ business logic OK → XACK → esce dalla PEL
    │
    ├─ business logic KO → resta in PEL → retry (fino a max_retries)
    │
    └─ times_delivered >= max_retries → DLQ + XACK
```

### Fasi del consumer loop

`TradingWorker.start_loop()` esegue tre fasi in sequenza, ripetute:

1. **XAUTOCLAIM periodico** (ogni 30s, `min_idle_time=60000ms`)
   Recupera messaggi orfani di worker morti (PEL di altri consumer,non reclamati da almeno 60s). Redis convalida la richiesta solo se il messaggio ha superato `min_idle_time`.

2. **PEL locale** (`XREADGROUP ... last_id='0'`)
   Rielabora i messaggi pendenti _del consumer corrente_ (crash precedente del worker stesso). Non blocca (`block` assente).

3. **Nuovi messaggi** (`XREADGROUP ... last_id='>'`, `block=2000ms`)
   Ascolta in tempo reale. Il `block` di 2s evita tight loop CPU.

### Comandi Redis di riferimento

| ID usato | Cosa legge             | Stato del messaggio                                 |
| -------- | ---------------------- | --------------------------------------------------- |
| `>`      | Solo nuovi messaggi    | Mai consegnati a nessuno nel gruppo                 |
| `0`      | Solo messaggi pendenti | Consegnati a questo consumer, non confermati        |
| `XRANGE` | Messaggio specifico    | Usato per "estrarre" i dati senza muovere i cursori |

> ⚠️ **Gotcha**: non usare `XREADGROUP` per ottenere un singolo messaggio di cui conosci l'ID. Usa `XRANGE stream_name id id`.
> Un messaggio entra nella PEL **solo dopo la prima lettura con ID `>`**.

## 3. Dead Letter Queue

Se la business logic fallisce (eccezione o rifiuto), il messaggio resta in PEL. Al superamento di `max_retries` (default 3, contatore `times_delivered` da `XPENDING`), il messaggio viene:

1. Copiato in `{stream}:errors` (DLQ) con `XADD`.
2. Confermato con `XACK` sullo stream principale.

```python
# core/worker.py (estratto)
pending_info = self.db.get_pending_messages(self.stream, self.group, count=100)
for info in pending_info:
    if info['message_id'] == msg_id and info['times_delivered'] >= max_retries:
        self.db.log_event(dlq_stream, raw_payload)
        self.db.acknowledge(self.stream, self.group, msg_id)
```

La DLQ è ispezionabile con `XRANGE {stream}:errors - + COUNT 10` (vedi `operations.md` §3).

## 4. Validazione — stress test e chaos engineering

Il pattern è stato validato con `tests/stress/worker_scalability.py`:

- **Carico**: iniezione simultanea di centinaia di messaggi nello stream (sanificando i tipi da stringa a intero in fase di lettura).
- **Scalabilità orizzontale**: 3 istanze parallele del worker consumano concorrentemente senza duplicazioni né race conditions.
- **Chaos test**: `SIGKILL` brutale di un worker a metà elaborazione, lasciando messaggi orfani nella sua PEL.
- **Esito**: i 2 worker superstiti, superata la finestra (loop autoclaim 30s + `min_idle_time` 60s), recuperano i messaggi pendenti via `XAUTOCLAIM`. Il report finale conferma PEL azzerata e isolamento dei soli messaggi difettosi in DLQ.

## 5. Da migrare (quando aprirà il Risk Manager)

Il prototipo è **sincrono** (`threading`, `redis.Redis` sync). Per allinearlo all'architettura asincrona dell'ingestion:

- **Sync → async**: `redis.Redis` → `redis.asyncio.Redis`; `threading.Event` → `asyncio.Event`; `XREADGROUP` con `block` in un task asincrono.
- **Signal handler**: `signal.signal` (sync) → `loop.add_signal_handler` (allineare ad ADR-0010). Il worker non installa handler propri; il bootstrap li installa e setta `stop_event`.
- **Ownership risorse**: bootstrap crea/chiude Redis (allineare ad ADR-0010). Il worker riceve le dipendenze iniettate.
- **Backpressure**: la logica di consumo è già compatibile con `BoundedMessageQueue` (ADR-0013) — la coda può stare tra producer (WS o altro) e consumer (business logic).

Nessuna di queste migrazioni cambia il **protocollo Redis** (consumer group, PEL, XAUTOCLAIM, DLQ restano identici): cambia solo il modello di concorrenza.

## 6. Riferimenti

- Codice: `core/redis_client.py` (metodi `create_consumer_group`, `read_group`, `acknowledge`, `get_pending_messages`, `autoclaim_messages`, `get_message_by_id`)
- Codice: `core/worker.py` (`TradingWorker`)
- Test: `tests/stress/worker_scalability.py`
- Guide: `docs/guides/ingestion.md` (pattern diverso: stream semplici)
- ADR: ADR-0010 (lifecycle, ownership), ADR-0013 (backpressure coda bounded)
- Redis docs: [XREADGROUP](https://redis.io/commands/xreadgroup/), [XAUTOCLAIM](https://redis.io/commands/xautoclaim/), [XPENDING](https://redis.io/commands/xpending/)
