# Rate Limiting

> Stato: completo per il layer rate-limiter. La sezione 5 (integrazione con il
> worker) sarà completata dopo A3.
>
> Decisioni architetturali: ADR-0002, ADR-0004, ADR-0005.

## 1. Perché serve

Ogni exchange impone un numero massimo di richieste per unità di tempo. Superarlo significa, nella migliore delle ipotesi, ricevere errori `429 Too Many Requests`; nella peggiore, un ban temporaneo dell'IP o della chiave API, che mette fuori uso l'ingestion per minuti o ore.

Il rate limiting di Pipster ha tre requisiti che lo distinguono da un semplice
`sleep`:

1. **Distribuito.** Più worker possono girare in parallelo. Il limite è globale per l'exchange, non per processo. Serve uno stato condiviso.
2. **Atomico.** Quando una chiamata consuma budget su più limiti (es. limite globale + limite per endpoint), o li consuma tutti o nessuno. Non deve esistere il consumo parziale.
3. **Resiliente.** Se Redis è irraggiungibile, il worker non deve né bloccarsi né ignorare il limite. Deve degradare con un budget ridotto.

## 2. Concetti: token bucket vs sliding window

Due modelli di rate limiting, con semantiche diverse.

**Token bucket.** Il secchio contiene N token, ricaricati a velocità costante. Ogni chiamata consuma un token. Se il secchio è vuoto, si attende il tempo di ricarica. Consente _burst_: se il secchio è pieno, N richieste passano istantaneamente. È il modello giusto quando l'exchange documenta un rate medio e tollera picchi.

**Sliding window.** Si contano le richieste effettuate negli ultimi `window_ms` millisecondi. Se il conteggio è sotto il limite, la richiesta passa; altrimenti si attende che la più vecchia esca dalla finestra. Non consente burst oltre il limite: in ogni istante, il numero di richieste nella finestra non supera il tetto. È il modello giusto quando l'exchange documenta "max N richieste in qualsiasi intervallo di durata W".

I due modelli non sono intercambiabili: con gli stessi parametri numerici producono throughput diversi. La scelta dipende da cosa l'exchange documenta, non da preferenze.

### 2.1 Convenzioni sulle unità

Le due famiglie usano unità **diverse di proposito**, perché riflettono il dominio:

- **Token bucket**: `rate` in token/secondo (convenzione universale degli exchange), `capacity` in token (burst massimo).
- **Sliding window**: `window_ms` in millisecondi (è l'unità con cui gli exchange documentano "N richieste in M ms"), `limit` in richieste.

Il chiamante **non vede mai** queste unità: `acquire()` restituisce sempre un valore di attesa **in secondi** (float), qualunque sia l'algoritmo. Le conversioni sono locali ai manager (`_as_int(result[1]) / 1000.0` per sliding window).

Tutti i valori di attesa e i cap di jitter (`cap_sec`, `jitter_cap_sec`) sono in secondi. Non mescolare.

## 3. Architettura

Il modulo `core/rate_limiter.py` contiene tre famiglie di classi:

- **Limiter Redis** (distribuiti, usati in condizioni normali):
  `RedisTokenBucket`, `RedisSlidingWindow`, `SlidingWindowManager`, `TokenBucketManager`.
- **Limiter locali** (in-memory, usati come fallback):
  `LocalTokenBucket`, `LocalSlidingWindow`, `LocalFixedWindow`.
- **Wrapper e factory** (composizione e resilienza):
  `ResilientRateLimiter`, `build_resilient_*`.

I due limiter Redis single-key (`RedisTokenBucket`, `RedisSlidingWindow`) sono **wrapper minimali** dei rispettivi manager multi-key con un singolo bucket registrato e `exchange="__single__"`. Questo design evita la duplicazione dello script Lua (una sola implementazione per algoritmo) e garantisce che ogni fix sul manager si propaghi automaticamente al wrapper.

### 3.1 RedisTokenBucket

Wrapper single-bucket di `TokenBucketManager`. Token bucket distribuito, implementato in uno script Lua registrato su Redis. Stato in un hash Redis (`tokens`, `last_refill`); TTL automatico per non lasciare chiavi orfane.

Uso:

```python
limiter = RedisTokenBucket(redis, key="candles", rate=10.0, capacity=20)
await limiter.acquire()               # 1 token
await limiter.acquire(requested=5)    # 5 token, attende se necessario
```

`rate` è token/secondo; `capacity` è il burst massimo. `requested < 0` o `requested > capacity` solleva `ValueError`. `acquire(0)` è no-op: ritorna lo stato senza consumare, utile per warm-up (apre la connessione, esercita lo script Lua) e per verifiche.

Parametri opzionali:

- `jitter_cap_sec` (default `0.02`): cap del jitter sull'attesa.
- `exchange` (default `"__single__"`): hash tag Redis. Se usi Redis Cluster con molti limiter singoli (es. uno per simbolo), passa un valore univoco per limiter (es. `exchange=f"sym_{symbol}"`) per evitare hotspot sullo stesso shard.

### 3.2 RedisSlidingWindow

Wrapper single-limiter di `SlidingWindowManager`. Sliding window distribuita su ZSET. Ogni chiamata è un elemento con score timestamp. Lo script Lua pulisce gli elementi fuori finestra, conta quelli attivi, e o aggiunge la richiesta o calcola l'attesa.

Uso:

```python
limiter = RedisSlidingWindow(redis, key="orders", limit=10, window_ms=1000)
remaining = await limiter.acquire()   # ritorna i token residui nella finestra
```

`requested < 0` o `requested > limit` solleva `ValueError`. `acquire(0)` è no-op.
Parametri opzionali identici a `RedisTokenBucket` (`jitter_cap_sec`, `exchange`).

### 3.3 SlidingWindowManager

Coordina più limiti sliding window **atomicamente**. Dato un set di bucket registrati, `acquire("global", "candles")` o consuma un token su entrambi o non ne consuma su nessuno. Se uno è saturo, attende il tempo necessario al più vincolante.

Uso:

```python
mgr = SlidingWindowManager(redis, exchange="bitget")
mgr.add_limiter("global", limit=20, window_ms=1000)
mgr.add_limiter("candles", limit=10, window_ms=1000)
remaining = await mgr.acquire("global", "candles")
# → {"global": 19, "candles": 9}
```

Le chiavi usano hash tag `{exchange}` per garantire che in Redis Cluster tutte le chiavi di un manager finiscano sullo stesso nodo. Questo previene l'errore `CROSSSLOT Keys in request don't hash to the same slot` durante l'esecuzione degli script Lua multi-key.

`acquire` su un bucket non registrato solleva `KeyError`;
`requested < 0` o `requested > limit` di un bucket solleva `ValueError`. Nomi duplicati in `acquire` vengono deduplicati prima dell'esecuzione (l'ordine è preservato).
`acquire()` senza nomi ritorna `{}` senza toccare Redis.

### 3.4 TokenBucketManager

Come `SlidingWindowManager`, ma per token bucket. Acquisizione **atomica** all-or-nothing via script Lua multi-key con hash tag `{exchange}`. Usato internamente da `RedisTokenBucket` e disponibile direttamente per composizioni multi-bucket di token bucket.

Uso:

```python
mgr = TokenBucketManager(redis, exchange="bitget")
mgr.add_bucket("global", rate=20.0, capacity=40)
mgr.add_bucket("candles", rate=10.0, capacity=20)
remaining = await mgr.acquire("global", "candles")
# → {"global": 39.4, "candles": 19.2}  (float: refill continuo)
```

`add_bucket` valida `rate > 0` e `capacity >= 1`. `acquire` valida `requested >= 0` e `requested <= capacity` per ogni bucket richiesto.

### 3.5 ResilientRateLimiter

Wrapper di composizione introdotto da ADR-0005. Non conosce Redis, non calcola rate: riceve due limiter già configurati e instrada. È generico sul tipo di ritorno (`Generic[T]`): `ResilientRateLimiter[float]` per token bucket, `ResilientRateLimiter[int]` per sliding window, `ResilientRateLimiter[dict[...]]` per i manager.

```python
wrapper = ResilientRateLimiter(primary, fallback, cooldown_sec=5.0)
```

#### 3.5.1 Macchina a stati

Il wrapper implementa un circuit breaker a tre stati:

- **CLOSED** (normale): `primary.acquire(...)`. Tutte le chiamate concorrenti procedono in parallelo su Redis.
- **OPEN** (degraded, dopo `redis.RedisError`): per `cooldown_sec` secondi, tutte le chiamate vanno al `fallback`.
- **HALF-OPEN** (cooldown scaduto): **una sola** coroutine funge da sonda, le altre restano su fallback.

La sonda **non** chiama `primary.acquire()` (che potrebbe dormire secondi se il bucket è scarico): chiama `primary.ping()`, una verifica di connettività da ~1ms.
Questo è critico per la correttezza del rate globale: se la sonda facesse `acquire()`, `_probing=True` resterebbe per tutta la durata dello sleep, e le altre coroutine del worker consumerebbero il fallback in parallelo ai worker sani che usano il primary, superando il limite globale durante la finestra.

- Ping OK → circuito CLOSED, la sonda prosegue con `primary.acquire()`.
- Ping KO → torna OPEN per altri `cooldown_sec`.

Il flag `_probing` è sempre resettato in un `finally`, così anche una cancellazione durante il ping non lascia il circuito bloccato in half-open.

#### 3.5.2 Factory

Le factory costruiscono wrapper già cablati:

```python
wrapper = build_resilient_token_bucket(
    redis, key="candles", rate=10.0, capacity=20,
    expected_workers=4, safety_factor=0.8, cooldown_sec=5.0,
    max_requested_weight=1,          # default 1
    jitter_cap_sec=0.02,             # default 20ms
    local_jitter_cap_sec=0.005,      # default 5ms
)
```

Quattro varianti:

- `build_resilient_token_bucket`
- `build_resilient_sliding_window`
- `build_resilient_sliding_window_manager`
- `build_resilient_token_bucket_manager`

Il fallback ha **stessa semantica** del primary: token bucket per token bucket, sliding window per sliding window. La corrispondenza è garantita dalle factory.

#### 3.5.3 Log operativi

Il wrapper emette log ai cambi di stato:

- **Ingresso in degraded mode** (`WARNING`): **solo al primo** `redis.RedisError` che apre il circuito. Se N task concorrenti colpiscono Redis nell'istante del failover, solo il primo logga; gli altri trovano `_degraded_until > 0` e tacciono. Evita log storm.
- **Chiamata in degraded mode** (`DEBUG`): ogni `acquire` instradato al fallback.
- **Ripristino** (`INFO`): quando la sonda half-open riesce, il circuito si chiude.

Le metriche Prometheus agganceranno questi stessi punti di emissione.

### 3.6 ping()

Tutti i limiter espongono:

```python
async def ping(self) -> None
```

Verifica la connettività (sui Redis-side chiama `redis.ping()`, sui locali è no-op). Non consuma token, non estende TTL, non modifica stato. Usato **solo** dal circuit breaker half-open di `ResilientRateLimiter`. È parte del
`RateLimiterProtocol`, quindi qualsiasi limiter può fare da primary o fallback del wrapper.

### 3.7 peek()

Tutti i limiter espongono:

```python
async def peek(...) -> <stesso tipo di acquire>
```

Legge lo stato **senza consumare quote, senza estendere TTL, senza rimuovere
entry scadute**. È l'API per monitoring e metriche.

Garanzie:

| Proprietà                     | Comportamento                 |
| ----------------------------- | ----------------------------- |
| Consuma token                 | ❌ No                         |
| Modifica `last_refill`        | ❌ No                         |
| Estende TTL                   | ❌ No                         |
| Rimuove entry scadute         | ❌ No (ZCOUNT le ignora)      |
| Costo Redis                   | 1 HMGET o 1 ZCOUNT per bucket |
| Atomico multi-bucket (Redis)  | ✅ Sì (Lua read-only)         |
| Atomico multi-bucket (locale) | ❌ Best-effort                |

Sui **locali**, `peek()` di un manager multi-bucket è best-effort: legge i bucket in sequenza, e tra una lettura e l'altra un'altra coroutine può consumare.
Questo è accettabile perché `peek()` è read-only (niente rollback da fare) e i valori sono time-sensitive per costruzione (il refill avviene a ogni ms). Renderlo atomico richiederebbe di tenere tutti i lock, bloccando `acquire()` per la durata della lettura — costo non giustificato.

**`peek()` non sostituisce `acquire()` per le decisioni**: se devi decidere "c'è spazio per un altro ordine?", l'unico modo corretto è `acquire()`, che è atomico per definizione. `peek()` serve solo a **osservare**, non a decidere.

Differenza da `remaining()`:

- `remaining()` è un accessor raw interno, pensato per essere chiamato sotto lock subito dopo `_commit_under_lock`. Restituisce `_tokens` grezzo (senza refill) o `len(_timestamps)` grezzo (senza espulsione degli scaduti). Stale per costruzione fuori dal contesto d'uso.
- `peek()` applica refill/expiry e prende il lock autonomamente. Restituisce lo stato **efficace attuale**.

## 4. Configurazione

### 4.1 Parametri

| Parametro              | Tipo  | Default           | Descrizione                                    |
| ---------------------- | ----- | ----------------- | ---------------------------------------------- |
| `expected_workers`     | int   | **obbligatorio**  | Numero di worker concorrenti previsti          |
| `safety_factor`        | float | `0.8`             | Frazione del rate globale da usare in fallback |
| `cooldown_sec`         | float | `5.0`             | Secondi di degraded mode dopo un errore Redis  |
| `max_requested_weight` | int   | `1`               | Peso massimo di una singola `acquire`          |
| `jitter_cap_sec`       | float | `0.02`            | Cap jitter primary (secondi)                   |
| `local_jitter_cap_sec` | float | `0.005` / `0.002` | Cap jitter fallback locale (secondi)           |

`expected_workers` è **obbligatorio senza default**: se manca, l'app non parte. È un parametro critico — se sottostimato, il fallback può superare il limite
globale.

`max_requested_weight` è il peso massimo che una singola `acquire` può richiedere
su quel limiter. La factory fallisce al **boot** se la capacità locale calcolata
è inferiore:

```
local_capacity = max(1, int(capacity * safety_factor / expected_workers))
if local_capacity < max_requested_weight:
    raise ValueError(...)
```

Motivo: senza questo check, un endpoint con `requested=5` funziona normalmente sul primary (`capacity=10`) ma crasha con `ValueError` al primo failover Redis (`local_capacity=2`), proprio quando il sistema ha più bisogno di resilienza.
Meglio fail-fast al boot che crash notturno.

`jitter_cap_sec` e `local_jitter_cap_sec` controllano il jitter anti-thundering-herd.
La formula applicata è:

```
effective_max = min(base_sec * max_perc / 100, cap_sec)
sleep_sec     = base_sec + effective_max * U(0, 1)
```

Il `min` è applicato **prima** del `random()` per garantire che la distribuzione sia uniforme in `[0, effective_max]` invece di accumulare massa su `cap_sec`.
Per endpoint latency-critical (ordini) si consiglia `jitter_cap_sec=0.010` (10ms); per market data `0.050` (50ms). Il default `0.02` è un compromesso.

### 4.2 Variabili d'ambiente

Lette da `Settings` (pydantic, A9):

| Variabile                           | Mappa su           |
| ----------------------------------- | ------------------ |
| `RATE_LIMIT_EXPECTED_WORKERS`       | `expected_workers` |
| `RATE_LIMIT_FALLBACK_COOLDOWN_SEC`  | `cooldown_sec`     |
| `RATE_LIMIT_FALLBACK_SAFETY_FACTOR` | `safety_factor`    |

In `.env.example` sono presenti con commento esplicativo. In Docker Compose di sviluppo `RATE_LIMIT_EXPECTED_WORKERS=1`.

### 4.3 Formula del rate ridotto in degraded mode

il fallback non è disabilitabile per design (ADR-0004), il limiter locale usa:

```
rate_locale     = rate_globale * safety_factor / expected_workers
capacity_locale = max(1, int(capacity_globale * safety_factor / expected_workers))
```

Con `rate_globale=20`, `safety_factor=0.8`, `expected_workers=4`:

```
rate_locale     = 20 * 0.8 / 4 = 4 token/s
capacity_locale = max(1, int(20 * 0.8 / 4)) = 4
```

Il `max(1, ...)` garantisce che il fallback abbia almeno capacità 1 anche con valori molto piccoli. Il check `max_requested_weight` (vedi §4.1) garantisce che questa capacità sia sufficiente per il peso massimo dell'endpoint.

## 5. Uso nel worker

Il bootstrap (`main.py` o equivalente) è responsabile della costruzione e iniezione del rate limiter. Il worker non lo vede e non lo tocca — questa separazione è ADR-0010 (le risorse di lunga durata appartengono all'entry point, non al worker).

### 5.1 Responsabilità

```
Bootstrap (main.py)
 ├── redis_client             (decode_responses=True)
 ├── rate_limiter             (build_resilient_*_manager)
 ├── rest_client              (riceve rate_limiter iniettato)
 ├── ws_client                (riceve before_send hook con acquire)
 └── worker                   (riceve i client, non il limiter)
      └── worker.run()
```

- Il **bootstrap** crea Redis, costruisce il limiter via factory, lo inietta nei client, e coordina lo shutdown.
- Il **worker** riceve i client già configurati. Non chiama mai `acquire`, `peek` o `ping` direttamente.
- I **client** (REST, WS) consumano il limiter internamente, uno per richiesta/messaggio.

### 5.2 Costruzione del limiter

Il bootstrap costruisce un manager con tutti i bucket richiesti dall'exchange:

```python
rate_limiter = build_resilient_sliding_window_manager(   # o token_bucket_manager
    redis_client,
    exchange="<exchange_name>",
    buckets={
        "public_ip":   (6000, 60_000),       # limite globale IP
        "<endpoint_A>": (limit_A, 1_000),    # limite per endpoint
        "<endpoint_B>": (limit_B, 1_000),
        # ...
    },
    expected_workers=expected_workers,
    safety_factor=safety_factor,
    cooldown_sec=cooldown_sec,
    max_requested_weight=1,   # alzare per endpoint batch (peso > 1)
)
```

La mappa `buckets` è la **single source of truth** di cosa esiste e con che limite. È exchange-specific: ogni exchange documenta i propri limiti (endpoint-specific, IP, account). Il limiter non sa cosa sta limitando — applica solo i bucket che gli vengono dati.

**Pratica**: tieni i nomi dei bucket allineati ai nomi degli endpoint nel REST client. Quando il client chiama `acquire(endpoint_name)`, il manager cerca il limite nella mappa. Bucket non registrato → `KeyError` immediato al primo `acquire`, non silenzioso.

Se il client ha già una mappa endpoint (es. `_ENDPOINT_BUCKETS`), il bootstrap la riusa per costruire i bucket: unica fonte, niente drift.

### 5.3 Consumo: REST vs WebSocket

Due pattern di consumo, entrambi tramite `acquire`:

**REST** — il client chiama `acquire` prima di ogni richiesta, passando il nome del bucket (o dei bucket) applicabili:

```python
async def _request(self, method, path, endpoint_name, needs_global=False, **kwargs):
    if needs_global:
        await self._rate_limiter.acquire(endpoint_name, "public_ip")  # atomico
    else:
        await self._rate_limiter.acquire(endpoint_name)
    ...
```

- **Un solo bucket** (`acquire(endpoint_name)`) per endpoint che contano solo contro il proprio limite.
- **Due bucket** (`acquire(endpoint_name, "public_ip")`) per endpoint che contano anche contro il limite globale IP. Il manager è atomico all-or-nothing: o consuma su entrambi o su nessuno.

**WebSocket** — il client usa un hook `before_send` che consuma un token dal bucket globale prima di ogni messaggio in uscita:

```python
async def _before_send(payload: dict) -> dict:
    await rate_limiter.acquire("public_ip")
    return payload
```

I messaggi WS (subscribe, unsubscribe, ping) contano contro il limite IP pubblico ma **non** contro i limiti degli endpoint REST. Per questo l'hook consuma solo `public_ip`, non un bucket endpoint-specific.

### 5.4 Bucket naming: single source of truth

I nomi dei bucket devono essere coerenti tra tre punti:

| Punto                           | Esempio                                                |
| ------------------------------- | ------------------------------------------------------ |
| Mappa bucket al bootstrap       | `{"public_ip": (6000, 60_000), "candles": (20, 1000)}` |
| `acquire(name)` nei client REST | `await limiter.acquire("candles")`                     |
| `acquire(name)` nell'hook WS    | `await limiter.acquire("public_ip")`                   |

Se un bucket manca, `acquire` solleva `KeyError` al primo uso — fail-fast, non silent failure. Se un bucket è in più, è innocuo (mai consumato) ma confonde chi legge la mappa. Tieni la mappa allineata ai bisogni reali.

### 5.5 Monitoring

Un task di monitoring (spawnato dal bootstrap, non dal worker) può chiamare periodicamente `peek()`:

```python
async def metrics_loop(limiter: ResilientRateLimiter, interval: float = 10.0):
    while True:
        state = await limiter.peek("public_ip", "candles")
        metrics.gauge("ratelimit.public_ip", state["public_ip"])
        metrics.gauge("ratelimit.candles", state["candles"])
        await asyncio.sleep(interval)
```

`peek()` è side-effect-free: non consuma token, non estende TTL, non modifica lo stato. Sicuro da chiamare concorrentemente alle `acquire`. Se il primary è giù, `peek()` cade automaticamente sul fallback locale (best-effort: legge i bucket in sequenza, valori non atomici tra bucket, accettabile per monitoring).

**`peek()` non serve per decidere**. Se devi rispondere a "posso fare un altro ordine adesso?", l'unico modo corretto è `acquire()`, che è atomico. `peek()` serve solo a osservare lo stato per metriche e dashboard.

### 5.6 Shutdown

Il rate limiter **non ha** un metodo `close()` / `aclose()`. Non tiene connessioni proprie: il `redis_client` è l'unica risorsa di rete, ed è chiuso dal bootstrap. Quando `redis_client.aclose()` viene chiamato, le `acquire` pendenti falliscono con `redis.RedisError`, e il `ResilientRateLimiter` fa fallback automaticamente sul locale (che non richiede chiusura). Lo shutdown del limiter è quindi **zero-work**.

L'**ordine** di chiusura conta:

1. Segnale ricevuto → `stop_event.set()`
2. Il worker termina l'iterazione corrente (entro `SHUTDOWN_TIMEOUT_SEC`)
3. `ws_client.stop()` — ferma la connessione WS, niente più `before_send` → niente più `acquire("public_ip")`
4. `rest_client.close()` — ferma le richieste in volo, niente più `acquire(endpoint)`
5. `redis_client.aclose()` — chiude il pool

Il passo 5 va **per ultimo**: sia i client che il limiter dipendono dalla connessione Redis. Chiudere Redis prima causerebbe `redis.RedisError` in chiamate ancora in volo, con fallback sul limiter locale ma fallimento della richiesta stessa (il client usa Redis anche per altro — cache, pub/sub).

### 5.7 Agnostico rispetto all'exchange

Nulla in questa sezione è specifico di un exchange. Il pattern vale per qualsiasi exchange che documenta limiti per-endpoint e globali:

1. Identifica i limiti (endpoint-specific, IP, account, UID, ecc.) dalla documentazione
2. Costruisci la mappa `{bucket_name: (limit, window_ms)}`
3. Costruisci il limiter via factory
4. Inietta il limiter nei client
5. I client chiamano `acquire` per ogni richiesta, con i nomi dei bucket applicabili
6. Il rate limiter è agnostico rispetto a _cosa_ sta limitando: applica solo i bucket ricevuti

Aggiungere un nuovo exchange richiede:

- Una nuova mappa bucket (dalla sua documentazione)
- Un nuovo REST/WS client che chiami `acquire` con i nomi giusti
- **Zero modifiche** a `core/rate_limiter.py`

## 6. Test e debug

I test sono organizzati in due cartelle:

- `tests/unit/test_rate_limiter.py` — limiter locali, validazione argomenti, routing del `ResilientRateLimiter` (incluso half-open), factory, `peek()`. Nessun Redis: mock dove serve.
- `tests/integration/test_rate_limiter.py` — limiter Redis-based, `SlidingWindowManager`, `TokenBucketManager`, `ResilientRateLimiter` con Redis reale (db 15), `peek()` con verifica di "nessun side-effect".

Per eseguire con log visibile:

```bash
python -m unittest tests/unit/test_rate_limiter.py
```

Il livello di log è controllato da `PIPSTER_LOG_LEVEL` (default `INFO`). In `launch.json`, il profilo `Debug Unit Tests` imposta la variabile a `DEBUG` quando serve.

Il logging è configurato a livello di modulo con `logging.basicConfig`, con livello letto da `PIPSTER_LOG_LEVEL`. In A9 questa configurazione sarà centralizzata in `core/logging_setup.py` e condivisa con la produzione.

## 7. Riferimenti ADR

- **ADR-0002** — Sliding window atomica: design dello script Lua multi-key.
- **ADR-0004** — Fallback locale bounded: perché il fallback esiste, parametri, formula.
- **ADR-0005** — Composizione del fallback rate limiter: perché `ResilientRateLimiter` è un wrapper e non un'ereditarietà. Include il design half-open con sonda `ping()` (la sonda deve essere veloce per non bloccare `_probing` durante l'attesa dell'`acquire`).
