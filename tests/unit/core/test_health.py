# tests/unit/core/test_health.py
"""Unit test per core.health (A8).

- TestHealthStatus: dataclass pura (frozen, factory, http_status).
- TestHealthServer: server HTTP reale su porta effimera (port=0),
  richieste reali via aiohttp.ClientSession.

Nessun mock, nessuna infra esterna: solo TCP locale. Self-contained.
"""
import json
import unittest

import aiohttp
import time
import asyncio

from core.health import HealthServer, HealthStatus, LoopLagMonitor


# -----------------------------------------------------------------------------
# Helper: GET HTTP su porta locale
# -----------------------------------------------------------------------------

async def _http_get(port: int, path: str) -> tuple[int, str, str]:
    """Esegue GET su http://127.0.0.1:<port><path>.

    Returns:
        (status, body, content_type)
    """
    url = f"http://127.0.0.1:{port}{path}"
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as resp:
            return resp.status, await resp.text(), resp.content_type


# -----------------------------------------------------------------------------
# TestHealthStatus: dataclass
# -----------------------------------------------------------------------------

class TestHealthStatus(unittest.TestCase):
    """Test della dataclass HealthStatus (frozen, factory, http_status)."""

    def test_healthy_factory(self) -> None:
        s = HealthStatus.healthy()
        self.assertEqual(s.state, "healthy")
        self.assertEqual(s.details, {})

    def test_healthy_factory_with_details(self) -> None:
        s = HealthStatus.healthy(queue_size=0, ws_connected=True)
        self.assertEqual(s.state, "healthy")
        self.assertEqual(s.details, {"queue_size": 0, "ws_connected": True})

    def test_degraded_factory(self) -> None:
        s = HealthStatus.degraded(queue_ratio=0.95)
        self.assertEqual(s.state, "degraded")
        self.assertEqual(s.details["queue_ratio"], 0.95)

    def test_unhealthy_factory(self) -> None:
        s = HealthStatus.unhealthy(error="boom")
        self.assertEqual(s.state, "unhealthy")
        self.assertEqual(s.details["error"], "boom")

    def test_http_status_healthy_is_200(self) -> None:
        self.assertEqual(HealthStatus.healthy().http_status, 200)

    def test_http_status_degraded_is_200(self) -> None:
        self.assertEqual(HealthStatus.degraded().http_status, 200)

    def test_http_status_unhealthy_is_503(self) -> None:
        self.assertEqual(HealthStatus.unhealthy().http_status, 503)

    def test_frozen(self) -> None:
        s = HealthStatus.healthy()
        with self.assertRaises((AttributeError, TypeError)):
            s.state = "unhealthy"  # type: ignore[misc]


# -----------------------------------------------------------------------------
# TestHealthServer: server HTTP reale
# -----------------------------------------------------------------------------

class TestHealthServer(unittest.IsolatedAsyncioTestCase):
    """Test del server HTTP su porta effimera (port=0)."""

    async def _start(self, check_fn) -> tuple[HealthServer, int]:
        """Helper: avvia un HealthServer su porta effimera.

        Il chiamante DEVE fermarlo in finally (o usare `async with`).
        """
        server = HealthServer(port=0, check_fn=check_fn)
        await server.start()
        port = server.bound_port
        assert port is not None, "bound_port non deve essere None dopo start()"
        return server, port

    # -- /health ------------------------------------------------------------

    async def test_health_returns_200_when_healthy(self) -> None:
        server, port = await self._start(lambda: HealthStatus.healthy())
        try:
            status, body, _ = await _http_get(port, "/health")
            self.assertEqual(status, 200)
            self.assertEqual(body, "healthy")
        finally:
            await server.stop()

    async def test_health_returns_200_when_degraded(self) -> None:
        server, port = await self._start(lambda: HealthStatus.degraded())
        try:
            status, body, _ = await _http_get(port, "/health")
            self.assertEqual(status, 200)
            self.assertEqual(body, "degraded")
        finally:
            await server.stop()

    async def test_health_returns_503_when_unhealthy(self) -> None:
        server, port = await self._start(lambda: HealthStatus.unhealthy())
        try:
            status, body, _ = await _http_get(port, "/health")
            self.assertEqual(status, 503)
            self.assertEqual(body, "unhealthy")
        finally:
            await server.stop()

    # -- /status ------------------------------------------------------------

    async def test_status_returns_json_when_healthy(self) -> None:
        server, port = await self._start(
            lambda: HealthStatus.healthy(queue_size=5, queue_maxsize=2000)
        )
        try:
            status, body, content_type = await _http_get(port, "/status")
            self.assertEqual(status, 200)
            self.assertIn("application/json", content_type)
            payload = json.loads(body)
            self.assertEqual(payload["state"], "healthy")
            self.assertEqual(payload["details"]["queue_size"], 5)
            self.assertEqual(payload["details"]["queue_maxsize"], 2000)
        finally:
            await server.stop()

    async def test_status_returns_503_when_unhealthy(self) -> None:
        server, port = await self._start(
            lambda: HealthStatus.unhealthy(error="queue full")
        )
        try:
            status, body, content_type = await _http_get(port, "/status")
            self.assertEqual(status, 503)
            self.assertIn("application/json", content_type)
            payload = json.loads(body)
            self.assertEqual(payload["state"], "unhealthy")
            self.assertEqual(payload["details"]["error"], "queue full")
        finally:
            await server.stop()

    # -- check_fn invocation ---------------------------------------------------

    async def test_check_fn_called_every_request(self) -> None:
        """check_fn non è cachata: una chiamata per ogni richiesta HTTP."""
        calls = {"n": 0}

        def counting_check() -> HealthStatus:
            calls["n"] += 1
            return HealthStatus.healthy()

        server, port = await self._start(counting_check)
        try:
            await _http_get(port, "/health")
            await _http_get(port, "/health")
            await _http_get(port, "/status")
            self.assertEqual(calls["n"], 3)
        finally:
            await server.stop()

    async def test_check_fn_exception_returns_503(self) -> None:
        """Eccezione in check_fn → 503, error in details (no crash)."""
        def failing() -> HealthStatus:
            raise ValueError("boom from check")

        server, port = await self._start(failing)
        try:
            # /health: 503, testo "unhealthy"
            status, body, _ = await _http_get(port, "/health")
            self.assertEqual(status, 503)
            self.assertEqual(body, "unhealthy")

            # /status: 503, JSON con details.error
            status, body, _ = await _http_get(port, "/status")
            self.assertEqual(status, 503)
            payload = json.loads(body)
            self.assertEqual(payload["state"], "unhealthy")
            self.assertIn("boom from check", payload["details"]["error"])
        finally:
            await server.stop()

    # -- routing -----------------------------------------------------------

    async def test_unknown_path_returns_404(self) -> None:
        server, port = await self._start(lambda: HealthStatus.healthy())
        try:
            status, _, _ = await _http_get(port, "/unknown")
            self.assertEqual(status, 404)
        finally:
            await server.stop()

    # -- lifecycle -----------------------------------------------------------

    async def test_bound_port_is_none_before_start(self) -> None:
        server = HealthServer(port=0, check_fn=lambda: HealthStatus.healthy())
        self.assertIsNone(server.bound_port)

    async def test_context_manager_starts_and_stops(self) -> None:
        server = HealthServer(port=0, check_fn=lambda: HealthStatus.healthy())
        async with server:
            port = server.bound_port
            self.assertIsNotNone(port)
            if port is None:
                self.fail("bound_port non può essere None dentro il context manager")
            status, _, _ = await _http_get(port, "/health")
            self.assertEqual(status, 200)
        # Dopo __aexit__: server fermato
        self.assertIsNone(server.bound_port)

    async def test_start_is_idempotent(self) -> None:
        """Doppio start() non solleva né apre due socket."""
        server = HealthServer(port=0, check_fn=lambda: HealthStatus.healthy())
        try:
            await server.start()
            port1 = server.bound_port
            await server.start()  # no-op
            port2 = server.bound_port
            self.assertEqual(port1, port2)
        finally:
            await server.stop()

    async def test_stop_is_idempotent(self) -> None:
        """Doppio stop() non solleva."""
        server = HealthServer(port=0, check_fn=lambda: HealthStatus.healthy())
        await server.start()
        await server.stop()
        await server.stop()  # no-op


class TestLoopLagMonitor(unittest.IsolatedAsyncioTestCase):
    """Test di LoopLagMonitor (A18).

    Copre: validazione interval_sec, lifecycle start/stop, cattura del lag
    su blocco del loop, calcolo metriche (max/mean/stddev via Welford),
    rotazione della finestra (deque maxlen), clamping a MAX_SAMPLES.
    """

    async def test_metrics_empty_before_samples(self) -> None:
        """Prima di qualsiasi campione, metrics_lag_ms è un dict vuoto."""
        lag = LoopLagMonitor(interval_sec=2.5)
        self.assertEqual(lag.metrics_lag_ms, {})

    async def test_invalid_interval_non_positive_raises(self) -> None:
        """interval_sec <= 0 → ValueError."""
        with self.assertRaises(ValueError):
            LoopLagMonitor(interval_sec=0)
        with self.assertRaises(ValueError):
            LoopLagMonitor(interval_sec=-1.0)

    async def test_start_stop_lifecycle(self) -> None:
        """start() crea il task, stop() lo rimuove."""
        lag = LoopLagMonitor(interval_sec=0.05)
        await lag.start()
        self.assertIsNotNone(lag._task)
        await lag.stop()
        self.assertIsNone(lag._task)

    async def test_start_idempotent(self) -> None:
        """start() due volte non crea un secondo task."""
        lag = LoopLagMonitor(interval_sec=0.05)
        await lag.start()
        task1 = lag._task
        await lag.start()
        self.assertIs(lag._task, task1)
        await lag.stop()

    async def test_stop_idempotent(self) -> None:
        """stop() due volte non solleva."""
        lag = LoopLagMonitor(interval_sec=0.05)
        await lag.start()
        await lag.stop()
        await lag.stop()  # no-op

    async def test_blocked_loop_captures_lag(self) -> None:
        """Blocco sync del loop → campione con lag > 100ms."""
        lag = LoopLagMonitor(interval_sec=0.05)
        await lag.start()
        try:
            await asyncio.sleep(0)   # lascia partire il task (`last` iniziale)
            time.sleep(0.3)          # blocca il loop 300ms
            await asyncio.sleep(0.1) # almeno un campione post-blocco
            self.assertTrue(
                any(s > 100.0 for s in lag._samples),
                f"atteso campione > 100ms, campioni: {list(lag._samples)}",
            )
        finally:
            await lag.stop()

    async def test_metrics_60s_after_24_samples(self) -> None:
        """24 campioni identici (soglia 60s a 2.5s) → max=mean=5, stddev=0."""
        lag = LoopLagMonitor(interval_sec=2.5)
        # samples_60 = 24, samples_300 = 120 → deque maxlen = 120
        lag._samples.extend([5.0] * 24)
        metrics = lag.metrics_lag_ms
        self.assertIn("max_lag_60s", metrics)
        self.assertIn("mean_lag_60s", metrics)
        self.assertIn("stddev_lag_60s", metrics)
        self.assertEqual(metrics["max_lag_60s"], 5.0)
        self.assertAlmostEqual(metrics["mean_lag_60s"], 5.0, places=2)
        self.assertAlmostEqual(metrics["stddev_lag_60s"], 0.0, places=2)
        # 300s non presente: servono 120 campioni
        self.assertNotIn("max_lag_300s", metrics)

    async def test_metrics_300s_after_120_samples(self) -> None:
        """120 campioni → anche la finestra 300s è emessa."""
        lag = LoopLagMonitor(interval_sec=2.5)
        lag._samples.extend([5.0] * 120)
        metrics = lag.metrics_lag_ms
        self.assertIn("max_lag_60s", metrics)
        self.assertIn("max_lag_300s", metrics)
        self.assertEqual(metrics["max_lag_60s"], 5.0)
        self.assertEqual(metrics["max_lag_300s"], 5.0)

    async def test_welford_mean_and_stddev(self) -> None:
        """Welford corretto: media e stddev di [10, 20, 30] × 8 = 24 campioni."""
        lag = LoopLagMonitor(interval_sec=2.5)
        lag._samples.extend([10.0, 20.0, 30.0] * 8)
        metrics = lag.metrics_lag_ms
        # media = 20 (8×10 + 8×20 + 8×30 = 480 / 24 = 20)
        self.assertAlmostEqual(metrics["mean_lag_60s"], 20.0, places=2)
        self.assertEqual(metrics["max_lag_60s"], 30.0)
        # stddev campionaria: var = sum((x-20)^2) / 23 = 1600/23 ≈ 69.57
        # stddev ≈ 8.34
        self.assertAlmostEqual(metrics["stddev_lag_60s"], (1600.0 / 23.0) ** 0.5, places=2)

    async def test_window_rotation(self) -> None:
        """Deque maxlen scarta i campioni più vecchi."""
        lag = LoopLagMonitor(interval_sec=2.5)  # maxlen = 120
        # Push 130 campioni: i primi 10 sono scartati dalla deque
        lag._samples.extend([1000.0] * 10 + [1.0] * 120)
        self.assertEqual(len(lag._samples), 120)
        # Il picco (1000.0) è uscito dalla finestra
        self.assertEqual(max(lag._samples), 1.0)

    async def test_interval_too_small_clamps_to_max_samples(self) -> None:
        """interval_sec molto piccolo → clampa MAX_SAMPLES con warning."""
        with self.assertLogs("core.health", level="WARNING") as cm:
            lag = LoopLagMonitor(interval_sec=0.01)
        self.assertTrue(
            any("intervallo troppo piccolo" in line for line in cm.output),
            f"warning non trovato: {cm.output}",
        )
        self.assertEqual(lag._samples.maxlen, LoopLagMonitor.MAX_SAMPLES)


if __name__ == "__main__":
    from core.logging_setup import configure as _configure
    _configure(level="WARNING")  # silenzia logger.exception nei test di errore
    unittest.main()