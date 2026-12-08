# ADR-0014: Evoluzione del rate limiter — circuit breaker half-open, peek API, protocollo strutturale

**Data**: 2026-12-06
**Stato**: Accettato
**Decisori**: [owner]

## Contesto

ADR-0005 introdusse `ResilientRateLimiter` come wrapper di composizione con un cooldown semplice: dopo un `redis.RedisError`, per `cooldown_sec` secondi tutte le chiamate vanno al fallback. Tre limiti emersi con l'uso:

1. **Cooldown senza sonda esplicita**: al termine del cooldown, la prima chiamata successiva prova il primary. Se fallisce, riapre il circuito. Ma questa "sonda implicita" usa `acquire()`, che può bloccare per secondi se il bucket è scarico. Durante quel blocco, tutte le altre coroutine del worker sono in attesa di sapere se il primary è tornato, e non possono né usare il primary né (per `_probing`) il fallback in modo coordinato. Rischio: over-consumo del fallback, superamento del rate globale.

2. **Nessuna API per osservare senza consumare**: per metriche e dashboard serviva leggere `remaining` senza consumare token. `remaining()` è raw (no refill, no expiry), inadatto al monitoring. Mancava un `peek()` read-only, side-effect-free.

3. **Due implementazioni Lua per lo stesso algoritmo**: `RedisTokenBucket` e `TokenBucketManager` duplicavano lo script. Stesso per sliding window. Ogni fix doveva essere replicato.

Inoltre, il wrapper non era generic: `acquire()` ritornava `Any`, perdendo il type checking su `float` (token bucket) vs `int` (sliding window) vs `dict[str, ...]` (manager).

## Decisione

### 1. Circuit breaker half-open con sonda `ping()`

Il wrapper implementa tre stati espliciti:

- **CLOSED**: `primary.acquire(...)`. Chiamate concorrenti libere.
- **OPEN**: dopo `redis.RedisError`, per `cooldown_sec` secondi tutto va al fallback.
- **HALF_OPEN**: cooldown scaduto, **una sola** coroutine funge da sonda. Le altre restano su fallback.

La sonda **non** chiama `acquire()` (che potrebbe dormire secondi) ma `primary.ping()` (~1ms, comando Redis `PING`). Questo è critico per il rate globale: se la sonda bloccasse `_probing=True` per tutta la durata di un `acquire` lento, le altre coroutine consumerebbero il fallback in parallelo
ai worker sani, superando il limite.

- Ping OK → CLOSED, la sonda prosegue con `primary.acquire()`.
- Ping KO → OPEN per altri `cooldown_sec`.

Il flag `_probing` è resettato in `finally`, così una cancellazione durante il ping non blocca il circuito in half-open.

### 2. `peek()` separato da `acquire()`

Tutti i limiter espongono `async def peek(...) -> <stesso tipo di acquire>`, con garanzie:

- ❌ non consuma quote;
- ❌ non modifica `last_refill`;
- ❌ non estende TTL;
- ❌ non rimuove entry scadute (ZCOUNT ignora, HMGET legge raw + refill lato client);
- ✅ costo 1 HMGET (token bucket) o 1 ZCOUNT (sliding window) per bucket;
- ✅ atomico multi-bucket sui manager Redis (Lua read-only);
- ❌ best-effort multi-bucket sui locali (letti in sequenza, non atomici).

`peek()` è l'API per monitoring. **Non sostituisce `acquire()` per le decisioni**: l'unico modo corretto per "posso fare un'altra richiesta?" è `acquire()`, atomico per definizione.

Differenza da `remaining()`: `remaining()` è un accessor raw interno, pensato per essere chiamato sotto lock subito dopo `_commit_under_lock` (restituisce `_tokens` grezzo senza refill, `len(_timestamps)` senza espulsione). Stale per costruzione fuori dal contesto d'uso. `peek()` applica refill/expiry e prende il lock autonomamente.

### 3. `RateLimiterProtocol` strutturale con `Generic[T_co]`

```python
class RateLimiterProtocol(Protocol[T_co]):
    async def acquire(self, *args, **kwargs) -> T_co: ...
    async def ping(self) -> bool | None: ...
    async def peek(self, *args, **kwargs) -> T_co: ...
```

`ResilientRateLimiter` diventa `Generic[T]`, con `T` determinato dal primary:
`float` (token bucket), `int` (sliding window), `dict[str, float]` / `dict[str, int]` (manager). Il type checker vede i tipi di ritorno corretti, niente `Any`.

Il wrapper stesso implementa il protocollo (incluso `ping()`), permettendo composizioni annidate (raro ma coerente).

### 4. Wrapper single-key sopra i manager

`RedisTokenBucket` e `RedisSlidingWindow` diventano wrapper minimali dei rispettivi manager con un singolo bucket e `exchange="__single__"`. Eliminata la duplicazione dello script Lua: una sola implementazione per algoritmo, un solo punto per fix. Coerenza: ogni miglioramento al manager si propaga automaticamente al wrapper.

Il default `"__single__"` per `exchange` permette a più limiter singoli diusare lo stesso shard (accettabile); per Redis Cluster con molti limiter (es. uno per simbolo), il chiamante passa `exchange=f"sym_{symbol}"` per distribuire su shard diversi ed evitare hotspot.

### 5. Jitter con `cap_sec` e `max_perc`, applicato prima del `random()`

```
effective_max = min(base_sec × max_perc/100, cap_sec)
sleep_sec = base_sec + effective_max × U(0, 1)
```

Il `min` **prima** del `random()` garantisce distribuzione uniforme; se fosse `random() × max_perc` con cap dopo, massa su `cap_sec`.

Default proposti:

| Contesto               | `cap_sec`    | Motivazione                                 |
| ---------------------- | ------------ | ------------------------------------------- |
| Token bucket primary   | 0.02s        | Attese 100ms–2s, 1–20%                      |
| Sliding window primary | **0.1–0.5s** | Attese 1–60s, 20ms è inutile (0.03% su 60s) |
| Local (fast)           | 0.002–0.005s | Attese sub-ms, jitter comparabile           |

**Nota**: il default `0.02` di sliding window **non è calibrato** (è stato copiato dal token bucket). Non è un bug bloccante (jitter è ottimizzazione anti-thundering-herd, non correttezza), ma il chiamante deve overridare con `0.1–0.5` per attese ≥ 5s. La correzione del default è rimandata per non introdurre breaking change minori ora.

## Alternative considerate

1. **Sonda con `acquire()` invece di `ping()`**: pro, riusa l'API esistente; contro, blocca `_probing=True` per tutta la durata dell'acquire (fino a secondi), impedendo alle altre coroutine di usare il fallback in modo coordinato. Over-consumo del fallback. Scartata.

2. **Sonda con entrambi `ping()` e `acquire()`**: pro, più sicura (verifica connettività + bucket caricato); contro, due chiamate per probe, e l'`acquire()` dopo `ping()` può comunque bloccare. Non risolve il problema. Scartata.

3. **`peek()` basato su `remaining()`**: pro, zero nuovi script Lua; contro, `remaining()` è raw (no refill, no expiry), inutilizzabile per monitoring del valore efficace. Scartata.

4. **Duplicare script Lua nei limiter single-key**: pro, codice "self-contained" per ogni classe; contro, drift inevitabile tra duplicati. Scartata.

5. **Jitter percentuale puro, senza cap**: pro, scala con l'attesa; contro, per attese molto lunghe (60s) produrrebbe jitter di 6s (10% = 6s), troppo per endpoint latency-sensitive. Scartata.

6. **Default jitter uguale per tutti**: pro, semplice; contro, inutile per sliding window con finestre lunghe. Scartata (ma default attuale ha questo difetto residuo, documentato).

## Conseguenze

**Positive**:

- Circuit breaker corretto: sonda veloce non blocca le altre coroutine.
- Monitoring: `peek()` permette metriche senza side effect.
- Type safety: `ResilientRateLimiter[T]` con tipi precisi.
- Zero duplicazione: una sola implementazione Lua per algoritmo.
- Jitter documentato, con tabella di calibrazione.

**Negative**:

- Due API per lo stato (`peek` per osservare, `acquire` per decidere): chi legge deve capire la differenza. Documentato in §3.7 della guida.
- `peek()` non atomico multi-bucket sui locali: best-effort accettabile per monitoring, non per decisioni.
- Default jitter per sliding window sotto-calibrato (0.02 vs 0.1–0.5 consigliato). Override manuale richiesto per finestre ≥ 5s.

**Neutre**:

- ADR-0004 (fallback locale bounded): decisione invariata, meccanismo di sonda integrato da ADR-0014. Stato di ADR-0004 aggiornato a `Integrato da ADR-0014` (§Decisione, meccanismo di sonda).
- ADR-0005 (composizione fallback): composizione invariata, wrapper ora generic e conforme al protocollo. Stato resta `Accettato` con cross-ref.
- ADR-0009 (atomicità fallback): invariato, dry-run/commit ora chiamato sotto lock singolo (fix di `now` acquisito dopo i lock, non prima).

## Riferimenti

- Moduli: `core/rate_limiter.py`, `core/exceptions.py`
- Test: `tests/unit/core/test_rate_limiter.py`,
  `tests/integration/core/test_rate_limiter.py`
- Guide: `docs/guides/core/rate-limiting.md`
- ADR correlati: ADR-0002, ADR-0004 (integrato), ADR-0005 (cross-ref), ADR-0009.
