# tests/unit/core/test_base_ingestion.py
"""Test unitari del BaseIngestionWorker (A4.1 + ADR-0012).

Solo logica pura: Redis mockato, nessun I/O. I test con Redis reale
sono in tests/integration/core/test_baseingestion_engine.py.
"""
import asyncio
import logging
import unittest
from unittest.mock import AsyncMock, MagicMock

import redis.asyncio as redis
import redis.asyncio as redis
from redis.exceptions import (
    ConnectionError as RedisConnectionError, ResponseError)

from core.base_ingestion import BaseIngestionWorker
from core.models import Candle
from core.exceptions import FatalWorkerError, RedisUnavailableError

logger = logging.getLogger(__name__)


class DummyWorker(BaseIngestionWorker):
    def __init__(self, redis_client):
        super().__init__(
            symbol="TESTBTC", timeframe="1m", market_type="spot",
            redis_client=redis_client,
        )

    async def sync_time(self) -> None: pass
    async def fetch_historic_klines(self, since_timestamp=None, limit=200): return []
    async def listen_websocket_stream(self) -> None: pass
    async def _run_ws_listener(self) -> None: pass
    async def _process_message(self, msg: str) -> None: pass


def _candle(ts: int = 1690000000000) -> Candle:
    return Candle(
        timestamp=ts, open=1, high=2, low=1, close=2,
        volume_base=1, volume_quote=1, is_closed=True,
    )


class TestRedisFailureThreshold(unittest.IsolatedAsyncioTestCase):
    """Failure threshold Redis (ADR-0012): dopo N errori consecutivi → RuntimeError."""

    async def test_consecutive_errors_raise_runtime_error(self) -> None:
        mock_redis = AsyncMock()
        mock_redis.xadd = AsyncMock(
            side_effect=RedisConnectionError("simulated")
        )
        worker = DummyWorker(redis_client=mock_redis)
        worker._redis_max_failures = 3

        # 1° errore: ConnectionError propagata, contatore = 1
        with self.assertRaises(RedisConnectionError):
            await worker.push_to_redis(_candle())
        self.assertEqual(worker._redis_consecutive_failures, 1)

        # 2° errore: contatore = 2
        with self.assertRaises(RedisConnectionError):
            await worker.push_to_redis(_candle())
        self.assertEqual(worker._redis_consecutive_failures, 2)

        # 3° errore: contatore = 3, soglia raggiunta → RuntimeError
        with self.assertRaises(RedisUnavailableError) as ctx:
            await worker.push_to_redis(_candle())
        self.assertIn("Redis inutilizzabile", str(ctx.exception))

    async def test_success_resets_counter(self) -> None:
        """Un successo azzera il contatore."""
        mock_redis = AsyncMock()
        mock_redis.xadd = AsyncMock(return_value="1690000000000-0")
        worker = DummyWorker(redis_client=mock_redis)
        worker._redis_consecutive_failures = 2   # simula errori precedenti

        await worker.push_to_redis(_candle())
        self.assertEqual(worker._redis_consecutive_failures, 0)

    async def test_duplicate_response_error_does_not_increment(self) -> None:
        """ResponseError con 'ID specified' non incrementa il contatore."""
        mock_redis = AsyncMock()
        mock_redis.xadd = AsyncMock(
            side_effect=ResponseError(
                "ID specified in XADD is equal or smaller"
            )
        )
        worker = DummyWorker(redis_client=mock_redis)
        result = await worker.push_to_redis(_candle())
        self.assertEqual(result, 0)  # duplicato scartato
        self.assertEqual(worker._redis_consecutive_failures, 0)

    async def test_fatal_error_propagates_through_run(self):
        """RedisUnavailableError da push_to_redis fa crashare run()."""
        mock_redis = AsyncMock()
        mock_redis.xrevrange = AsyncMock(return_value=[])   # nessuno storico
        mock_redis.xadd = AsyncMock(side_effect=RedisConnectionError("down"))
        worker = DummyWorker(redis_client=mock_redis)
        worker._redis_max_failures = 1   # soglia bassa

        # fetch_historic_klines ritorna 1 candela, il push fallisce → fatale
        async def one_candle(since_timestamp=None, limit=200):
            return [_candle()]

        worker.fetch_historic_klines = one_candle

        with self.assertRaises(RedisUnavailableError):
            await worker.run()

class TestOrchestrateLive(unittest.IsolatedAsyncioTestCase):
    """Test dell'orchestrazione live nel BaseIngestionWorker (ADR-0013)."""

    async def test_stop_event_cancels_pending_tasks(self) -> None:
        """stop_event settato → ws_task e consumer cancellati, _stop_ws_listener chiamato."""
        mock_redis = AsyncMock()
        worker = DummyWorker(redis_client=mock_redis)

        stop_listener_called = {"value": False}
        ws_started = {"value": False}

        async def fake_ws_listener():
            ws_started["value"] = True
            await worker._stop_event.wait()

        async def fake_stop_listener():
            stop_listener_called["value"] = True

        worker._run_ws_listener = fake_ws_listener  # type: ignore[assignment]
        worker._stop_ws_listener = fake_stop_listener  # type: ignore[assignment]

        async def trigger_stop():
            await asyncio.sleep(0.05)
            worker._stop_event.set()

        asyncio.create_task(trigger_stop())
        await asyncio.wait_for(worker._orchestrate_live(), timeout=2.0)

        self.assertTrue(ws_started["value"])
        self.assertTrue(stop_listener_called["value"])

    async def test_consumer_fatal_error_propagates(self) -> None:
        """_process_message solleva FatalWorkerError → _orchestrate_live propaga."""
        from core.exceptions import RedisUnavailableError

        mock_redis = AsyncMock()
        worker = DummyWorker(redis_client=mock_redis)

        async def fake_ws_listener():
            await worker._stop_event.wait()

        async def fatal_process(raw: str):
            raise RedisUnavailableError("boom")

        worker._run_ws_listener = fake_ws_listener  # type: ignore[assignment]
        worker._process_message = fatal_process  # type: ignore[assignment]

        # Metti un messaggio in coda per attivare il consumer
        await worker._on_ws_message("test")

        with self.assertRaises(RedisUnavailableError):
            await asyncio.wait_for(worker._orchestrate_live(), timeout=2.0)

    async def test_extra_task_fatal_error_propagates(self) -> None:
        """Un extra task che solleva FatalWorkerError → _orchestrate_live propaga."""
        from core.exceptions import RedisUnavailableError

        mock_redis = AsyncMock()
        worker = DummyWorker(redis_client=mock_redis)

        async def fake_ws_listener():
            await worker._stop_event.wait()

        async def failing_extra():
            await asyncio.sleep(0.02)
            raise RedisUnavailableError("extra boom")

        worker._run_ws_listener = fake_ws_listener  # type: ignore[assignment]
        worker._extra_background_tasks = lambda: [  # type: ignore[assignment]
            asyncio.create_task(failing_extra())
        ]

        with self.assertRaises(RedisUnavailableError):
            await asyncio.wait_for(worker._orchestrate_live(), timeout=2.0)

    async def test_on_ws_message_raises_on_full_queue(self) -> None:
        """_on_ws_message con coda piena e nessun consumer → BackpressureTimeout."""
        from core.exceptions import BackpressureTimeout
        from core.queue import BoundedMessageQueue

        mock_redis = AsyncMock()
        worker = DummyWorker(redis_client=mock_redis)
        worker._msg_queue = BoundedMessageQueue[str](
            maxsize=1, put_timeout=0.02, name="test",
        )
        await worker._msg_queue.put("filler")

        with self.assertRaises(BackpressureTimeout):
            await worker._on_ws_message("overflow")

class _FakeQueue:
    """Fake BoundedMessageQueue per test deterministici di is_healthy.

    Espone solo qsize() e maxsize (property), come BoundedMessageQueue.
    Evita le sottigliezze di MagicMock (`.qsize()` vs `.qsize`).
    """

    def __init__(self, size: int, max_size: int) -> None:
        self._size = size
        self._max_size = max_size

    @property
    def qsize(self) -> int:
        return self._size

    @property
    def maxsize(self) -> int:
        return self._max_size


class TestIsHealthy(unittest.TestCase):
    """Test di BaseIngestionWorker.is_healthy() (A8).

    Check agnostico basato sulla coda bounded: healthy < 90%, degraded >= 90%.
    """

    def _make_worker(self, qsize: int, maxsize: int) -> DummyWorker:
        """Worker con coda fake per controllare qsize/maxsize in modo deterministico."""
        worker = DummyWorker(redis_client=AsyncMock())
        worker._msg_queue = _FakeQueue(qsize, maxsize)  # type: ignore[assignment]
        return worker

    def test_healthy_queue_empty(self) -> None:
        worker = self._make_worker(qsize=0, maxsize=2000)
        status = worker.is_healthy()
        self.assertEqual(status.state, "healthy")
        self.assertEqual(status.details["queue_size"], 0)
        self.assertEqual(status.details["queue_maxsize"], 2000)
        self.assertEqual(status.details["queue_ratio"], 0.0)

    def test_healthy_queue_below_90_percent(self) -> None:
        worker = self._make_worker(qsize=1700, maxsize=2000)  # 85%
        self.assertEqual(worker.is_healthy().state, "healthy")

    def test_degraded_queue_at_90_percent(self) -> None:
        worker = self._make_worker(qsize=1800, maxsize=2000)  # 90.0% exact
        self.assertEqual(worker.is_healthy().state, "degraded")

    def test_degraded_queue_above_90_percent(self) -> None:
        worker = self._make_worker(qsize=1900, maxsize=2000)  # 95%
        self.assertEqual(worker.is_healthy().state, "degraded")

    def test_healthy_boundary_89_percent(self) -> None:
        worker = self._make_worker(qsize=1780, maxsize=2000)  # 89%
        self.assertEqual(worker.is_healthy().state, "healthy")

    def test_base_health_details_empty(self) -> None:
        """_health_details in base ritorna dict vuoto (default)."""
        worker = DummyWorker(redis_client=AsyncMock())
        self.assertEqual(worker._health_details(), {})

    def test_health_details_merged_into_payload(self) -> None:
        """_health_details della sottoclasse è mergiato in details di is_healthy."""
        worker = self._make_worker(qsize=0, maxsize=2000)
        worker._health_details = lambda: {"custom": "value"}  # type: ignore[assignment]
        status = worker.is_healthy()
        self.assertEqual(status.details["custom"], "value")
        self.assertEqual(status.details["queue_size"], 0)

    def test_maxsize_zero_does_not_divide_by_zero(self) -> None:
        """Edge case: maxsize=0 → ratio=0, healthy (no ZeroDivisionError)."""
        worker = self._make_worker(qsize=0, maxsize=0)
        status = worker.is_healthy()
        self.assertEqual(status.state, "healthy")
        self.assertEqual(status.details["queue_ratio"], 0.0)

if __name__ == "__main__":
    from core.logging_setup import configure as _configure
    _configure(level="INFO")
    unittest.main()