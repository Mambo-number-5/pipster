# tests/unit/test_main.py
"""Test del bootstrap main.py (ADR-0010).

Coprono: parsing env, costruzione bucket, orchestrazione main() con mock
delle risorse di rete. I signal handler reali non sono testati qui
(richiedono `os.kill`, impattano il processo): sono coperti in A5.
"""
import asyncio
import logging
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import exchanges.bitget.main as main_module
MAIN_MODULE = "exchanges.bitget.main"

logger = logging.getLogger(__name__)


# =============================================================================
# Funzioni pure: parsing env
# =============================================================================

class TestEnvParsers(unittest.TestCase):

    def test_env_bool_true(self) -> None:
        for v in ("1", "true", "TRUE", "yes", "on", "True"):
            with patch.dict(os.environ, {"X": v}):
                self.assertTrue(main_module._env_bool("X"), f"valore: {v!r}")

    def test_env_bool_false(self) -> None:
        for v in ("0", "false", "no", "off", "", "anything"):
            with patch.dict(os.environ, {"X": v}):
                self.assertFalse(main_module._env_bool("X"), f"valore: {v!r}")

    def test_env_bool_missing_uses_default(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(main_module._env_bool("MISSING"))
            self.assertTrue(main_module._env_bool("MISSING", default=True))

    def test_env_int_valid(self) -> None:
        with patch.dict(os.environ, {"X": "42"}):
            self.assertEqual(main_module._env_int("X", 0), 42)

    def test_env_int_invalid_falls_back(self) -> None:
        with patch.dict(os.environ, {"X": "not-a-number"}):
            self.assertEqual(main_module._env_int("X", 7), 7)

    def test_env_float_valid(self) -> None:
        with patch.dict(os.environ, {"X": "0.85"}):
            self.assertAlmostEqual(main_module._env_float("X", 1.0), 0.85, places=3)

    def test_env_float_invalid_falls_back(self) -> None:
        with patch.dict(os.environ, {"X": "nan-ish"}):
            self.assertEqual(main_module._env_float("X", 0.8), 0.8)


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
        # Match con _ENDPOINT_BUCKETS di bitget_rest
        from exchanges.bitget.bitget_rest import _ENDPOINT_BUCKETS
        for name, limit in _ENDPOINT_BUCKETS.values():
            self.assertIn(name, buckets)
            self.assertEqual(buckets[name], (limit, 1_000))


# =============================================================================
# main() con mock: orchestrazione e cleanup
# =============================================================================

def _make_mocks():
    """Prepara i mock per main(): Redis, rate limiter, REST, WS, worker."""
    mock_redis = AsyncMock()
    mock_redis.aclose = AsyncMock()

    mock_rest = AsyncMock()
    mock_rest.close = AsyncMock()

    mock_ws = AsyncMock()
    mock_ws.stop = AsyncMock()

    mock_worker = AsyncMock()
    mock_worker.run = AsyncMock(return_value=None)

    return mock_redis, mock_rest, mock_ws, mock_worker


class TestMainOrchestration(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self) -> None:
        # Silenzia logging.basicConfig per non inquinare l'output del test
        self._log_patcher = patch(f"{MAIN_MODULE}.logging.basicConfig")
        self._log_patcher.start()

    async def asyncTearDown(self) -> None:
        self._log_patcher.stop()

    async def test_happy_path_returns_0_and_cleans_up(self) -> None:
        """Worker.run() ritorna → exit 0, cleanup chiamato nell'ordine corretto."""
        mock_redis, mock_rest, mock_ws, mock_worker = _make_mocks()

        with patch.dict(os.environ, {"RATE_LIMIT_EXPECTED_WORKERS": "1"}), \
             patch(f"{MAIN_MODULE}.redis.Redis", return_value=mock_redis), \
             patch(f"{MAIN_MODULE}.build_resilient_manager", return_value=MagicMock()), \
             patch(f"{MAIN_MODULE}.BitgetRestClient", return_value=mock_rest), \
             patch(f"{MAIN_MODULE}.BitgetWsClient", return_value=mock_ws), \
             patch(f"{MAIN_MODULE}.BitgetIngestionWorker", return_value=mock_worker):
            exit_code = await main_module.main(install_signal_handlers=False)

        self.assertEqual(exit_code, 0)
        mock_worker.run.assert_awaited_once()
        mock_ws.stop.assert_awaited_once()
        mock_rest.close.assert_awaited_once()
        mock_redis.aclose.assert_awaited_once()

    async def test_worker_exception_returns_1_and_cleans_up(self) -> None:
        """Worker.run() solleva → exit 1, cleanup comunque eseguito."""
        mock_redis, mock_rest, mock_ws, mock_worker = _make_mocks()
        mock_worker.run = AsyncMock(side_effect=RuntimeError("boom"))

        with patch.dict(os.environ, {"RATE_LIMIT_EXPECTED_WORKERS": "1"}), \
             patch(f"{MAIN_MODULE}.redis.Redis", return_value=mock_redis), \
             patch(f"{MAIN_MODULE}.build_resilient_manager", return_value=MagicMock()), \
             patch(f"{MAIN_MODULE}.BitgetRestClient", return_value=mock_rest), \
             patch(f"{MAIN_MODULE}.BitgetWsClient", return_value=mock_ws), \
             patch(f"{MAIN_MODULE}.BitgetIngestionWorker", return_value=mock_worker):
            exit_code = await main_module.main(install_signal_handlers=False)

        self.assertEqual(exit_code, 1)
        mock_ws.stop.assert_awaited_once()
        mock_rest.close.assert_awaited_once()
        mock_redis.aclose.assert_awaited_once()

    async def test_worker_shutdown_timeout_returns_1(self) -> None:
        """Worker.run() non risponde a stop_event → shutdown timeout → exit 1."""
        mock_redis, mock_rest, mock_ws, mock_worker = _make_mocks()

        async def hanging_run():
            # Ignora stop_event: continua a girare oltre il timeout di shutdown
            await asyncio.sleep(60)

        mock_worker.run = hanging_run
        stop = asyncio.Event()

        async def trigger_stop() -> None:
            await asyncio.sleep(0.02)
            stop.set()
        asyncio.create_task(trigger_stop())

        with patch.dict(os.environ, {"RATE_LIMIT_EXPECTED_WORKERS": "1"}), \
             patch(f"{MAIN_MODULE}.SHUTDOWN_TIMEOUT_SEC", 0.1), \
             patch(f"{MAIN_MODULE}.redis.Redis", return_value=mock_redis), \
             patch(f"{MAIN_MODULE}.build_resilient_manager", return_value=MagicMock()), \
             patch(f"{MAIN_MODULE}.BitgetRestClient", return_value=mock_rest), \
             patch(f"{MAIN_MODULE}.BitgetWsClient", return_value=mock_ws), \
             patch(f"{MAIN_MODULE}.BitgetIngestionWorker", return_value=mock_worker):
            exit_code = await main_module.main(
                stop_event=stop, install_signal_handlers=False,
            )

        self.assertEqual(exit_code, 1)
        mock_redis.aclose.assert_awaited_once()

    async def test_missing_expected_workers_returns_1_no_resources(self) -> None:
        """RATE_LIMIT_EXPECTED_WORKERS assente → exit 1 senza creare risorse."""
        with patch.dict(os.environ, {}, clear=True), \
             patch(f"{MAIN_MODULE}.redis.Redis") as mock_redis_cls:
            exit_code = await main_module.main(install_signal_handlers=False)

        self.assertEqual(exit_code, 1)
        mock_redis_cls.assert_not_called()

    async def test_cleanup_continues_on_ws_stop_failure(self) -> None:
        """Se ws.stop() fallisce, Redis e REST vengono comunque chiusi."""
        mock_redis, mock_rest, mock_ws, mock_worker = _make_mocks()
        mock_ws.stop = AsyncMock(side_effect=RuntimeError("ws close boom"))

        with patch.dict(os.environ, {"RATE_LIMIT_EXPECTED_WORKERS": "1"}), \
             patch(f"{MAIN_MODULE}.redis.Redis", return_value=mock_redis), \
             patch(f"{MAIN_MODULE}.build_resilient_manager", return_value=MagicMock()), \
             patch(f"{MAIN_MODULE}.BitgetRestClient", return_value=mock_rest), \
             patch(f"{MAIN_MODULE}.BitgetWsClient", return_value=mock_ws), \
             patch(f"{MAIN_MODULE}.BitgetIngestionWorker", return_value=mock_worker):
            exit_code = await main_module.main(install_signal_handlers=False)

        # Exit 0: il worker è terminato normalmente, il cleanup ha fallito ma è stato loggato
        self.assertEqual(exit_code, 0)
        mock_rest.close.assert_awaited_once()
        mock_redis.aclose.assert_awaited_once()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    unittest.main()