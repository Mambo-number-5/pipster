# tests/unit/core/test_health_glue.py
"""Glue test: worker.is_healthy() → HealthStatus → HealthServer → HTTP (A8).

Verifica end-to-end su componenti reali (HealthServer, BaseIngestionWorker)
con coda controllata. Non duplica test_health.py (check_fn finto) né
TestIsHealthy (senza HTTP): qui i tre pezzi si parlano davvero.
"""
import json
import unittest
from unittest.mock import AsyncMock

import aiohttp

from core.base_ingestion import BaseIngestionWorker
from core.health import HealthServer


class _FakeQueue:
    """Coda fake: qsize e maxsize come @property (contratto reale)."""

    def __init__(self, size: int, max_size: int) -> None:
        self._size = size
        self._max_size = max_size

    @property
    def qsize(self) -> int:
        return self._size

    @property
    def maxsize(self) -> int:
        return self._max_size


class _DummyWorker(BaseIngestionWorker):
    """Worker minimale per il glue test (eredita is_healthy + _health_details)."""

    def __init__(self) -> None:
        super().__init__(
            symbol="TEST", timeframe="1m", market_type="spot",
            redis_client=AsyncMock(),
        )

    async def sync_time(self) -> None: pass
    async def fetch_historic_klines(self, since_timestamp=None, limit=200): return []
    async def _run_ws_listener(self) -> None: pass
    async def _process_message(self, raw: str) -> None: pass


async def _http_get(port: int, path: str) -> tuple[int, str]:
    url = f"http://127.0.0.1:{port}{path}"
    async with aiohttp.ClientSession() as s:
        async with s.get(url) as r:
            return r.status, await r.text()


class TestHealthGlue(unittest.IsolatedAsyncioTestCase):
    """Glue: worker.is_healthy() → HealthServer → HTTP."""

    async def test_healthy_to_degraded_transition_over_http(self) -> None:
        """Coda vuota → /health 200 "healthy"; coda 90% → 200 "degraded"."""
        worker = _DummyWorker()
        worker._msg_queue = _FakeQueue(0, 2000)  # type: ignore[assignment]

        server = HealthServer(port=0, check_fn=worker.is_healthy)
        await server.start()
        try:
            port = server.bound_port
            assert port is not None

            # Fase 1: coda vuota → healthy
            status, body = await _http_get(port, "/health")
            self.assertEqual(status, 200)
            self.assertEqual(body, "healthy")

            # Fase 2: coda 90% → degraded (stessa istanza server, no restart)
            worker._msg_queue = _FakeQueue(1800, 2000)  # type: ignore[assignment]
            status, body = await _http_get(port, "/health")
            self.assertEqual(status, 200)
            self.assertEqual(body, "degraded")

            # Fase 3: /status riflette lo stato e i details calcolati da is_healthy()
            status, body = await _http_get(port, "/status")
            payload = json.loads(body)
            self.assertEqual(payload["state"], "degraded")
            self.assertEqual(payload["details"]["queue_size"], 1800)
            self.assertEqual(payload["details"]["queue_maxsize"], 2000)
            self.assertAlmostEqual(payload["details"]["queue_ratio"], 0.9, places=2)
        finally:
            await server.stop()

    async def test_health_details_override_flows_into_status(self) -> None:
        """Override _health_details in sottoclasse → appare in /status.details."""
        worker = _DummyWorker()
        worker._msg_queue = _FakeQueue(0, 2000)  # type: ignore[assignment]
        # Simula quello che fa BitgetIngestionWorker (ws_connected)
        worker._health_details = lambda: {"ws_connected": True}  # type: ignore[assignment]

        server = HealthServer(port=0, check_fn=worker.is_healthy)
        await server.start()
        try:
            port = server.bound_port
            assert port is not None
            _, body = await _http_get(port, "/status")
            payload = json.loads(body)
            self.assertTrue(payload["details"]["ws_connected"])
            self.assertEqual(payload["details"]["queue_size"], 0)
        finally:
            await server.stop()


if __name__ == "__main__":
    from core.logging_setup import configure as _configure
    _configure(level="WARNING")
    unittest.main()