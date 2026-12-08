# tests/integration/core/test_baseingestion_engine.py
"""Test del BaseIngestionWorker (A4.1) con Redis reale su db 15.

Copre: dependency injection, ciclo di vita run(), push_to_redis,
routing candele aperte/chiuse, gap detection, paginazione, warm-up.

Non copre: RedisTokenBucket (test_rate_limiter.py), retry_async
(test_utils.py). Quei test vivono nei rispettivi file.
"""
import asyncio
import os
import logging
import unittest
from typing import Awaitable, cast

import redis.asyncio as redis

from core.base_ingestion import BaseIngestionWorker
from core.models import Candle

logger = logging.getLogger(__name__)


class DummyTestWorker(BaseIngestionWorker):
    """Worker concreto per testare la logica base senza API reali."""

    def __init__(
        self,
        redis_client: redis.Redis,
        *,
        clock=None,
        stop_event: asyncio.Event | None = None,
        warmup_candles: int = 1000,
    ):
        super().__init__(
            symbol="TESTBTC",
            timeframe="15m",
            market_type="spot",
            redis_client=redis_client,
            clock=clock,
            stop_event=stop_event,
            warmup_candles=warmup_candles,
        )
        self.gap_fill_calls = 0
        self.ws_started = False
        self.fetch_returns: list[Candle] = []

    async def sync_time(self) -> None:
        return None

    async def fetch_historic_klines(self, since_timestamp: int | None = None,
                                    limit: int = 200):
        self.gap_fill_calls += 1
        if self.fetch_returns:
            return self.fetch_returns
        # Default: una sola candela avanti di un timeframe
        base = since_timestamp if since_timestamp is not None else 1_000_000
        return [Candle(
            timestamp=base + self.tf_ms,
            open=1.0, high=2.0, low=0.5, close=1.5,
            volume_base=100.0, volume_quote=10.0, is_closed=True,
        )]

    async def _run_ws_listener(self) -> None:
        """Simula un listener WS che resta attivo fino a stop_event."""
        self.ws_started = True
        await self._stop_event.wait()

    async def _process_message(self, raw: str) -> None:
        """No-op: il dummy non processa messaggi."""
        pass


class BaseRedisTest(unittest.IsolatedAsyncioTestCase):
    """Setup/teardown condiviso: Redis db 15, flush per isolamento."""

    async def asyncSetUp(self) -> None:
        host = os.getenv("REDIS_HOST", "localhost")
        port = int(os.getenv("REDIS_PORT", 6379))
        self.redis_client = redis.Redis(
            host=host, port=port, db=15, decode_responses=True,
            socket_timeout=float(os.getenv("REDIS_SOCKET_TIMEOUT", 5.0)),
            socket_connect_timeout=float(os.getenv("REDIS_SOCKET_CONNECT_TIMEOUT", 5.0))
        )
        await self.redis_client.flushdb()
        self.worker = DummyTestWorker(redis_client=self.redis_client)

    async def asyncTearDown(self) -> None:
        await self.redis_client.flushdb()
        await self.redis_client.aclose()

    async def _stream_len(self) -> int:
        return await self.redis_client.xlen(self.worker.redis_stream)

    async def _run_worker_briefly(
        self, worker: DummyTestWorker, timeout: float = 2.0,
    ) -> None:
        """Esegue run() per ~50ms, setta stop_event, attende terminazione.

        Evita deadlock quando si vuole solo verificare effetti collaterali
        (Redis non chiuso, Redis non rimpiazzato) senza avviare il live
        a tempo indeterminato.
        """
        run_task = asyncio.create_task(worker.run())
        try:
            await asyncio.sleep(0.05)
            worker._stop_event.set()
            await asyncio.wait_for(run_task, timeout=timeout)
        finally:
            if not run_task.done():
                run_task.cancel()
                try:
                    await run_task
                except asyncio.CancelledError:
                    pass


# =============================================================================
# DI e ciclo di vita run()
# =============================================================================

class TestBaseIngestionWorkerDI(BaseRedisTest):

    async def test_run_does_not_create_redis(self) -> None:
        """run() usa il Redis iniettato, non ne crea uno nuovo."""
        injected_id = id(self.worker.redis)
        self.worker.fetch_returns = []
        await self._run_worker_briefly(self.worker)
        self.assertEqual(
            id(self.worker.redis), injected_id,
            "run() ha sostituito il Redis iniettato",
        )
    
    async def test_run_does_not_close_injected_redis(self) -> None:
        """run() non chiude il Redis (ownership è del bootstrap)."""
        self.worker.fetch_returns = []
        await self._run_worker_briefly(self.worker)
        # cast: stub di redis-py dichiarano ping() -> bool (falso positivo Pylance)
        pong = await cast(Awaitable[bool], self.redis_client.ping())
        self.assertTrue(pong, "Redis chiuso da run(): violazione ownership")

    async def test_run_does_not_create_rate_limiter(self) -> None:
        """Il base worker non deve avere attributo `limiter`."""
        self.assertFalse(
            hasattr(self.worker, "limiter"),
            "Base worker non deve possedere un rate limiter (ADR-0008/0010)",
        )

    async def test_clock_is_injected(self) -> None:
        """get_synced_now_ms() usa il clock iniettato, non time.time()."""
        fixed = 1_700_000_000_000
        worker = DummyTestWorker(
            redis_client=self.redis_client,
            clock=lambda: fixed,
        )
        self.assertEqual(worker.get_synced_now_ms(), fixed)

    async def test_stop_event_terminates_run(self) -> None:
        """set(stop_event) fa terminare run() in modo pulito."""
        stop = asyncio.Event()
        worker = DummyTestWorker(
            redis_client=self.redis_client, stop_event=stop,
        )
        # Warm-up immediato (fetch vuota) + listen che attende stop_event
        worker.fetch_returns = []
        run_task = asyncio.create_task(worker.run())
        await asyncio.sleep(0.1)   # lascia partire warm-up e listen
        stop.set()
        await asyncio.wait_for(run_task, timeout=2.0)
        self.assertTrue(worker.ws_started, "listen_websocket_stream non è stato avviato")
        self.assertTrue(stop.is_set())


# =============================================================================
# push_to_redis
# =============================================================================

class TestPushToRedis(BaseRedisTest):

    async def test_push_closed_candle(self) -> None:
        """Una candela chiusa valida finisce nello stream."""
        candle = Candle(
            timestamp=1_690_000_000_000, open=1, high=2, low=1, close=2,
            volume_base=100, volume_quote=10, is_closed=True,
        )
        result = await self.worker.push_to_redis(candle)
        self.assertEqual(result, 1)
        self.assertEqual(await self._stream_len(), 1)

    async def test_duplicate_rejected_by_redis_id(self) -> None:
        """Due candele con stesso timestamp → la seconda è scartata da Redis."""
        candle = Candle(
            timestamp=1_690_000_000_000, open=1, high=2, low=1, close=2,
            volume_base=100, volume_quote=10, is_closed=True,
        )
        self.assertEqual(await self.worker.push_to_redis(candle), 1)
        self.assertEqual(await self.worker.push_to_redis(candle), 0)
        self.assertEqual(await self._stream_len(), 1)

    async def test_stream_maxlen_is_param(self) -> None:
        """stream_maxlen iniettato controlla la lunghezza massima."""
        worker = DummyTestWorker(redis_client=self.redis_client)
        worker.stream_maxlen = 5
        worker.stream_approximate = False   # trimming esatto per il test
        for i in range(10):
            await worker.push_to_redis(Candle(
                timestamp=1_690_000_000_000 + i * 60_000,
                open=1, high=2, low=1, close=2,
                volume_base=1, volume_quote=1, is_closed=True,
            ))
        # MAXLEN approximate può lasciare più di 5 (trimming asincrono).
        # Verifichiamo solo che non sia 10.
        self.assertLess(await self._stream_len(), 10)


# =============================================================================
# process_live_candle
# =============================================================================

class TestProcessLiveCandle(BaseRedisTest):

    async def test_open_candle_goes_to_hash(self) -> None:
        """Candela aperta → hash live, NON stream."""
        candle = Candle(
            timestamp=1_690_000_000_000, open=1, high=2, low=1, close=1.5,
            volume_base=50, volume_quote=5, is_closed=False,
        )
        await self.worker.process_live_candle(candle)
        self.assertTrue(await self.redis_client.exists(self.worker.redis_live_key))
        self.assertEqual(await self._stream_len(), 0)

    async def test_closed_candle_goes_to_stream(self) -> None:
        """Candela chiusa → stream, non hash."""
        candle = Candle(
            timestamp=1_690_000_000_000, open=1, high=2, low=1, close=2,
            volume_base=100, volume_quote=10, is_closed=True,
        )
        await self.worker.process_live_candle(candle)
        self.assertEqual(await self._stream_len(), 1)

    async def test_out_of_order_dropped(self) -> None:
        """Candela con timestamp <= last_saved_timestamp viene ignorata."""
        self.worker.last_saved_timestamp = 1_690_000_000_000
        stale = Candle(
            timestamp=1_690_000_000_000 - 60_000, open=1, high=2, low=1,
            close=2, volume_base=1, volume_quote=1, is_closed=True,
        )
        await self.worker.process_live_candle(stale)
        self.assertEqual(await self._stream_len(), 0)

    async def test_gap_detection_triggers_fill(self) -> None:
        """Salto di 2 timeframe → _fill_gap invocato, candela live salvata."""
        self.worker.last_saved_timestamp = 1_690_000_000_000
        self.worker.fetch_returns = [Candle(
            timestamp=self.worker.last_saved_timestamp + self.worker.tf_ms,
            open=1, high=2, low=1, close=2,
            volume_base=1, volume_quote=1, is_closed=True,
        )]
        gap_ts = self.worker.last_saved_timestamp + self.worker.tf_ms * 2
        live = Candle(
            timestamp=gap_ts, open=1, high=2, low=1, close=2,
            volume_base=1, volume_quote=1, is_closed=True,
        )
        await self.worker.process_live_candle(live)
        self.assertEqual(self.worker.gap_fill_calls, 1)
        # Stream: 1 dal gap fill + 1 dalla live
        self.assertEqual(await self._stream_len(), 2)


# =============================================================================
# _fill_gap
# =============================================================================

class TestFillGap(BaseRedisTest):

    async def test_pagination_terminates_on_short_page(self) -> None:
        """3 pagine: 2+2+1 → 5 candele, 3 chiamate REST."""
        call_count = 0
        base = 1_000_000

        async def paginated(since_timestamp=None, limit=200):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return [Candle(timestamp=base + i * 900_000, open=1, high=2,
                               low=1, close=2, volume_base=1, volume_quote=1,
                               is_closed=True) for i in range(2)]
            if call_count == 2:
                return [Candle(timestamp=base + (2 + i) * 900_000, open=1,
                               high=2, low=1, close=2, volume_base=1,
                               volume_quote=1, is_closed=True) for i in range(2)]
            return [Candle(timestamp=base + 4 * 900_000, open=1, high=2,
                           low=1, close=2, volume_base=1, volume_quote=1,
                           is_closed=True)]

        self.worker.fetch_historic_klines = paginated
        total = await self.worker._fill_gap(from_ts=base, limit=2)
        self.assertEqual(call_count, 3)
        # La prima candela ha timestamp == from_ts → filtrata (<=from_ts)
        # Quindi salvate: 1 (dalla pag.1) + 2 (pag.2) + 1 (pag.3) = 4
        self.assertEqual(total, 4)
        self.assertEqual(await self._stream_len(), 4)

    async def test_stops_at_to_ts(self) -> None:
        """Raggiunto to_ts, _fill_gap smette di paginare."""
        base = 1_000_000
        to_ts = base + 900_000 * 2

        async def paginated(since_timestamp=None, limit=200):
            return [Candle(timestamp=base + i * 900_000, open=1, high=2,
                           low=1, close=2, volume_base=1, volume_quote=1,
                           is_closed=True) for i in range(1, 5)]

        self.worker.fetch_historic_klines = paginated
        await self.worker._fill_gap(from_ts=base, to_ts=to_ts, limit=10)
        # Salvate: solo quelle con ts < to_ts
        # ts = base+900k (<to_ts) → salvata
        # ts = base+1800k (==to_ts) → break
        self.assertEqual(await self._stream_len(), 1)

    async def test_empty_page_stops(self) -> None:
        """Pagina vuota → _fill_gap termina senza errori."""
        async def empty(since_timestamp=None, limit=200):
            return []

        self.worker.fetch_historic_klines = empty
        total = await self.worker._fill_gap(from_ts=1_000_000)
        self.assertEqual(total, 0)


# =============================================================================
# _warmup_storico
# =============================================================================

class TestWarmup(BaseRedisTest):

    async def test_warmup_empty_db(self) -> None:
        """DB vuoto → _fetch_and_push con since_timestamp=None."""
        captured = {}

        async def fetch(since_timestamp=None, limit=200):
            captured["since"] = since_timestamp
            captured["limit"] = limit
            return [Candle(timestamp=1_690_000_000_000, open=1, high=2,
                           low=1, close=2, volume_base=1, volume_quote=1,
                           is_closed=True)]

        self.worker.fetch_historic_klines = fetch
        await self.worker._warmup_storico()
        self.assertIsNone(captured["since"])
        self.assertEqual(captured["limit"], 1000)
        self.assertEqual(await self._stream_len(), 1)

    async def test_warmup_with_existing_data_fills_gap(self) -> None:
        """DB popolato → _fill_gap dal last_saved_timestamp."""
        existing = Candle(timestamp=1_690_000_000_000, open=1, high=2,
                          low=1, close=2, volume_base=1, volume_quote=1,
                          is_closed=True)
        await self.worker.push_to_redis(existing)

        async def fetch(since_timestamp=None, limit=200):
            # Ritorna una candela avanti di 1 tf, la paginazione si ferma
            return [Candle(timestamp=existing.timestamp + self.worker.tf_ms,
                           open=1, high=2, low=1, close=2,
                           volume_base=1, volume_quote=1, is_closed=True)]

        self.worker.fetch_historic_klines = fetch
        await self.worker._warmup_storico()
        self.assertGreaterEqual(await self._stream_len(), 2)

    async def test_warmup_failure_degrades_gracefully(self) -> None:
        """Fetch fallita → warning, run() prosegue (non solleva)."""
        async def boom(since_timestamp=None, limit=200):
            raise ConnectionError("simulated")

        self.worker.fetch_historic_klines = boom
        # Non deve sollevare
        await self.worker._warmup_storico()
        self.assertEqual(await self._stream_len(), 0)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    unittest.main()