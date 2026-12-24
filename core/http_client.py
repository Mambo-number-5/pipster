import time
import asyncio
import logging
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

import aiohttp

from core.utils import retry_async
from core.exceptions import (RetryableWithDelay, NonRetriableHttpError,
                             RateLimitError, ServerError, CircuitOpenError,)

logger = logging.getLogger(__name__)



_DEFAULT_RETRY_EXCEPTIONS: Tuple[type, ...] = (
    aiohttp.ClientError,
    asyncio.TimeoutError,
    ConnectionError,
    OSError,
    RateLimitError,
    ServerError,
)

# Status che indicano "aspetta Retry-After e ritenta"
_RETRY_AFTER_STATUSES: frozenset[int] = frozenset({429, 503})

# Status che indicano un ban: non ritentare, ma porta il delay al chiamante
_BAN_STATUSES: frozenset[int] = frozenset({418})

def _compute_delay(exc: BaseException, attempt: int) -> float | None:
    """Ritorna un delay esplicito per eccezioni RetryableWithDelay, altrimenti None."""
    if isinstance(exc, RetryableWithDelay):
        return exc.delay
    return None


class AsyncHttpClient:
    """Client HTTP asincrono basato su aiohttp con gestione thread-safe della sessione e retry automatici."""

    def __init__(self,
                 default_timeout: Optional[aiohttp.ClientTimeout] = None,
                 *,
                 cb_failure_threshold: int = 3,
                 cb_open_sec: float = 30.0,
                 cb_enabled: bool = True,) -> None:
        """Inizializza il client HTTP.

        Args:
            default_timeout: Timeout predefinito per le chiamate HTTP (default: 10s).
            cb_failure_threshold: Numero di fallimenti consecutivi per aprire il circuit breaker.
            cb_open_sec: Durata in secondi per cui il circuit breaker rimane aperto.
            cb_enabled: Se True, abilita il circuit breaker.
        """
        self._session: Optional[aiohttp.ClientSession] = None
        self._lock = asyncio.Lock()
        self._default_timeout = default_timeout or aiohttp.ClientTimeout(total=10)
        # Circuit breaker
        self._cb_enabled: bool = cb_enabled
        self._cb_failures: int = 0
        self._cb_open_until: float = 0.0
        self._cb_probing: bool = False
        self._cb_threshold: int = cb_failure_threshold
        self._cb_open_sec: float = cb_open_sec

    def _cb_check(self) -> bool:
        """Verifica lo stato del CB.

        Returns:
            bool: True se questa chiamata è la sonda half-open (deve resettare
                `_cb_probing` in finally). False se CLOSED o cb_enabled=False.

        Raises:
            CircuitOpenError: CB aperto in cooldown o sonda già in volo.
        """
        if not self._cb_enabled:
            return False
        now = time.monotonic()
        if self._cb_open_until > now:
            raise CircuitOpenError(
                f"HTTP CB open for {self._cb_open_until - now:.1f}s",
                retry_after_sec=self._cb_open_until - now,
            )
        elif self._cb_open_until > 0:
            if self._cb_probing:
                raise CircuitOpenError("HTTP CB half-open: probe in flight")
            self._cb_probing = True
            return True
        return False

    def _cb_record_failure(self, was_half_open: bool, exc: BaseException) -> None:
        """Registra un failure CB (5xx o network). Apre se soglia raggiunta."""
        if not self._cb_enabled:
            return
        now = time.monotonic()
        if was_half_open:
            self._cb_open_until = now + self._cb_open_sec
            logger.warning("HTTP CB probe failed, reopen for %.1fs: %s",
                           self._cb_open_sec, exc)
            return
        self._cb_failures += 1
        if self._cb_failures >= self._cb_threshold:
            self._cb_open_until = now + self._cb_open_sec
            self._cb_failures = 0
            logger.warning("HTTP CB opened for %.1fs after %d failures: %s",
                           self._cb_open_sec, self._cb_threshold, exc)

    def _cb_record_success(self, was_half_open: bool) -> None:
        """Registra successo o 4xx (server reachable): resetta CB."""
        if not self._cb_enabled:
            return
        if was_half_open:
            logger.info("HTTP CB probe succeeded, circuit closed")
        self._cb_failures = 0
        self._cb_open_until = 0.0

    @property
    def cb_state(self) -> dict[str, Any]:
        """Snapshot del circuit breaker per /status.

        Returns:
            {"state": "closed"|"open"|"half_open",
             "failures": int,
             "open_remaining_sec": float}
        """
        now = time.monotonic()
        if self._cb_open_until > now:
            state = "open"
        elif self._cb_open_until > 0:
            state = "half_open"
        else:
            state = "closed"
        return {
            "state": state,
            "failures": self._cb_failures,
            "open_remaining_sec": round(max(0.0, self._cb_open_until - now), 1),
        }

    async def _get_session(self) -> aiohttp.ClientSession:
        """Garantisce la creazione di una singola ClientSession legata all'event loop corrente.

        Returns:
            aiohttp.ClientSession: La sessione HTTP attiva.
        """
        if self._session is None or self._session.closed:
            async with self._lock:
                if self._session is None or self._session.closed:
                    self._session = aiohttp.ClientSession(timeout=self._default_timeout)
        return self._session

    async def _request_with_retry(
        self,
        method: str,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        params: Optional[Dict[str, Any]] = None,
        json_data: Optional[Dict[str, Any]] = None,
        data: Any = None,
        timeout: Optional[aiohttp.ClientTimeout] = None,
        max_retries: int = 3,
        base_delay: float = 1.0,
        retry_exceptions: Tuple[type, ...] = _DEFAULT_RETRY_EXCEPTIONS,
        before_attempt: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> Any:
        """Esegue una richiesta HTTP generica incapsulata nella logica di retry.

        Args:
            method: Metodo HTTP (GET, POST, PUT, DELETE, etc.).
            url: Endpoint della richiesta.
            headers: Header HTTP opzionali.
            params: Query parameters opzionali.
            json_data: Payload JSON per POST/PUT.
            data: Form data o body grezzo opzionale.
            timeout: Custom timeout per la singola richiesta.
            max_retries: Numero massimo di tentativi in caso di errore transient.
            base_delay: Ritardo base tra i tentativi in secondi.
            retry_exceptions: Tupla delle eccezioni che innescano il retry.
            before_attempt: Hook opzionale da eseguire prima di ogni tentativo.

        Returns:
            Any: Contenuto JSON decodificato o stringa di testo della risposta.
        """
        async def _do_request() -> Any:
            if before_attempt is not None:
                await before_attempt()
            session = await self._get_session()
            req_timeout = timeout or self._default_timeout

            async with session.request(
                method=method.upper(),
                url=url,
                headers=headers,
                params=params,
                json=json_data,
                data=data,
                timeout=req_timeout,
            ) as response:

                # Legge il body per errori: ClientResponseError
                # non lo porta. Va letto prima di qualsiasi raise,
                # altrimenti il context manager chiude la connessione
                # senza che il body sia mai stato consumato.

                body_preview = ""

                if response.status >= 400:
                    try:
                        body_preview = await response.text()
                    except Exception:
                        body_preview = "<unreadable body>"
                    logger.warning("HTTP %d su %s %s — body: %s",
                        response.status, method.upper(), url, body_preview[:500],)
                
                if response.status in _RETRY_AFTER_STATUSES:
                    retry_after = response.headers.get("Retry-After")
                    
                    if retry_after is not None:
                        delay = float(retry_after)
                        wait_str = f"{delay:.2f}s"
                    else:
                        delay= None
                        wait_str = "assente (backoff standard)"

                    logger.warning("HTTP %d su %s %s — Retry-After=%s",
                        response.status, method.upper(), url, wait_str)
                    raise RateLimitError(delay=delay, status=response.status,
                                            body=body_preview, url=url,)
                elif response.status in _BAN_STATUSES:
                    header = response.headers.get("Retry-After")

                    if header is not None:
                        retry_after = float(header)
                        wait_str = f"{retry_after:.1f}s"
                    else:
                        retry_after = None
                        wait_str = "assente"
                    
                    logger.error(
                        "HTTP %d (ban) su %s %s — Retry-After=%s. Non ritento.",
                        response.status, method.upper(), url, wait_str,
                    )
                    raise NonRetriableHttpError(response.status, body_preview, url, retry_after=retry_after,)

                elif 400 <= response.status < 500:
                    logger.warning("HTTP %d su %s %s (non ritentato)", response.status, method.upper(), url)
                    raise NonRetriableHttpError(response.status, body_preview, url)

                elif 500 <= response.status < 600:
                    logger.warning("HTTP %d su %s %s (ritento)", response.status, method.upper(), url)
                    raise ServerError(response.status, body_preview, url)

                if response.status == 204:
                    return None

                try:
                    return await response.json()
                except (aiohttp.ContentTypeError, ValueError):
                    return await response.text()

        was_half_open = self._cb_check()
        try:
            result = await retry_async(
                _do_request,
                max_retries=max_retries,
                base_delay=base_delay,
                exceptions=retry_exceptions,
                compute_delay=_compute_delay,
            )
        except NonRetriableHttpError as e:
            # 4xx (e 418 ban): server ha risposto → reachable.
            self._cb_record_success(was_half_open)
            raise
        except RateLimitError as e:
            # 429 → server reachable → reset. 503 → server down → failure.
            if e.status >= 500:
                self._cb_record_failure(was_half_open, e)
            else:
                self._cb_record_success(was_half_open)
            raise
        except ServerError as e:
            # 5xx: server down → failure
            self._cb_record_failure(was_half_open, e)
            raise
        except RetryableWithDelay:
            # Business transient error (es. BitgetRetryableError): server reachable → success
            # (normalmente sollevata fuori da _request_with_retry; qui per robustezza futura)
            self._cb_record_success(was_half_open)
            raise
        except (asyncio.TimeoutError, OSError, ConnectionError,
                aiohttp.ClientError) as e:
            # Network error o timeout: failure
            self._cb_record_failure(was_half_open, e)
            raise
        except Exception:
            # Bug o eccezione inattesa: CB invariato, propaga
            raise
        else:
            self._cb_record_success(was_half_open)
            return result
        finally:
            if was_half_open:
                self._cb_probing = False

    async def get(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[aiohttp.ClientTimeout] = None,
        max_retries: int = 3,
        base_delay: float = 1.0,
        retry_exceptions: Tuple[type, ...] = _DEFAULT_RETRY_EXCEPTIONS,

        before_attempt: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> Any:
        """Esegue una richiesta HTTP GET asincrona con supporto retry.

        Args:
            url: Target URL.
            headers: Header HTTP opzionali.
            params: Query parameters.
            timeout: Custom timeout.
            max_retries: Numero massimo di tentativi.
            base_delay: Delay di base tra i retry.
            retry_exceptions: Eccezioni che innescano il retry.
            before_attempt: Hook pre-tentativo.

        Returns:
            Any: Risposta JSON o testo.
        """
        return await self._request_with_retry(
            "GET",
            url,
            headers=headers,
            params=params,
            timeout=timeout,
            max_retries=max_retries,
            base_delay=base_delay,
            retry_exceptions=retry_exceptions,
            before_attempt=before_attempt,
        )

    async def post(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        json_data: Optional[Dict[str, Any]] = None,
        data: Any = None,
        timeout: Optional[aiohttp.ClientTimeout] = None,
        max_retries: int = 3,
        base_delay: float = 1.0,
        retry_exceptions: Tuple[type, ...] = _DEFAULT_RETRY_EXCEPTIONS,
        before_attempt: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> Any:
        """Esegue una richiesta HTTP POST asincrona con supporto retry.

        Args:
            url: Target URL.
            headers: Header HTTP opzionali.
            json_data: Payload serializzabile in JSON.
            data: Form data o payload binario/testuale.
            timeout: Custom timeout.
            max_retries: Numero massimo di tentativi.
            base_delay: Delay di base tra i retry.
            retry_exceptions: Eccezioni che innescano il retry.
            before_attempt: Hook pre-tentativo.

        Returns:
            Any: Risposta JSON o testo.
        """
        return await self._request_with_retry(
            "POST",
            url,
            headers=headers,
            json_data=json_data,
            data=data,
            timeout=timeout,
            max_retries=max_retries,
            base_delay=base_delay,
            retry_exceptions=retry_exceptions,
            before_attempt=before_attempt,
        )

    async def delete(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        params: Optional[Dict[str, Any]] = None,
        json_data: Optional[Dict[str, Any]] = None,
        timeout: Optional[aiohttp.ClientTimeout] = None,
        max_retries: int = 3,
        base_delay: float = 1.0,
        retry_exceptions: Tuple[type, ...] = _DEFAULT_RETRY_EXCEPTIONS,
        before_attempt: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> Any:
        """Esegue una richiesta HTTP DELETE asincrona con supporto retry.

        Args:
            url: Target URL.
            headers: Header HTTP opzionali.
            params: Query parameters.
            json_data: Payload JSON facoltativo.
            timeout: Custom timeout.
            max_retries: Numero massimo di tentativi.
            base_delay: Delay di base tra i retry.
            retry_exceptions: Eccezioni che innescano il retry.
            before_attempt: Hook pre-tentativo.

        Returns:
            Any: Risposta JSON o testo.
        """
        return await self._request_with_retry(
            "DELETE",
            url,
            headers=headers,
            params=params,
            json_data=json_data,
            timeout=timeout,
            max_retries=max_retries,
            base_delay=base_delay,
            retry_exceptions=retry_exceptions,
            before_attempt=before_attempt,
        )

    async def close(self) -> None:
        """Chiude la sessione aiohttp attiva rilasciando le risorse di rete correlate."""
        if self._session and not self._session.closed:
            await self._session.close()
            logger.info("AsyncHttpClient: sessione chiusa")