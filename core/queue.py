"""Coda bounded tra producer async e consumer, con backpressure (ADR-0013).

Il componente è disaccoppiato dalle risorse concrete: gestisce esclusivamente
il flusso tra un producer asincrono (es. callback WebSocket) e un consumer
asincrono (es. scrittura su Redis). Se la coda resta piena oltre ``put_timeout``,
solleva ``BackpressureTimeout`` (sottoclasse di ``FatalWorkerError``) per
forzare il fail-fast del worker, la chiusura delle risorse nel bootstrap e il
riavvio controllato del container.
"""
import asyncio
import logging
from typing import Awaitable, Callable, Generic, TypeVar
from math import isfinite

from core.exceptions import BackpressureTimeout, FatalWorkerError

logger = logging.getLogger(__name__)

T = TypeVar("T")


class BoundedMessageQueue(Generic[T]):
    """Coda bounded asincrona con gestione del backpressure end-to-end.

    - `put(msg)`: accoda con timeout. Su timeout, solleva `BackpressureTimeout`.
    - `consume(handler)`: loop infinito; re-raise `FatalWorkerError`, log altre eccezioni.

    Il backpressure è end-to-end: quando la coda è piena, `put` attende fino a
    `put_timeout`, bloccando il producer (che nel caso WS rallenta il listen
    loop e, tramite TCP, il server remoto). Se il timeout scade, la dipendenza
    a valle è considerata irraggiungibile e viene sollevata ``BackpressureTimeout``.

    Attributes:
        maxsize: Capacità massima della coda.
        qsize: Numero di messaggi attualmente in coda.
    """

    def __init__(self, maxsize: int, put_timeout: float, name: str = "BoundedQueue"):
        """Inizializza la coda bounded.

        Args:
            maxsize: Capacità massima della coda. Deve essere ``>= 1``.
            put_timeout: Tempo massimo di attesa in secondi su ``put`` prima
                di sollevare ``BackpressureTimeout``. Deve essere finito e ``> 0``.
            name: Identificativo della coda usato nei messaggi di log ed errore
                (es. ``"BTCUSDT:1m"``).

        Raises:
            ValueError: Se ``maxsize < 1`` oppure se ``put_timeout`` non è un
                numero finito maggiore di zero.
        """
        if maxsize < 1:
            raise ValueError(f"maxsize deve essere >= 1, ricevuto {maxsize}")
        if put_timeout <= 0 or not isfinite(put_timeout):
            raise ValueError(f"put_timeout deve essere > 0, ricevuto {put_timeout}")
        self._queue: asyncio.Queue[T] = asyncio.Queue(maxsize=maxsize)
        self._put_timeout = put_timeout
        self._name = name

    @property
    def maxsize(self) -> int:
        """Capacità massima della coda."""
        return self._queue.maxsize

    @property
    def qsize(self) -> int:
        """Numero di messaggi attualmente presenti in coda."""
        return self._queue.qsize()

    def name(self) -> str:
        """Nome identificativo della coda."""
        return self._name

    async def put(self, msg: T) -> None:
        """Accoda un messaggio applicando backpressure in caso di coda piena.

        Tenta prima un inserimento sincrono non bloccante per evitare overhead
        sul percorso veloce; solo se la coda è piena attende asincronamente
        fino a ``put_timeout`` secondi.

        Args:
            msg: Messaggio da inserire in coda.

        Raises:
            BackpressureTimeout: Se la coda rimane piena e l'inserimento non
                completa entro ``put_timeout`` secondi.
        """
        try:
            self._queue.put_nowait(msg)
            return
        except asyncio.QueueFull:
            pass  # Coda piena: slow-path con timeout

        try:
            # Richiede Python 3.11+. Su Python <= 3.10 usare asyncio.wait_for().
            async with asyncio.timeout(self._put_timeout):
                await self._queue.put(msg)
        except asyncio.TimeoutError:
            logger.error(
                "[%s] Coda piena (qsize=%d/%d) per %.1gs: dipendenza a valle "
                "non risponde. Forzo crash.",
                self._name, self._queue.qsize(), self._queue.maxsize,
                self._put_timeout,
            )
            raise BackpressureTimeout(
                f"Coda '{self._name}' piena per {self._put_timeout:.1g}s"
            ) from None

    async def consume(self, handler: Callable[[T], Awaitable[None]]) -> None:
        """Consuma messaggi in loop continuo invocando ``handler`` su ciascuno.

        Il loop termina esclusivamente in caso di cancellazione del task
        (``asyncio.CancelledError``) oppure quando ``handler`` solleva una
        ``FatalWorkerError``. Le altre eccezioni vengono loggate con stacktrace
        senza interrompere il consumo, così da isolare eventuali errori di
        parsing o validazione sul singolo messaggio.

        Args:
            handler: Funzione asincrona invocata per processare ogni singolo
                messaggio estratto dalla coda.

        Raises:
            FatalWorkerError: Se propagata da ``handler`` per errori critici
                irrecuperabili.
            asyncio.CancelledError: Se il task consumer viene cancellato.
        """
        while True:
            msg = await self._queue.get()
            try:
                await handler(msg)
            except FatalWorkerError:
                raise
            except Exception as exc:
                logger.exception(
                    "[%s] Errore nel processing (qsize=%d/%d):\n%s",
                    self._name, self._queue.qsize(),
                    self._queue.maxsize, exc,
                )
            finally:
                self._queue.task_done()