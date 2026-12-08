# main.py
"""Entry point dell'ingestion engine di Pipster.

Responsabilità (ADR-0010):
- Crea e chiude le risorse di lunga durata (Redis, REST client, WS client,
  rate limiter). Il worker le riceve iniettate e non le chiude.
- Installa i handler per SIGTERM/SIGINT e coordina lo shutdown via stop_event.
- Assembla le dipendenze e invoca `worker.run()` con timeout di sicurezza.
"""
import asyncio
import logging
import os
import signal
import sys

import redis.asyncio as redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from core.rate_limiter import build_resilient_sliding_window_manager
from exchanges.bitget.bitget_rest import BitgetRestClient, _ENDPOINT_BUCKETS
from exchanges.bitget.bitget_ws import BitgetWsClient
from exchanges.bitget.ingestion import BitgetIngestionWorker

logger = logging.getLogger("main")

# Timeout di shutdown: deve essere < stop_grace_period di Docker (35s)
SHUTDOWN_TIMEOUT_SEC = 30.0


# ---------------------------------------------------------------------------
# Configurazione (temporanea da env; in A9 va in core/config.py con pydantic)
# ---------------------------------------------------------------------------

def _env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    else:
        return value.lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        logger.warning("Env %s non parsabile come float, uso default %s", name, default)
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        logger.warning("Env %s non parsabile come int, uso default %s", name, default)
        return default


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
    worker, stop_event: asyncio.Event, timeout: float,) -> int:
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
            "Shutdown timeout (%.0fs) scaduto: forzo cancellazione", timeout,
        )
        # run_task è già cancellato da wait_for; aspetta la propagazione
        try:
            await run_task
        except asyncio.CancelledError:
            pass
        return 1


# ---------------------------------------------------------------------------
# Bootstrap
# ---------------------------------------------------------------------------

async def main(*,
               stop_event: asyncio.Event | None = None,
               install_signal_handlers: bool = True) -> int:
    """Esegue il worker. Ritorna un exit code: 0 pulito, 1 errore fatale."""
    logging.basicConfig(
        level=os.getenv("PIPSTER_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    # --- Configurazione da env ---
    symbol = os.environ.get("SYMBOL", "BTCUSDT")
    timeframe = os.environ.get("TIMEFRAME", "1m")
    inst_type = os.environ.get("INST_TYPE", "SPOT")
    demo = _env_bool("BITGET_DEMO", False)
    warmup_candles = _env_int("WARMUP_CANDLES", 1000)
    queue_maxsize= _env_int("QUEUE_MAXSIZE", 2000)
    put_timeout=_env_float("PUT_TIMEOUT", 30.0)

    expected_workers_raw = os.environ.get("RATE_LIMIT_EXPECTED_WORKERS")
    if not expected_workers_raw:
        logger.error(
            "RATE_LIMIT_EXPECTED_WORKERS non impostata. "
            "Vedi docs/guides/deployment.md (ADR-0004)."
        )
        return 1
    expected_workers = int(expected_workers_raw)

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
        host=os.getenv("REDIS_HOST", "localhost"),
        port=_env_int("REDIS_PORT", 6379),
        db=_env_int("REDIS_DB", 0),
        decode_responses=True,
        socket_timeout=_env_float("REDIS_SOCKET_TIMEOUT", 10.0),
        socket_connect_timeout=_env_float("REDIS_SOCKET_CONNECT_TIMEOUT", 10.0),
        retry=Retry(NoBackoff(), 0)
    )

    rate_limiter = build_resilient_sliding_window_manager(
        redis_client,
        exchange="bitget",
        buckets=_build_bitget_buckets(),
        expected_workers=expected_workers,
        safety_factor=_env_float("RATE_LIMIT_FALLBACK_SAFETY_FACTOR", 0.8),
        cooldown_sec=_env_float("RATE_LIMIT_FALLBACK_COOLDOWN_SEC", 5.0),
    )

    rest_client = BitgetRestClient(
        api_key=os.getenv("BITGET_API_KEY", ""),
        secret_key=os.getenv("BITGET_API_SECRET", ""),
        passphrase=os.getenv("BITGET_PASSPHRASE", ""),
        demo=demo,
        rate_limiter=rate_limiter,
    )

    async def _before_send(payload: dict) -> dict:
        """Hook WS: consuma un token dal bucket globale prima di ogni send (ADR-0006 §7)."""
        await rate_limiter.acquire("public_ip")
        return payload

    ws_client = BitgetWsClient(
        private=False,
        demo=demo,
        before_send=_before_send,
    )

    worker = BitgetIngestionWorker(
        symbol=symbol,
        timeframe=timeframe,
        inst_type=inst_type,
        redis_client=redis_client,
        rest_client=rest_client,
        ws_client=ws_client,
        stop_event=stop_event,
        warmup_candles=warmup_candles,
        queue_maxsize=queue_maxsize,
        put_timeout=put_timeout
    )

    logger.info(
        "Avvio ingestion: %s %s %s (demo=%s, workers=%d)",
        symbol, timeframe, inst_type, demo, expected_workers,
    )

    # --- Esecuzione con shutdown coordinato ---
    exit_code = 0
    try:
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
    sys.exit(asyncio.run(main()))