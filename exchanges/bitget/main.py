# main.py
"""Entry point dell'ingestion engine di Pipster.

Responsabilità (ADR-0010):
- Crea e chiude le risorse di lunga durata (Redis, REST client, WS client,
  rate limiter). Il worker le riceve iniettate e non le chiude.
- Installa i handler per SIGTERM/SIGINT e coordina lo shutdown via stop_event.
- Assembla le dipendenze e invoca `worker.run()` con timeout di sicurezza.

Configurazione (A9): caricata una volta via load_settings() (pydantic-settings).
Logging (A7): configurato una volta via configure() all'avvio.
"""
import asyncio
import logging
import signal
import sys

import redis.asyncio as redis
from pydantic import ValidationError
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from core.config import Settings, load_settings
from core.logging_setup import configure
from core.health import HealthServer, LoopLagMonitor, HealthStatus
from core.rate_limiter import build_resilient_sliding_window_manager
from exchanges.bitget.bitget_rest import BitgetRestClient, _ENDPOINT_BUCKETS
from exchanges.bitget.bitget_ws import BitgetWsClient
from exchanges.bitget.ingestion import BitgetIngestionWorker

# Logger unico, module-level, nome stabile (non dipende da __name__,
# che diventa "__main__" quando lanciato con `python -m`).
logger = logging.getLogger("exchanges.bitget.main")

# Timeout di shutdown: deve essere < stop_grace_period di Docker (35s)
SHUTDOWN_TIMEOUT_SEC = 30.0


def _build_bitget_buckets() -> dict[str, tuple[int, int]]:
    """Costruisce la mappa {nome: (limit, window_ms)} per build_resilient_manager.

    Riusa _ENDPOINT_BUCKETS di bitget_rest.py (unica fonte di verità per i path)
    e aggiunge il bucket globale `public_ip` (6000 req / 60s, ADR-0008).
    """
    buckets: dict[str, tuple[int, int]] = {"public_ip": (6000, 60_000)}
    for name, limit in _ENDPOINT_BUCKETS.values():
        buckets[name] = (limit, 1_000)
    return buckets


async def _run_until_stopped(
    worker, stop_event: asyncio.Event, timeout: float,
) -> int:
    """Esegue worker.run() finché stop_event non è settato, poi shutdown grace.

    Returns:
        0 se shutdown pulito (worker terminato entro timeout),
        1 se timeout o errore.
    """
    run_task = asyncio.create_task(worker.run())
    stop_task = asyncio.create_task(stop_event.wait())

    done, _ = await asyncio.wait(
        [run_task, stop_task], return_when=asyncio.FIRST_COMPLETED,
    )

    if run_task in done:
        # Worker terminato da solo (crash o uscita normale)
        stop_task.cancel()
        try:
            await stop_task
        except asyncio.CancelledError:
            pass
        exc = run_task.exception()
        if exc is not None:
            logger.error("Worker terminato con errore: %s", exc)
            return 1
        return 0

    # stop_event è stato settato: shutdown graceful
    try:
        await asyncio.wait_for(run_task, timeout=timeout)
        return 0
    except asyncio.TimeoutError:
        logger.warning(
            "Shutdown timeout (%.1fs) scaduto: forzo cancellazione", timeout,
        )
        try:
            await run_task
        except asyncio.CancelledError:
            pass
        return 1


async def main(
    *,
    settings: Settings | None = None,
    stop_event: asyncio.Event | None = None,
    install_signal_handlers: bool = True,
    configure_logging: bool = True,
) -> int:
    """Esegue il worker. Ritorna un exit code: 0 pulito, 1 errore fatale.

    Args:
        settings: config già validata. Se None, chiama load_settings()
            (può sollevare ValidationError, propagata al chiamante).
        stop_event: evento di stop iniettato (test). Se None, ne crea uno.
        install_signal_handlers: se True, installa SIGTERM/SIGINT (default).
        configure_logging: se True, chiama configure() con la config. I test
            possono passare False per non toccare il root logger globale.
    """
    if settings is None:
        settings = load_settings()

    if configure_logging:
        configure(
            level=settings.core.log_level,
            json_format=settings.core.log_json,
        )

    logger.info(
        "Avvio ingestion: %s %s %s (demo=%s, workers=%d)",
        settings.core.symbol,
        settings.core.timeframe,
        settings.core.inst_type,
        settings.bitget.demo,
        settings.rate_limit.expected_workers,
    )

    # --- stop_event e signal handler ---
    if stop_event is None:
        stop_event = asyncio.Event()

    if install_signal_handlers:
        def _on_signal(sig: signal.Signals) -> None:
            logger.info("Segnale %s ricevuto, avvio shutdown", sig.name)
            stop_event.set()

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, _on_signal, sig)

    # --- Risorse di lunga durata ---
    redis_client = redis.Redis(
        host=settings.redis.host,
        port=settings.redis.port,
        db=settings.redis.db,
        decode_responses=True,
        socket_timeout=settings.redis.socket_timeout,
        socket_connect_timeout=settings.redis.socket_connect_timeout,
        retry=Retry(NoBackoff(), 0),
    )

    rate_limiter = build_resilient_sliding_window_manager(
        redis_client,
        exchange="bitget",
        buckets=_build_bitget_buckets(),
        expected_workers=settings.rate_limit.expected_workers,
        safety_factor=settings.rate_limit.safety_factor,
        cooldown_sec=settings.rate_limit.cooldown_sec,
    )

    rest_client = BitgetRestClient(
        api_key=settings.bitget.api_key.get_secret_value(),
        secret_key=settings.bitget.api_secret.get_secret_value(),
        passphrase=settings.bitget.passphrase.get_secret_value(),
        demo=settings.bitget.demo,
        rate_limiter=rate_limiter,
        cb_failure_threshold=settings.core.cb_failure_threshold,
        cb_open_sec=settings.core.cb_open_sec,
        cb_enabled=settings.core.cb_enabled,
    )

    async def _before_send(payload: dict) -> dict:
        """Hook WS: consuma un token dal bucket globale prima di ogni send (ADR-0006 §7)."""
        await rate_limiter.acquire("public_ip")
        return payload

    ws_client = BitgetWsClient(
        private=False,
        demo=settings.bitget.demo,
        before_send=_before_send,
    )

    worker = BitgetIngestionWorker(
        symbol=settings.core.symbol,
        timeframe=settings.core.timeframe,
        inst_type=settings.core.inst_type,
        redis_client=redis_client,
        rest_client=rest_client,
        ws_client=ws_client,
        stop_event=stop_event,
        warmup_candles=settings.core.warmup_candles,
        queue_maxsize=settings.queue.queue_maxsize,
        put_timeout=settings.queue.put_timeout,
    )

    loop_lag = LoopLagMonitor(interval_sec=2.5)

    def _health_check() -> HealthStatus:
        """Composizione: status worker + metriche di loop lag (non nel worker)."""
        base = worker.is_healthy()
        details = dict(base.details)
        details.update(loop_lag.metrics_lag_ms)
        return HealthStatus(state=base.state, details=details)


    # Health server HTTP (A8). Espone /health e /status sulla porta configurata.
    # Startato PRIMA di _run_until_stopped: durante il warmup il check_fn
    # è già interrogabile (qsize=0 → healthy).
    health_server = HealthServer(
        port=settings.core.health_port,
        check_fn=_health_check,
    )

    # --- Esecuzione con shutdown coordinato ---
    exit_code = 0
    try:
        async with health_server:
            exit_code = await _run_until_stopped(worker, stop_event, SHUTDOWN_TIMEOUT_SEC)
    except asyncio.CancelledError:
        logger.info("Main cancellato durante l'esecuzione")
    except Exception:
        logger.exception("Errore fatale nel worker")
        exit_code = 1
    finally:
        logger.info("Chiusura risorse...")
        try:
            await ws_client.stop()
        except Exception:
            logger.exception("Errore chiusura WS client")
        try:
            await rest_client.close()
        except Exception:
            logger.exception("Errore chiusura REST client")
        try:
            await redis_client.aclose()
        except Exception:
            logger.exception("Errore chiusura Redis")
        logger.info("Shutdown completato (exit=%d)", exit_code)

    return exit_code


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except ValidationError as e:
        print(
            f"Configurazione non valida:\n{e}\n"
            f"Vedi docs/guides/deployment.md per le variabili richieste.",
            file=sys.stderr,
        )
        sys.exit(1)