"""Eccezioni condivise dal transport e dagli adapter exchange."""


class RetryableWithDelay(Exception):
    """Indica 'aspetta N secondi e ritenta' (delay indicato dal server).

    Usata da:
    - `RateLimitError` (HTTP 429 con Retry-After) nel transport
    - Errori business-specifici degli exchange che vogliono un delay esplicito

    Il `retry_async` riconosce questa classe e usa `.delay` come override
    del backoff calcolato. Se un'eccezione non estende questa classe, si usa
    il backoff standard.
    """

    def __init__(self, delay: float | None = None, message: str = ""):
        message_delay = f"retry after {delay}s" if delay is not None else "generic retrayable"
        super().__init__(message or message_delay)
        self.delay = delay


class HttpStatusError(Exception):
    """Errore HTTP con status, body e url della risposta.

    Base comune per tutti gli errori HTTP non-2xx. Il body è troncato a 500
    caratteri per evitare payload abnormi. Permette all'adapter di parsare
    il codice business dell'exchange (es. Bitget 40006/40008/40009).
    """

    def __init__(self, status: int, body: str, url: str):
        super().__init__(f"HTTP {status} su {url}")
        self.status = status
        self.body = body
        self.url = url


class NonRetriableHttpError(HttpStatusError):
    """HTTP 4xx o 418 (ban): non ritentabile.

    `retry_after` è opzionale: presente su 418 (ban Binance), assente sugli
    altri 4xx. Esposto per informare il chiamante della durata della penalità,
    non per il retry loop.
    """

    def __init__(self, status: int, body: str, url: str, retry_after: float | None = None):
        super().__init__(status, body, url)
        self.retry_after = retry_after


class ServerError(HttpStatusError):
    """HTTP 5xx: transient, ritentabile con backoff standard."""


class RateLimitError(RetryableWithDelay):
    """HTTP 429/503 con Retry-After opzionale, ritentabile.

    Espone sia `.delay` (per `retry_async` via `compute_delay`) sia
    `.status`/`.body`/`.url` (per diagnostica e per adapter che volessero
    parsare il body).
    """

    def __init__(self, delay: float | None, status: int, body: str, url: str):
        super().__init__(delay=delay, message=f"HTTP {status} su {url}")
        self.status = status
        self.body = body
        self.url = url


class FatalWorkerError(RuntimeError):
    """Errore fatale: il worker non può continuare, deve crashare.

    Il bootstrap (`exchanges/<x>/main.py`) chiude le risorse e ritorna exit 1.
    Docker (`restart: unless-stopped`) riavvia il container. Il warm-up
    al riavvio recupera il gap.
    """


class RedisUnavailableError(FatalWorkerError):
    """Redis inutilizzabile persistentemente (soglia ADR-0012 superata,
    o coda bounded piena per timeout, ADR-0013)."""


class WatchdogTriggeredError(FatalWorkerError):
    """Il watchdog ha rilevato un guasto persistente che richiede il riavvio del worker.

    Sollevata quando un watchdog interno (es. ``BitgetWsClient._watchdog``)
    rileva che una condizione di degrado è durata oltre la soglia configurata
    e non può essere recuperata senza un restart del processo.

    Casi d'uso previsti:

    - **WebSocket disconnesso persistentemente**: il ``_reconnect_loop`` del
      transport non riesce a ristabilire la connessione dopo N check
      consecutivi (default: 3 x 30s = 90s). Sollevata da
      ``BitgetWsClient._watchdog``. Il worker propaga al bootstrap, che chiude
      le risorse e termina con exit code 1. Docker riavvia il container
      (``restart: unless-stopped``) e il warm-up recupera il gap.

    Attributi:
        component (str): Nome del componente che ha attivato il watchdog
            (es. ``"BitgetWsClient"``, ``"AsyncWsClient"``).
        elapsed_sec (float): Tempo trascorso nella condizione di degrado
            prima dell'attivazione della soglia.

    Note:
        Eredita da ``FatalWorkerError`` perché la gestione è identica agli
        altri errori fatali: ``AsyncWsClient._invoke_callback`` e
        ``BitgetWsClient._invoke_callback`` re-sollevano ``FatalWorkerError``
        senza catturarla, il worker propaga al bootstrap, il container
        riavvia. Distinguere il tipo specifico serve solo per logging e
        diagnostica.
    """

    def __init__(
        self,
        component: str,
        elapsed_sec: float,
        message: str | None = None,
    ):
        if message is None:
            message = (
                f"{component}: watchdog attivato dopo {elapsed_sec:.0f}s "
                f"in stato di degrado"
            )
        super().__init__(message)
        self.component = component
        self.elapsed_sec = elapsed_sec


class BackpressureTimeout(FatalWorkerError):
    """La coda bounded è rimasta piena oltre il timeout: la dipendenza a valle non risponde.

    Sollevata da `core.queue.BoundedMessageQueue.put()` quando il producer
    attende più di `put_timeout` per accodare un messaggio. Indica che il
    consumer (che scrive su Redis o altro downstream) è bloccato.

    Generica per scelta: il componente `BoundedMessageQueue` non conosce
    la dipendenza a valle (Redis oggi, altro domani). Il worker concreto
    può wrapparla in un'eccezione più specifica.
    """

class CircuitOpenError(Exception):
    """Circuit breaker aperto: nessuna richiesta HTTP è stata effettuata.

    Il chiamante (warm-up, gap-fill, sync_time) può trattarla come
    `NonRetriableHttpError`: "non ritentare adesso". Non è `FatalWorkerError`:
    il worker deve degradare e riprovare dopo il cooldown.

    Attributes:
        retry_after_sec: secondi mancanti alla riapertura (informativo).
    """

    def __init__(self, message: str, *, retry_after_sec: float = 0.0) -> None:
        super().__init__(message)
        self.retry_after_sec = retry_after_sec