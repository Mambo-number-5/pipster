# ADR-0012: Comportamento del worker su hot layer irraggiungibile

**Data**: 2026-11-14
**Stato**: Accettato
**Decisori**: [owner]

## Contesto

L'ingestion engine scrive su Redis a ogni tick WS (hash live) e a ogni candela chiusa (stream). Se Redis è irraggiungibile, il worker non può adempiere alla sua funzione. Il comportamento osservato durante i test end-to-end è "zombie": le eccezioni Redis vengono catturate e loggate, il worker resta up ma non scrive nulla. Il rischio è duplice:
(a) il monitoraggio vede il processo up e non allerta;
(b) il log si riempie di traceback identici ogni 10s.

## Decisione

Il worker adotta una politica **fail-fast con soglia**: dopo N errori Redis consecutivi (default 3, ~30s di finestra), solleva `RuntimeError`, che risale al bootstrap, causa exit 1, e Docker riavvia il container.

Al riavvio, il warm-up rileva il gap (l'ultimo timestamp in stream è indietro) e lo colma via REST. Il cold layer (futuro) conserverà la storia completa.

Un singolo errore Redis non causa crash: la connessione può essere transiente (blip di rete, failover). Solo errori **consecutivi** oltre soglia sono fatali.

L'implementazione usa un contatore `_redis_consecutive_failures` nel `BaseIngestionWorker`, incrementato da `_redis_call` (wrapper attorno alle operazioni Redis). Il successo azzera il contatore.

**Timeout sulle operazioni Redis.** Il failure threshold conta solo gli errori (`RedisError`), non gli hang. Un Redis sospeso (pausa del processo, GC stop-the-world, swap) lascia la connessione TCP aperta ma non risponde: `redis-py` di default ha `socket_timeout=None`, quindi l'attesa può durare fino al TCP keepalive. Per catturare anche questo caso, il client Redis è configurato con `socket_timeout=10.0` e `socket_connect_timeout=10.0`. `redis.exceptions.TimeoutError` è una `RedisError`, quindi alimenta lo stesso contatore e attiva lo stesso failure threshold.

> Il retry interno di redis-py è disabilitato per evitare che i timeout si sovrappongano al failure threshold; la resilienza è interamente nei nostri strati (failure threshold + restart + warm-up)

## Alternative considerate

1. **Crash immediato al primo errore**: semplice, ma un blip di 1s ucciderebbe il worker, generando un riavvio inutile. Scartata.
2. **Buffer in memoria bounded**: il worker accumula candele in una coda finché Redis torna. Pro: nessuna perdita di live. Contro: complessità (bounded queue, flush al recovery, rischio OOM), e se Redis è down per ore, la coda si riempie e il worker crasha comunque. Scartata per ora, rivalutabile con backpressure (pianificato).
3. **Pausa con backoff**: il worker sospende il processing e ritenta con backoff esponenziale, finché Redis torna. Pro: nessun crash, nessuna perdita. Contro: il WS continua a pushare e il buffer TCP si riempie; dopo N secondi il server chiude la connessione. E il worker resta "up" per il monitoraggio anche se non scrive. Scartata.
4. **Fail-fast con soglia** (scelta): il worker crasha dopo N errori consecutivi. Il bootstrap chiude le risorse, Docker riavvia, il warm-up recupera il gap. Semplice, robusto, il crash è osservabile (exit 1, log ERROR).

## Conseguenze

**Positive**: il worker non è mai "zombie"; un Redis down persistente è rilevato in ~30s e causa riavvio; il monitoraggio (exit code, restart count) riflette lo stato reale.
**Negative**: un crash uccide anche il WS (riconnessione al riavvio, ~2s di gap nel feed live); il gap è recuperato via REST, ma introduce una latenza di recovery. Con Redis down molto prolungato, il container riavvia in loop (ogni riavvio tenta il warm-up, fallisce se Redis è ancora giù).
**Neutre**:

- il rate limiter ha già il suo fallback locale (degraded mode), indipendente dalla disponibilità Redis per il throttling. Le due politiche coesistono: il throttling degrada, la persistenza crasha.
- Il watchdog WS (ADR-0010) resta una seconda linea di difesa: se il failure threshold non scatta per qualche motivo (es. callback bloccata che non ritorna al `_redis_call`), il WS watchdog rileva che `is_connected` è False e crasha dopo 90s. I due meccanismi sono ridondanti per design.

## Riferimenti

- Moduli: `core/base_ingestion.py`, `exchanges/bitget/bitget_ws.py`
- ADR: ADR-0011 (persistenza Redis), ADR-0010 (lifecycle), ADR-0013 (backpressure con coda bounded) — meccanismo complementare
- Guide: `docs/guides/ingestion.md` §9 (troubleshooting)
