# tests/unit/exchanges/bitget/test_main.py
"""Test del bootstrap main.py (ADR-0010, A9).

Coprono: costruzione bucket, orchestrazione main() con mock delle risorse
di rete, injection di Settings, flag configure_logging, smoke test signal.

I signal handler reali non sono testati qui (richiedono `os.kill`, impattano
il processo): il path `install_signal_handlers=True` è verificato come smoke
test (add_signal_handler chiamato 2 volte su loop mockato); la propagazione
dei segnali è in A5.

Nota: la stampa su stderr del ValidationError nel blocco __main__ non è
testata qui (il blocco gira solo con `python -m exchanges.bitget.main`).
Il contratto "main() propaga ValidationError" è coperto.
"""
import asyncio
import logging
import os
import unittest
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

from pydantic import ValidationError

from core.config import (
    BitgetSettings,
    CoreSettings,
    QueueSettings,
    RateLimitSettings,
    RedisSettings,
    Settings,
    Timeframe,
    InstType,
    load_settings as real_load_settings,
)

import exchanges.bitget.main as main_module

MAIN_MODULE = "exchanges.bitget.main"

logger = logging.getLogger(__name__)


# =============================================================================
# Helper
# =============================================================================

def _make_settings(
    *,
    symbol: str = "BTCUSDT",
    timeframe: Timeframe = "1m",
    inst_type: InstType = "SPOT",
    expected_workers: int = 1,
    demo: bool = False,
    queue_maxsize: int = 2000,
    put_timeout: float = 30.0,
    health_port : int = 1,
) -> Settings:
    """Costruisce uno Settings valido per i test (tutti i campi required)."""
    return Settings(
        core=CoreSettings(
            symbol=symbol,
            timeframe=timeframe,
            inst_type=inst_type,
            health_port=health_port,
        ),
        redis=RedisSettings(),
        bitget=BitgetSettings(demo=demo),
        rate_limit=RateLimitSettings(expected_workers=expected_workers),
        queue=QueueSettings(queue_maxsize=queue_maxsize, put_timeout=put_timeout),
    )


def _make_mocks() -> tuple[AsyncMock, AsyncMock, AsyncMock, AsyncMock]:
    """Mock per Redis, REST, WS, worker."""
    mock_redis = AsyncMock()
    mock_redis.aclose = AsyncMock()

    mock_rest = AsyncMock()
    mock_rest.close = AsyncMock()

    mock_ws = AsyncMock()
    mock_ws.stop = AsyncMock()

    mock_worker = AsyncMock()
    mock_worker.run = AsyncMock(return_value=None)

    return mock_redis, mock_rest, mock_ws, mock_worker


def _patch_network(mock_redis, mock_rest, mock_ws, mock_worker) -> ExitStack:
    """Patcha le risorse di rete (Redis, rate limiter, REST, WS, worker).

    Ritorna l'ExitStack: usarlo come `with _patch_network(...): ...`
    """
    stack = ExitStack()
    stack.enter_context(
        patch(f"{MAIN_MODULE}.redis.Redis", return_value=mock_redis)
    )
    stack.enter_context(
        patch(
            f"{MAIN_MODULE}.build_resilient_sliding_window_manager",
            return_value=MagicMock(),
        )
    )
    stack.enter_context(
        patch(f"{MAIN_MODULE}.BitgetRestClient", return_value=mock_rest)
    )
    stack.enter_context(
        patch(f"{MAIN_MODULE}.BitgetWsClient", return_value=mock_ws)
    )
    stack.enter_context(
        patch(f"{MAIN_MODULE}.BitgetIngestionWorker", return_value=mock_worker)
    )
    return stack


# =============================================================================
# Funzioni pure: costruzione bucket
# =============================================================================

class TestBuildBitgetBuckets(unittest.TestCase):

    def test_global_bucket_present(self) -> None:
        buckets = main_module._build_bitget_buckets()
        self.assertIn("public_ip", buckets)
        self.assertEqual(buckets["public_ip"], (6000, 60_000))

    def test_endpoint_buckets_present(self) -> None:
        buckets = main_module._build_bitget_buckets()
        from exchanges.bitget.bitget_rest import _ENDPOINT_BUCKETS
        for name, limit in _ENDPOINT_BUCKETS.values():
            self.assertIn(name, buckets)
            self.assertEqual(buckets[name], (limit, 1_000))


# =============================================================================
# _run_until_stopped: unit test diretto
# =============================================================================

class TestRunUntilStopped(unittest.IsolatedAsyncioTestCase):

    async def test_worker_returns_cleanly_returns_0(self) -> None:
        mock_worker = AsyncMock()
        mock_worker.run = AsyncMock(return_value=None)
        stop_event = asyncio.Event()

        exit_code = await main_module._run_until_stopped(
            mock_worker, stop_event, timeout=1.0,
        )
        self.assertEqual(exit_code, 0)

    async def test_worker_exception_returns_1(self) -> None:
        mock_worker = AsyncMock()
        mock_worker.run = AsyncMock(side_effect=RuntimeError("boom"))
        stop_event = asyncio.Event()

        exit_code = await main_module._run_until_stopped(
            mock_worker, stop_event, timeout=1.0,
        )
        self.assertEqual(exit_code, 1)

    async def test_stop_event_set_shutdown_clean(self) -> None:
        mock_worker = AsyncMock()

        async def quick_run():
            await asyncio.sleep(0.01)

        mock_worker.run = quick_run
        stop_event = asyncio.Event()

        async def trigger_stop() -> None:
            await asyncio.sleep(0.02)
            stop_event.set()

        asyncio.create_task(trigger_stop())
        exit_code = await main_module._run_until_stopped(
            mock_worker, stop_event, timeout=1.0,
        )
        self.assertEqual(exit_code, 0)

    async def test_shutdown_timeout_returns_1(self) -> None:
        mock_worker = AsyncMock()

        async def hanging() -> None:
            await asyncio.sleep(60)

        mock_worker.run = hanging
        stop_event = asyncio.Event()

        async def trigger_stop() -> None:
            await asyncio.sleep(0.02)
            stop_event.set()

        asyncio.create_task(trigger_stop())
        exit_code = await main_module._run_until_stopped(
            mock_worker, stop_event, timeout=0.1,
        )
        self.assertEqual(exit_code, 1)


# =============================================================================
# main(): orchestrazione, injection, cleanup
# =============================================================================

class TestMainOrchestration(unittest.IsolatedAsyncioTestCase):

    async def test_happy_path_with_settings_injected_returns_0(self) -> None:
        """settings iniettato → worker eseguito, cleanup in ordine, exit 0."""
        settings = _make_settings()
        mock_redis, mock_rest, mock_ws, mock_worker = _make_mocks()

        with _patch_network(mock_redis, mock_rest, mock_ws, mock_worker):
            exit_code = await main_module.main(
                settings=settings,
                install_signal_handlers=False,
                configure_logging=False,
            )

        self.assertEqual(exit_code, 0)
        mock_worker.run.assert_awaited_once()
        mock_ws.stop.assert_awaited_once()
        mock_rest.close.assert_awaited_once()
        mock_redis.aclose.assert_awaited_once()

    async def test_settings_none_calls_load_settings(self) -> None:
        """settings=None → load_settings() chiamato, worker eseguito."""
        settings = _make_settings()
        mock_redis, mock_rest, mock_ws, mock_worker = _make_mocks()

        with patch(
            f"{MAIN_MODULE}.load_settings", return_value=settings
        ) as mock_load, _patch_network(mock_redis, mock_rest, mock_ws, mock_worker):
            exit_code = await main_module.main(
                install_signal_handlers=False,
                configure_logging=False,
            )

        mock_load.assert_called_once()
        self.assertEqual(exit_code, 0)

    async def test_settings_injected_does_not_call_load_settings(self) -> None:
        """settings iniettato → load_settings() NON chiamato."""
        settings = _make_settings()
        mock_redis, mock_rest, mock_ws, mock_worker = _make_mocks()

        with patch(f"{MAIN_MODULE}.load_settings") as mock_load, \
             _patch_network(mock_redis, mock_rest, mock_ws, mock_worker):
            await main_module.main(
                settings=settings,
                install_signal_handlers=False,
                configure_logging=False,
            )

        mock_load.assert_not_called()

    async def test_invalid_config_raises_validation_error(self) -> None:
        """load_settings() solleva ValidationError → propaga, nessuna risorsa creata.

        Il messaggio utente è gestito nel blocco __main__ del modulo.
        """
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValidationError) as ctx:
                real_load_settings(_env_file=None)
            real_error = ctx.exception

        with patch(f"{MAIN_MODULE}.load_settings", side_effect=real_error), \
             patch(f"{MAIN_MODULE}.redis.Redis") as mock_redis_cls:
            with self.assertRaises(ValidationError):
                await main_module.main(
                    install_signal_handlers=False,
                    configure_logging=False,
                )

        mock_redis_cls.assert_not_called()

    async def test_worker_exception_returns_1_and_cleans_up(self) -> None:
        """worker.run() solleva → exit 1, cleanup eseguito."""
        settings = _make_settings()
        mock_redis, mock_rest, mock_ws, mock_worker = _make_mocks()
        mock_worker.run = AsyncMock(side_effect=RuntimeError("boom"))

        with _patch_network(mock_redis, mock_rest, mock_ws, mock_worker):
            exit_code = await main_module.main(
                settings=settings,
                install_signal_handlers=False,
                configure_logging=False,
            )

        self.assertEqual(exit_code, 1)
        mock_ws.stop.assert_awaited_once()
        mock_rest.close.assert_awaited_once()
        mock_redis.aclose.assert_awaited_once()

    async def test_worker_shutdown_timeout_returns_1(self) -> None:
        """worker.run() ignora stop_event → shutdown timeout → exit 1."""
        settings = _make_settings()
        mock_redis, mock_rest, mock_ws, mock_worker = _make_mocks()

        async def hanging_run() -> None:
            await asyncio.sleep(60)

        mock_worker.run = hanging_run
        stop = asyncio.Event()

        async def trigger_stop() -> None:
            await asyncio.sleep(0.02)
            stop.set()

        asyncio.create_task(trigger_stop())

        with _patch_network(mock_redis, mock_rest, mock_ws, mock_worker), \
             patch(f"{MAIN_MODULE}.SHUTDOWN_TIMEOUT_SEC", 0.1):
            exit_code = await main_module.main(
                settings=settings,
                stop_event=stop,
                install_signal_handlers=False,
                configure_logging=False,
            )

        self.assertEqual(exit_code, 1)
        mock_redis.aclose.assert_awaited_once()

    async def test_cleanup_continues_on_ws_stop_failure(self) -> None:
        """Se ws.stop() fallisce, REST e Redis vengono comunque chiusi."""
        settings = _make_settings()
        mock_redis, mock_rest, mock_ws, mock_worker = _make_mocks()
        mock_ws.stop = AsyncMock(side_effect=RuntimeError("ws close boom"))

        with _patch_network(mock_redis, mock_rest, mock_ws, mock_worker):
            exit_code = await main_module.main(
                settings=settings,
                install_signal_handlers=False,
                configure_logging=False,
            )

        self.assertEqual(exit_code, 0)
        mock_rest.close.assert_awaited_once()
        mock_redis.aclose.assert_awaited_once()

    async def test_stop_event_none_creates_event(self) -> None:
        """stop_event=None → main crea il proprio Event (smoke)."""
        settings = _make_settings()
        mock_redis, mock_rest, mock_ws, mock_worker = _make_mocks()

        with _patch_network(mock_redis, mock_rest, mock_ws, mock_worker):
            exit_code = await main_module.main(
                settings=settings,
                install_signal_handlers=False,
                configure_logging=False,
            )

        self.assertEqual(exit_code, 0)


# =============================================================================
# configure_logging flag
# =============================================================================

class TestConfigureLoggingFlag(unittest.IsolatedAsyncioTestCase):

    async def test_configure_logging_true_calls_configure(self) -> None:
        """configure_logging=True → configure() con log_level e log_json."""
        settings = _make_settings()
        mock_redis, mock_rest, mock_ws, mock_worker = _make_mocks()

        with patch(f"{MAIN_MODULE}.configure") as mock_configure, \
             _patch_network(mock_redis, mock_rest, mock_ws, mock_worker):
            await main_module.main(
                settings=settings,
                install_signal_handlers=False,
                configure_logging=True,
            )

        mock_configure.assert_called_once_with(
            level=settings.core.log_level,
            json_format=settings.core.log_json,
        )

    def test_health_port_range(self) -> None:
        """0 è valido (porta effimera), -1 e 65536 no."""
        # 0 valido
        with patch.dict(os.environ, {
            "RATE_LIMIT_EXPECTED_WORKERS": "1",
            "HEALTH_PORT": "1",
        }, clear=True):
            s = real_load_settings(_env_file=None)
        self.assertEqual(s.core.health_port, 1)

        # -1 e 65536 invalidi
        for bad in ("-1", "65536"):
            with patch.dict(os.environ, {
                "RATE_LIMIT_EXPECTED_WORKERS": "1",
                "HEALTH_PORT": bad,
            }, clear=True):
                with self.assertRaises(ValidationError, msg=f"health_port={bad}"):
                    real_load_settings(_env_file=None)

    async def test_configure_logging_false_skips_configure(self) -> None:
        """configure_logging=False → configure() NON chiamato."""
        settings = _make_settings()
        mock_redis, mock_rest, mock_ws, mock_worker = _make_mocks()

        with patch(f"{MAIN_MODULE}.configure") as mock_configure, \
             _patch_network(mock_redis, mock_rest, mock_ws, mock_worker):
            await main_module.main(
                settings=settings,
                install_signal_handlers=False,
                configure_logging=False,
            )

        mock_configure.assert_not_called()


# =============================================================================
# install_signal_handlers flag (smoke test)
# =============================================================================

class TestSignalHandlersFlag(unittest.IsolatedAsyncioTestCase):

    async def test_install_signal_handlers_true_installs_two(self) -> None:
        """install_signal_handlers=True → add_signal_handler 2 volte (SIGTERM, SIGINT)."""
        settings = _make_settings()
        mock_redis, mock_rest, mock_ws, mock_worker = _make_mocks()

        loop = asyncio.get_running_loop()
        mock_add = MagicMock()

        with patch.object(loop, "add_signal_handler", mock_add), \
             _patch_network(mock_redis, mock_rest, mock_ws, mock_worker):
            exit_code = await main_module.main(
                settings=settings,
                install_signal_handlers=True,
                configure_logging=False,
            )

        self.assertEqual(exit_code, 0)
        self.assertEqual(mock_add.call_count, 2)


class TestHealthServerWiring(unittest.IsolatedAsyncioTestCase):
    """Test che HealthServer sia creato con check_fn=worker.is_healthy e usato come CM."""

    async def test_health_server_created_with_worker_check_fn(self) -> None:
        settings = _make_settings()
        mock_redis, mock_rest, mock_ws, mock_worker = _make_mocks()
        mock_worker.is_healthy = MagicMock()

        # Mock HealthServer come context manager
        mock_hs = AsyncMock()
        mock_hs.__aenter__ = AsyncMock(return_value=mock_hs)
        mock_hs.__aexit__ = AsyncMock(return_value=None)

        with patch(f"{MAIN_MODULE}.HealthServer", return_value=mock_hs) as mock_hs_cls, \
             _patch_network(mock_redis, mock_rest, mock_ws, mock_worker):
            exit_code = await main_module.main(
                settings=settings,
                install_signal_handlers=False,
                configure_logging=False,
            )

        self.assertEqual(exit_code, 0)
        mock_hs_cls.assert_called_once_with(
            port=settings.core.health_port,
            check_fn=mock_worker.is_healthy,
        )
        mock_hs.__aenter__.assert_awaited_once()
        mock_hs.__aexit__.assert_awaited_once()

    async def test_health_server_stopped_on_worker_exception(self) -> None:
        """Anche se worker.run() solleva, HealthServer viene fermato (__aexit__)."""
        settings = _make_settings()
        mock_redis, mock_rest, mock_ws, mock_worker = _make_mocks()
        mock_worker.run = AsyncMock(side_effect=RuntimeError("boom"))
        mock_worker.is_healthy = MagicMock()

        mock_hs = AsyncMock()
        mock_hs.__aenter__ = AsyncMock(return_value=mock_hs)
        mock_hs.__aexit__ = AsyncMock(return_value=None)

        with patch(f"{MAIN_MODULE}.HealthServer", return_value=mock_hs), \
             _patch_network(mock_redis, mock_rest, mock_ws, mock_worker):
            exit_code = await main_module.main(
                settings=settings,
                install_signal_handlers=False,
                configure_logging=False,
            )

        self.assertEqual(exit_code, 1)
        # __aexit__ chiamato anche sul path di errore
        mock_hs.__aexit__.assert_awaited_once()


if __name__ == "__main__":
    from core.logging_setup import configure as _configure
    _configure(level="INFO")
    unittest.main()