"""Health server HTTP minimal per worker (A8).

Espone due endpoint:
- GET /health  → 200 "healthy"/"degraded" oppure 503 "unhealthy"
  (usato da Docker HEALTHCHECK e K8s liveness probe).
- GET /status  → JSON {"state": ..., "details": {...}} con stessa semantica
  HTTP (200/503), per debug/visibilità umana.

`check_fn` è invocata a ogni richiesta (nessuna cache): è un check locale,
veloce, deve riflettere lo stato corrente. Su eccezione, il server mappa
a unhealthy con il messaggio di errore in `details.error` (per debug).
"""

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Literal
from itertools import islice
import asyncio
import time

from aiohttp import web
from pyparsing.common import deque

logger = logging.getLogger(__name__)

# Stato di salute del worker. `Literal` per type safety (Pylance).
type HealthState = Literal["healthy", "degraded", "unhealthy"]


@dataclass(frozen=True)
class HealthStatus:
    """Snapshot dello stato di salute del worker.

    Immutabile (frozen): viene prodotto da `check_fn` a ogni richiesta e non
    deve essere mutato dopo la creazione. Uso tramite le factory
    `healthy()` / `degraded()` / `unhealthy()`.

    Attributes:
        state: uno di "healthy", "degraded", "unhealthy".
        details: dizionario libero di dettagli diagnostici (queue_size,
            ws_connected, ecc.). Incluso in `/status` ma non in `/health`.
    """

    state: HealthState
    details: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def healthy(cls, **details: Any) -> "HealthStatus":
        """Crea uno stato healthy con dettagli arbitrari."""
        return cls(state="healthy", details=dict(details))

    @classmethod
    def degraded(cls, **details: Any) -> "HealthStatus":
        """Crea uno stato degraded (worker vivo ma in sofferenza, es. coda ≥90%)."""
        return cls(state="degraded", details=dict(details))

    @classmethod
    def unhealthy(cls, **details: Any) -> "HealthStatus":
        """Crea uno stato unhealthy (worker non in grado di servire)."""
        return cls(state="unhealthy", details=dict(details))

    @property
    def http_status(self) -> int:
        """Codice HTTP da restituire: 200 per healthy/degraded, 503 per unhealthy."""
        return 503 if self.state == "unhealthy" else 200


class HealthServer:
    """Server HTTP per healthcheck e status.

    Context manager: `async with HealthServer(...) as srv:` avvia e ferma il
    server automaticamente. In alternativa, chiamare `await start()` e
    `await stop()` esplicitamente (per gestione manuale del ciclo di vita).

    `check_fn` è una funzione sincrona `() -> HealthStatus` invocata a ogni
    richiesta. Deve essere veloce (no I/O bloccante): se in futuro servirà
    ping Redis o simile, cambiare firma a `Awaitable[HealthStatus]` e rendere
    `_safe_check` async (vedi doc di `_safe_check`).
    """

    def __init__(
        self,
        port: int,
        check_fn: Callable[[], HealthStatus],
        host: str = "0.0.0.0",
    ) -> None:
        """Inizializza il server.

        Args:
            port: porta TCP su cui ascoltare. `0` = porta effimera scelta
                dall'OS (utile nei test; leggere `bound_port` dopo `start()`).
            check_fn: funzione sincrona che ritorna lo stato corrente. Chiamata
                a ogni richiesta HTTP, mai cachata.
            host: interfaccia di bind. Default `0.0.0.0` (K8s ready).
        """
        self._port = port
        self._host = host
        self._check_fn = check_fn
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None

    async def start(self) -> None:
        """Avvia il server HTTP.

        Crea l'Application con le route `/health` e `/status`, setup del
        runner aiohttp e binding della porta. Idempotente: se già avviato,
        non fa nulla (verifica su `_runner`).

        Raises:
            OSError: se la porta è già in uso o il bind fallisce.
        """
        if self._runner is not None:
            return
        app = web.Application()
        app.router.add_get("/health", self._handle_health)
        app.router.add_get("/status", self._handle_status)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, host=self._host, port=self._port)
        await self._site.start()
        logger.info(
            "HealthServer in ascolto su %s:%d",
            self._host, self.bound_port or self._port,
        )

    async def stop(self) -> None:
        """Ferma il server HTTP e rilascia le risorse.

        Idempotente: se non è avviato, non fa nulla. Dopo `stop()`,
        `bound_port` torna `None`.
        """
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None
            logger.info("HealthServer fermato")

    @property
    def bound_port(self) -> int | None:
        """Porta effettivamente bindata, o `None` se il server non è avviato.

        Utile quando si avvia con `port=0`: dopo `start()`, questo valore
        contiene la porta effimera scelta dall'OS.
        """
        if self._site is None:
            return None
        # aiohttp web.Server espone .sockets (lista di socket.socket).
        # getsockname() ritorna (host, port) per AF_INET.
        sockets = getattr(self._site._server, "sockets", None) or []
        if not sockets:
            return None
        return sockets[0].getsockname()[1]

    async def __aenter__(self) -> "HealthServer":
        """Context manager: avvia il server ed entra nel blocco."""
        await self.start()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        """Context manager: ferma il server all'uscita (normale o eccezione)."""
        await self.stop()

    def _safe_check(self) -> HealthStatus:
        """Invoca `check_fn` catturando eccezioni.

        Su eccezione logga l'errore e ritorna `HealthStatus.unhealthy(error=...)`,
        così l'endpoint `/status` mostra il traceback in `details.error`. Mai
        propaga: il server HTTP non deve mai crashare per un bug di check_fn.

        Nota sincronia: `check_fn` è sync (vedi doc di HealthServer). Se in
        futuro diventerà async (es. ping Redis), questo metodo diventerà
        `async def` e i due handler dovranno fare `await self._safe_check()`.
        """
        try:
            return self._check_fn()
        except Exception as e:
            logger.exception("Errore in check_fn: %s", e)
            return HealthStatus.unhealthy(error=str(e))

    async def _handle_health(self, request: web.Request) -> web.Response:
        """Handler per GET /health. Risposta testuale con codice 200/503.

        Usato da Docker HEALTHCHECK e K8s liveness probe. Il body è
        "healthy" / "degraded" / "unhealthy" per debug umano.
        """
        status = self._safe_check()
        return web.Response(status=status.http_status, text=status.state)

    async def _handle_status(self, request: web.Request) -> web.Response:
        """Handler per GET /status. Risposta JSON con state + details.

        Semantica HTTP identica a /health (200/503), ma payload JSON per
        ispezione/diagnostica (queue_size, ws_connected, ecc.).
        """
        status = self._safe_check()
        return web.json_response(
            {"state": status.state, "details": status.details},
            status=status.http_status,
        )


class LoopLagMonitor:
    """Misura il drift tra il timer atteso e l'attual wakeup del loop."""

    MAX_SAMPLES = 1000 # max campioni da tenere in memoria

    def __init__(self, interval_sec: float = 2.5) -> None:
        """Inizializza il monitor.

        Args:
            interval_sec: intervallo tra campioni in secondi (default 2.5s).
                Deve essere > 0 e <= 60 (per permettere la finestra 60s).

        Raises:
            ValueError: se `interval_sec` non è nel range (0, 60].
        """
        if interval_sec <= 0:
            raise ValueError(f"interval_sec deve essere > 0, ricevuto {interval_sec}")
        elif interval_sec > 60:
            raise ValueError(
                f"interval_sec deve essere <= 60 (finestra 60s), ricevuto {interval_sec}")

        self._interval = interval_sec
        self.info_dict: dict[int, str] = dict()

        for i in (60, 300):
            samples = int(i / interval_sec)
            if samples > self.MAX_SAMPLES:
                t_i = samples * interval_sec
                logger.warning(
                    "LoopLagMonitor: intervallo troppo piccolo per finestra %ds: "
                    "max campioni = %d, richiesti = %d (%.1fs).",
                    i, self.MAX_SAMPLES, samples, t_i
                )
                name_samples = f"{t_i:.1f}s"
                self.info_dict[self.MAX_SAMPLES] = name_samples
                samples = self.MAX_SAMPLES
                break
            self.info_dict[samples] = f"{i}s"
            
        # Deque circolare: dimensione = finestra più lunga (300s). I campioni
        # più vecchi vengono scartati automaticamente (maxlen).
        self._samples: deque[float] = deque(maxlen=samples)
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        """Avvia il task di campionamento in background.

        Idempotente: se già avviato, non fa nulla.
        """
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._run())


    async def stop(self) -> None:
        """Ferma il task di campionamento.
        Idempotente: se non avviato, non fa nulla. `_task` viene settato a
        `None` PRIMA di attendere la cancellazione, così anche un'eccezione
        imprevista non lascia il riferimento pendente.
        """
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    @property
    def metrics_lag_ms(self) -> dict[str, float]:
        """Ritorna il massimo drift (lag) in ms per ciascuna finestra.

        Ritorna un dizionario con chiavi `max_lag_60s`, `max_lag_300s`, o
        in base al periodo di campionamento se MAX_SAMPLE vengono superati
        e valori float (millisecondi). Se non ci sono campioni, ritorna 0.0.
        """
        count: int = 0
        m2: float = 0.0
        mean: float = 0.0
        max_lag: float = 0.0
        stats: dict[str, float] = {}

        target_samples = self.info_dict.keys()
        for count, lag in enumerate(reversed(self._samples), 1):
            if lag > max_lag:
                max_lag = lag
            delta = lag - mean
            mean += delta / count
            delta2 = lag - mean
            m2 += delta * delta2
            if count in target_samples:
                name = self.info_dict[count]
                stats["max_lag_" + name] = max_lag
                stats["mean_lag_" + name] = mean
                if count > 1:
                    stats["stddev_lag_" + name] = (m2 / (count - 1)) ** 0.5
                else:
                    stats["stddev_lag_" + name] = 0.0

        return stats

    async def _run(self) -> None:
        """Loop di campionamento: ogni `interval_sec` misura il lag del loop.

        Il lag è `(now - last - interval) * 1000` ms: quanto il wakeup
        effettivo è in ritardo rispetto al timer previsto. Valori >0
        indicano blocco del loop (GC, codice sync, contesa). Campiona in
        modo indefinito finché il task non viene cancellato da `stop()`.
        """
        last = time.monotonic()
        while True:
            await asyncio.sleep(self._interval)
            now = time.monotonic()
            lag_ms = max(0.0, (now - last - self._interval) * 1000)
            # Il max di finestra breve: cattura il picco, non la media
            self._samples.append(lag_ms)
            last = now
    