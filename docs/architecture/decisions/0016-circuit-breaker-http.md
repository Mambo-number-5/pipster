# ADR-0016: Circuit breaker nel transport HTTP (AsyncHttpClient)

**Data**: 2026-12-22
**Stato**: Accettato
**Decisori**: [owner]

## Contesto

`AsyncHttpClient._request_with_retry` gestisce errori transitori (5xx, 429, timeout, network) via `retry_async` con backoff+jitter. Se il server HTTP remoto è irraggiungibile in modo persistente (manutenzione, outage, IP bannato), ogni chiamata esaurisce i retry e solleva l'eccezione, ma il chiamante successivo ritenta da capo: budget rate limiter consumato inutilmente, log rumorosi, loop di attesa indefinita.

`BaseIngestionWorker._warmup_storico` e `_fill_gap` catturano `Exception` e degradano (warm-up → modalità solo live; gap-fill → break). Ma senza un meccanismo esplicito di "smettere di chiamare per X secondi", ogni iterazione dei loop REST ritenta.

## Decisione

Circuit breaker half-open inline in `AsyncHttpClient._request_with_retry` (funnel unico di tutte le chiamate HTTP), con stato compatto:
`_cb_failures`, `_cb_open_until`, `_cb_probing`, `_cb_enabled`.

- **CLOSED**: chiamata normale. `ServerError` (5xx), `RateLimitError` con `status >= 500` (503), timeout/network incrementano `_cb_failures`. `NonRetriableHttpError` (4xx/418), `RateLimitError` 429, successo → `_cb_record_success` (server reachable).
- **OPEN**: dopo `cb_failure_threshold` failure consecutive (default 3), `_cb_check` solleva `CircuitOpenError` senza toccare HTTP né rate limiter, per `cb_open_sec` (default 30s).
- **HALF_OPEN**: dopo `cb_open_sec`, la prima chiamata è la sonda (probe-on-call, `_cb_probing` previene sonde concorrenti). Successo → CLOSED. Failure → OPEN per altri `cb_open_sec`.

`CircuitOpenError` (in `core/exceptions.py`) è `Exception`, **non** `FatalWorkerError`: warm-up e gap-fill la catturano nei loro `except Exception` esistenti e degradano. Il worker NON deve crashare su un outage HTTP; deve degradare e riprovare dopo il cooldown.

Config: `CoreSettings.cb_failure_threshold` (env `CB_FAILURE_THRESHOLD`, default 3, ge=1) e `CoreSettings.cb_open_sec` (env `CB_OPEN_SEC`, default 30.0, gt=0). `cb_enabled` è constructor param (non esposto da config) per
disabilitare il CB nei test retry-only.

## Alternative considerate

1. **CB in `BitgetRestClient`** (exchange-specific): perde la riusabilità cross-exchange. Per-attempt (in AsyncHttpClient) apre il CB più velocemente di per-fetch (in BitgetRestClient): con `retry_async` interno, 1 fetch con 6 HTTP attempts = 6 CB failures in AsyncHttpClient vs 1 CB failure in BitgetRestClient. Scartata.
2. **Estrarre `core/circuit_breaker.py` condiviso con `ResilientRateLimiter`** (ADR-0014): semantiche diverse (fallback vs fail-fast; probe `ping()` vs probe-on-call). Servirebbero 2-3 flag di modalità = config soup per 2 usi. Scartata per YAGNI. Rivalutare a un terzo uso concreto.
3. **CB con hook `cb_failure_predicate: Callable[[Exception], bool]`**: YAGNI. I default (5xx/timeout/network failure; 4xx/429 success) sono universali HTTP. Aggiungere predicate quando servirà un override exchange-specifico.
4. **Solo `retry_async`, senza CB**: non protegge budget durante outage persistenti. Scartata.
5. **CB esterno (Envoy / Sidecar)**: overkill per container singolo. Scartata.
6. **CB con sonda `ping()` separato** (come `ResilientRateLimiter`): non necessario, `_request` è ~50ms e non blocca decine di coroutine. La sonda è la chiamata stessa. Scartata.

## Conseguenze

**Positive**:

- Budget rate limiter preservato durante outage HTTP persistente (CB apre in `3 × retry_esaurito` vs `retry infinito` del chiamante)
- Recovery esplicita: dopo `cb_open_sec`, sonda decide se chiudere
- Riusabile da tutti gli exchange futuri (agnostico al transport)
- Per-attempt: apre prima (risparmia più budget) di CB per-fetch

**Negative**:

- `CircuitOpenError` va documentata nei chiamanti (warm-up, gap-fill): la catturano già via `except Exception`
- Due state machine "simili" (rate limiter CB, HTTP CB) — accettato per YAGNI

**Neutre**:

- `retry_async` fa il suo lavoro (transitori all'interno di una chiamata). Il CB conta chiamate che hanno esaurito il retry, non tentativi singoli — beh, per-attempt: conta ogni attempt dentro retry_async come failure CB se solleva. Vedi sopra: per-attempt apre più veloce.
- `RateLimitError` 429 non apre il CB (server reachable, gestito dal rate limiter). 503 sì (5xx).
- Retryable exchange specifici come `BitgetRetryableError` (business code 40725): nascono in `_handle_business_code` fuori da `_request_with_retry` → non attraversa il CB. Aggiunto `except RetryableWithDelay` → CB success per robustezza futura.

## Riferimenti

- Moduli: `core/http_client.py`, `core/exceptions.py`, `core/config.py`, `exchanges/bitget/bitget_rest.py`, `exchanges/bitget/main.py`
- Test: `tests/unit/core/test_http_client.py` (`TestAsyncHttpClientCircuitBreaker`, 10 test), `tests/unit/core/test_config.py` (2 test range)
- ADR: ADR-0014 (CB rate limiter, semantica diversa), ADR-0015 (config/logging)
- Config: `CB_FAILURE_THRESHOLD` (default 3), `CB_OPEN_SEC` (default 30.0)
