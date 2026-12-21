# tests/integration/exchanges/bitget/test_bitget_ingestion.py
"""Integration test verticale di BitgetIngestionWorker (A3.3).

BitgetIngestionWorker + Redis reale (db 15) + client mockati.
Verifica la catena: payload V3 → WsEnvelope → Candle → watermark → Redis.

Non copre il formato reale Bitget (contract test) né il bootstrap (A5).
"""
import asyncio
import json
import logging
import unittest
from types import SimpleNamespace
from typing import Awaitable, cast

from unittest.mock import AsyncMock

import redis.asyncio as redis

from core.models import Candle
from exchanges.bitget.ingestion import BitgetIngestionWorker

from tests.integration._env import redis_host, redis_port, redis_db_test, socket_timeout, socket_connect_timeout

logger = logging.getLogger(__name__)


# =============================================================================
# Fake clients (stessi del file unit, duplicati per indipendenza del test)
# =============================================================================

class FakeRestClient:

    def __init__(self, responses=None) -> None:
        self._clock = SimpleNamespace(now_ms=lambda: 1_700_000_000_000)
        self._responses = list(responses or [])
        self.calls: list[dict] = []
        self.max_candles_per_request: int = 1000   # attributo letto dal worker

    async def get_candles(self, **kwargs):
        self.calls.append(kwargs)
        return self._responses.pop(0) if self._responses else []

    async def sync_server_time(self) -> None:
        pass


class FakeWsClient:
    def __init__(self) -> None:
        self.subscribe = AsyncMock()
        self.stop = AsyncMock()
        self._start_event = asyncio.Event()

    async def start(self) -> None:
        await self._start_event.wait()

    def release(self) -> None:
        self._start_event.set()


# =============================================================================
# Helper
# =============================================================================

def _kline_msg(start: int, close: float = 1.5, ts: int = 0) -> str:
    o, c = 1.0, close
    h = max(2.0, o, c)
    l = min(0.5, o, c)
    return json.dumps({
        "arg": {"instType": "spot", "topic": "kline",
                "symbol": "BTCUSDT", "interval": "1m"},
        "action": "snapshot",
        "data": [{
            "start": str(start), "open": str(o), "high": str(h),
            "low": str(l), "close": str(c),
            "volume": "10", "turnover": "20",
        }],
        "ts": ts,
    })


def _make_worker(redis_client, rest, ws, stop_event=None):
    return BitgetIngestionWorker(
        symbol="BTCUSDT",
        timeframe="1m",
        inst_type="SPOT",
        redis_client=redis_client,
        rest_client=rest,
        ws_client=ws,
        stop_event=stop_event,
        warmup_candles=10,
    )


# =============================================================================
# Base: Redis db 15
# =============================================================================

class TestBitgetIngestionIntegration(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self) -> None:
        host = redis_host()
        port = redis_port()
        self.redis_client = redis.Redis(host=host, port=port, db=redis_db_test(), decode_responses=True,
                                        socket_timeout=socket_timeout(),
                                        socket_connect_timeout=socket_connect_timeout())
        await self.redis_client.flushdb()
        self.rest = FakeRestClient()
        self.ws = FakeWsClient()
        self.worker = _make_worker(self.redis_client, self.rest, self.ws)

    async def asyncTearDown(self) -> None:
        await self.redis_client.flushdb()
        await self.redis_client.aclose()


    # =============================================================================
    # Warm-up via REST mock → stream popolato
    # =============================================================================

    async def test_warmup_populates_stream(self) -> None:
        self.rest._responses = [[
            ["1690000000000", "1", "2", "0.5", "1.5", "10", "20"],
            ["1690000060000", "1.5", "2.5", "1.0", "2.0", "11", "22"],
            ["1690000120000", "2", "3", "1.5", "2.5", "12", "24"],
        ]]
        await self.worker._warmup_storico()

        # Debug: cosa è successo?
        logger.info(f"REST calls: {self.rest.calls}")
        logger.info(f"Responses remaining: {self.rest._responses}")
        entries = await self.redis_client.xrange(self.worker.redis_stream)
        logger.info(f"Stream entries: {entries}")

        self.assertEqual(await self.redis_client.xlen(self.worker.redis_stream), 3)

    # =============================================================================
    # Live: watermark → stream + hash
    # =============================================================================

    async def test_open_candle_in_hash_then_watermark_to_stream(self) -> None:
        """Primo tick → hash (live). Secondo tick → primo chiuso in stream."""
        await self.worker._process_message(_kline_msg(1690000000000, close=1.5))
        # Candela aperta nell'hash
        live_hash = await cast(Awaitable[dict[str, str]], self.redis_client.hgetall(self.worker.redis_live_key))
        self.assertEqual(live_hash["timestamp"], "1690000000000")
        self.assertEqual(live_hash["is_closed"], "0")
        self.assertEqual(await self.redis_client.xlen(self.worker.redis_stream), 0)

        # Secondo tick con timestamp maggiore → chiusura della prima
        await self.worker._process_message(_kline_msg(1690000060000, close=2.0))
        stream_len = await self.redis_client.xlen(self.worker.redis_stream)
        self.assertEqual(stream_len, 1)
        entries = await self.redis_client.xrange(self.worker.redis_stream)
        if entries is not None and entries[0] is not None and entries[0][1] is not None:
            self.assertEqual(entries[0][1]["timestamp"], "1690000000000")
            self.assertEqual(entries[0][1]["close"], "1.5")
        # La nuova live è nell'hash
        live_hash2 = await cast(Awaitable[dict[str, str]], self.redis_client.hgetall(self.worker.redis_live_key))
        self.assertEqual(live_hash2["timestamp"], "1690000060000")


    # =============================================================================
    # Gap detection
    # =============================================================================

    async def test_gap_detection_fills_via_rest(self) -> None:
        """Salto di 2 timeframe → _fill_gap chiama REST e salva la candela mancante."""
        # Pre-popola lo stream con T0
        await self.worker.push_to_redis(Candle(
            timestamp=1690000000000, open=1, high=2, low=0.5, close=1.5,
            volume_base=10, volume_quote=20, is_closed=True,
        ))
        self.worker.last_saved_timestamp = 1690000000000

        # REST deve rispondere con la candela T0+60s (il gap)
        self.rest._responses = [[
            ["1690000060000", "1.5", "2.5", "1.0", "2.0", "11", "22"],
        ]]

        # Arriva la candela live a T0+120s (gap di 2 tf)
        gap_ts = 1690000000000 + 60_000 * 2
        await self.worker._process_message(_kline_msg(gap_ts, close=2.5))

        # Forza la chiusura della live: è il meccanismo che innesca il gap detection
        self.worker.last_server_ts = gap_ts + 60_001
        await self.worker._flush_live_candle_if_expired()

        stream_len = await self.redis_client.xlen(self.worker.redis_stream)
        self.assertGreaterEqual(stream_len, 3)
        entries = await self.redis_client.xrange(self.worker.redis_stream)
        if entries is not None:
            timestamps = [int(e[1]["timestamp"]) for e in entries if e[1] is not None]
            self.assertIn(1690000000000, timestamps)
            self.assertIn(1690000060000, timestamps)   # gap colmato
            self.assertIn(gap_ts, timestamps)          # candela live chiusa

    # =============================================================================
    # Duplicati nativi Redis
    # =============================================================================

    async def test_duplicate_push_rejected_by_redis(self) -> None:
        """Due push dello stesso timestamp → solo una riga in stream (ID nativo)."""
        candle = Candle(
            timestamp=1690000000000, open=1, high=2, low=0.5, close=1.5,
            volume_base=10, volume_quote=20, is_closed=True,
        )
        r1 = await self.worker.push_to_redis(candle)
        r2 = await self.worker.push_to_redis(candle)
        self.assertEqual(r1, 1)
        self.assertEqual(r2, 0)
        self.assertEqual(await self.redis_client.xlen(self.worker.redis_stream), 1)


    # =============================================================================
    # Flush candela scaduta
    # =============================================================================

    async def test_flush_expired_writes_to_stream(self) -> None:
        """Candela live con tf scaduto → flush la chiude e la scrive nello stream."""
        await self.worker._process_message(_kline_msg(1690000000000, close=1.5))
        # Simula il server che ha già superato il timeframe
        self.worker.last_server_ts = 1690000000000 + 60_001
        await self.worker._flush_live_candle_if_expired()

        self.assertIsNone(self.worker._live_candle)
        self.assertEqual(await self.redis_client.xlen(self.worker.redis_stream), 1)
        entries = await self.redis_client.xrange(self.worker.redis_stream)
        if entries is not None and entries[0] is not None and entries[0][1] is not None:
            self.assertEqual(entries[0][1]["timestamp"], "1690000000000")


if __name__ == "__main__":
    from core.logging_setup import configure as _configure
    _configure(level="INFO")
    unittest.main()