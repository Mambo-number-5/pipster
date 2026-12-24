# tests/unit/exchanges/bitget/test_bitget_ingestion.py
"""Test unitari del BitgetIngestionWorker (A3.2).

Coprono solo la logica Bitget-specifica: mapping V3, parsing dei payload
WS, watermark, scadenza candela live. La logica del base worker
(process_live_candle, gap filling, paginazione) è già coperta in
tests/integration/core/test_baseingestion_engine.py.

Nessuna rete: Redis, REST client e WS client sono fake in-memory.
"""
import asyncio
import json
import logging
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from typing import cast

from core.models import Candle
from exchanges.bitget.ingestion import BitgetIngestionWorker
from exchanges.bitget.bitget_rest import BitgetRestClient
from exchanges.bitget.bitget_ws import BitgetWsClient

logger = logging.getLogger(__name__)


# =============================================================================
# FakeRedis — in-memory, implementa solo i metodi usati dal worker
# =============================================================================

class FakeRedis:
    """Stream e hash in-memory con le stesse semantiche di Redis per XADD."""

    def __init__(self) -> None:
        self.streams: dict[str, list[tuple[str, dict]]] = {}
        self.hashes: dict[str, dict] = {}

    async def xadd(self, name, fields, id=None, maxlen=None, approximate=True):
        stream = self.streams.setdefault(name, [])
        if id is not None and stream:
            last_ts = int(stream[-1][0].split("-")[0])
            new_ts = int(id.split("-")[0])
            if new_ts <= last_ts:
                from redis.exceptions import ResponseError
                raise ResponseError("ID specified in XADD is equal or smaller")
        stream.append((id or f"{len(stream)}-0", dict(fields)))
        return id

    async def xrevrange(self, name, max="+", min="-", count=1):
        stream = self.streams.get(name, [])
        return stream[-count:] if stream else []

    async def xlen(self, name):
        return len(self.streams.get(name, []))

    async def hset(self, name, mapping):
        self.hashes.setdefault(name, {}).update(mapping)
        return 1

    async def exists(self, name):
        return 1 if name in self.hashes or name in self.streams else 0


# =============================================================================
# FakeRestClient — get_candles configurabile
# =============================================================================

class FakeRestClient:
    def __init__(self, responses: list[list[list[str]]] | None = None) -> None:
        self._clock = SimpleNamespace(now_ms=lambda: 1_700_000_000_000)
        self._responses = list(responses or [])
        self.calls: list[dict] = []
        self.synced = False
        self.max_candles_per_request = 1000

    async def get_candles(self, **kwargs):
        self.calls.append(kwargs)
        if self._responses:
            return self._responses.pop(0)
        return []

    async def sync_server_time(self) -> None:
        self.synced = True


# =============================================================================
# FakeWsClient — registra subscribe/start/stop
# =============================================================================

class FakeWsClient:
    def __init__(self, block_on_start: bool = True) -> None:
        self.subscribe = AsyncMock()
        self.stop = AsyncMock()
        self._block_on_start = block_on_start
        self._start_event = asyncio.Event()
        self.start_called = False


    async def start(self) -> None:
        self.start_called = True
        if self._block_on_start:
            await self._start_event.wait()

    def release(self) -> None:
        self._start_event.set()


# =============================================================================
# Helper
# =============================================================================

def _make_worker(
    *,
    timeframe: str = "1m",
    inst_type: str = "SPOT",
    rest_responses: list | None = None,
    redis: FakeRedis | None = None,
    ws: FakeWsClient | None = None,
    stop_event: asyncio.Event | None = None,
) -> tuple[BitgetIngestionWorker, FakeRestClient, FakeWsClient, FakeRedis]:
    rest = FakeRestClient(responses=rest_responses)
    ws = ws or FakeWsClient(block_on_start=False)
    redis = redis or FakeRedis()
    worker = BitgetIngestionWorker(
        symbol="BTCUSDT",
        timeframe=timeframe,
        inst_type=inst_type,
        redis_client=redis,
        rest_client=cast(BitgetRestClient, rest),
        ws_client=cast(BitgetWsClient, ws),
        stop_event=stop_event,
        warmup_candles=10,
    )
    return worker, rest, ws, redis


# =============================================================================
# Mapping
# =============================================================================

class TestBitgetIngestionMapping(unittest.TestCase):

    def test_interval_mapping(self) -> None:
        """I timeframe comuni mappano al formato V3 documentato."""
        expected = {
            "1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m",
            "1h": "1H", "4h": "4H", "12h": "12H", "1d": "1D",
        }
        for std, v3 in expected.items():
            w, _, _, _ = _make_worker(timeframe=std)
            self.assertEqual(w._interval_v3(), v3, f"{std} → {v3}")

    def test_interval_unknown_raises(self) -> None:
        """Timeframe non mappato → ValueError."""
        w, _, _, _ = _make_worker(timeframe="7m")
        with self.assertRaises(ValueError):
            w._interval_v3()

    def test_inst_type_mapping(self) -> None:
        """inst_type uppercase → slug V3."""
        cases = {
            "SPOT": "spot",
            "USDT-FUTURES": "usdt-futures",
            "COIN-FUTURES": "coin-futures",
            "USDC-FUTURES": "usdc-futures",
        }
        for it, v3 in cases.items():
            w, _, _, _ = _make_worker(inst_type=it)
            self.assertEqual(w._inst_type_v3(), v3)

    def test_inst_type_unknown_raises(self) -> None:
        """inst_type non ammesso → ValueError in costruzione."""
        with self.assertRaises(ValueError):
            _make_worker(inst_type="MARGIN")

    def test_market_type_spot_vs_futures(self) -> None:
        """market_type deriva da inst_type per la chiave Redis."""
        w_spot, _, _, _ = _make_worker(inst_type="SPOT")
        w_fut, _, _, _ = _make_worker(inst_type="USDT-FUTURES")
        self.assertEqual(w_spot.market_type, "spot")
        self.assertEqual(w_fut.market_type, "futures")


# =============================================================================
# fetch_historic_klines
# =============================================================================

class TestFetchHistoricKlines(unittest.IsolatedAsyncioTestCase):

    async def test_maps_v3_row_to_candle(self) -> None:
        """Una riga V3 (7 campi) diventa Candle con is_closed=True."""
        row = ["1690000000000", "100.5", "101.0", "99.5", "100.8", "10.0", "1000.0"]
        w, rest, _, _ = _make_worker(rest_responses=[[row]])
        candles = await w.fetch_historic_klines(limit=10)
        self.assertEqual(len(candles), 1)
        c = candles[0]
        self.assertEqual(c.timestamp, 1690000000000)
        self.assertEqual(c.open, 100.5)
        self.assertEqual(c.close, 100.8)
        self.assertEqual(c.volume_quote, 1000.0)
        self.assertTrue(c.is_closed)
        self.assertEqual(rest.calls[0]["category"], "SPOT")
        self.assertEqual(rest.calls[0]["interval"], "1m")

    async def test_skips_malformed_rows(self) -> None:
        """Righe con campi mancanti vengono scartate, senza eccezione."""
        good = ["1690000000000", "1", "2", "0.5", "1.5", "10", "20"]
        bad_short = ["1690000000000", "1", "2"]
        bad_nan = ["1690000000000", "NaN", "2", "0.5", "1.5", "10", "20"]
        w, _, _, _ = _make_worker(rest_responses=[[good, bad_short, bad_nan]])
        candles = await w.fetch_historic_klines()
        self.assertEqual(len(candles), 1)

    async def test_sorts_by_timestamp(self) -> None:
        """L'output è ordinato cronologicamente crescente."""
        r1 = ["1690000000060", "1", "2", "0.5", "1.5", "10", "20"]
        r2 = ["1690000000000", "1", "2", "0.5", "1.5", "10", "20"]
        w, _, _, _ = _make_worker(rest_responses=[[r1, r2]])
        candles = await w.fetch_historic_klines()
        self.assertEqual([c.timestamp for c in candles],
                         [1690000000000, 1690000000060])


# =============================================================================
# _process_message
# =============================================================================

class TestProcessMessage(unittest.IsolatedAsyncioTestCase):

    def _kline_msg(self, start: int, close: float = 1.5, ts: int = 0) -> str:
        # OHLC coerente: high >= max(open, close), low <= min(open, close)
        o, h, l, c = 1.0, 2.0, 0.5, close
        h = max(h, o, c)
        l = min(l, o, c)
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

    async def test_updates_last_server_ts(self) -> None:
        """Il campo `ts` dell'envelope viene salvato in `last_server_ts`."""
        w, _, _, _ = _make_worker()
        await w._process_message(self._kline_msg(1690000000000, ts=1700000000000))
        self.assertEqual(w.last_server_ts, 1700000000000)

    async def test_open_candle_goes_to_hash(self) -> None:
        """Un primo messaggio crea candela live (is_closed=False) → hash."""
        w, _, _, redis = _make_worker()
        await w._process_message(self._kline_msg(1690000000000))
        self.assertIsNotNone(w._live_candle)
        if w._live_candle is not None:
            self.assertFalse(w._live_candle.is_closed)
        self.assertIn(w.redis_live_key, redis.hashes)

    async def test_watermark_closes_previous_candle(self) -> None:
        """Un secondo messaggio con timestamp maggiore chiude la precedente."""
        w, _, _, redis = _make_worker()
        # Prima candela
        await w._process_message(self._kline_msg(1690000000000))
        # Seconda candela: stesso tf ma +60s
        await w._process_message(self._kline_msg(1690000000000 + 60_000))
        # La prima (ts=1690000000000) deve essere chiusa e pushata nello stream
        stream = redis.streams.get(w.redis_stream, [])
        self.assertEqual(len(stream), 1)
        self.assertEqual(stream[0][1]["timestamp"], "1690000000000")
        # La live è la seconda
        if w._live_candle is not None:
            self.assertEqual(w._live_candle.timestamp, 1690000000000 + 60_000)

    async def test_ignores_non_kline_topic(self) -> None:
        """Messaggi ticker/books sono ignorati."""
        w, _, _, redis = _make_worker()
        msg = json.dumps({
            "arg": {"instType": "spot", "topic": "ticker", "symbol": "BTCUSDT"},
            "data": [{"lastPrice": "100"}],
        })
        await w._process_message(msg)
        self.assertIsNone(w._live_candle)
        self.assertEqual(redis.streams.get(w.redis_stream, []), [])

    async def test_ignores_invalid_json(self) -> None:
        """JSON malformato non solleva."""
        w, _, _, _ = _make_worker()
        await w._process_message("not-json")
        self.assertIsNone(w._live_candle)

    async def test_ignores_malformed_kline_payload(self) -> None:
        """Kline con campi mancanti non solleva, candela scartata."""
        w, _, _, _ = _make_worker()
        msg = json.dumps({
            "arg": {"instType": "spot", "topic": "kline", "symbol": "BTCUSDT"},
            "data": [{"start": "1690000000000"}],   # mancano open/high/...
        })
        await w._process_message(msg)
        self.assertIsNone(w._live_candle)


# =============================================================================
# _flush_live_candle_if_expired
# =============================================================================

class TestFlushLiveCandle(unittest.IsolatedAsyncioTestCase):

    async def test_flush_expires_candle_by_server_ts(self) -> None:
        """Quando last_server_ts supera start+tf_ms, la candela viene chiusa."""
        w, _, _, redis = _make_worker(timeframe="1m")
        w._live_candle = Candle(
            timestamp=1690000000000, open=1, high=2, low=0.5, close=1.5,
            volume_base=10, volume_quote=20, is_closed=False,
        )
        w.last_server_ts = 1690000000000 + 60_001   # oltre il tf
        await w._flush_live_candle_if_expired()
        self.assertIsNone(w._live_candle)
        self.assertEqual(len(redis.streams.get(w.redis_stream, [])), 1)

    async def test_flush_does_nothing_if_not_expired(self) -> None:
        """Se il tf non è scaduto, la candela resta live."""
        w, _, _, redis = _make_worker(timeframe="1m")
        w._live_candle = Candle(
            timestamp=1690000000000, open=1, high=2, low=0.5, close=1.5,
            volume_base=10, volume_quote=20, is_closed=False,
        )
        w.last_server_ts = 1690000000000 + 30_000   # sotto il tf
        await w._flush_live_candle_if_expired()
        self.assertIsNotNone(w._live_candle)
        self.assertEqual(redis.streams.get(w.redis_stream, []), [])

    async def test_flush_noop_without_live_candle(self) -> None:
        """Senza candela live, no-op."""
        w, _, _, _ = _make_worker()
        await w._flush_live_candle_if_expired()   # nessuna eccezione


# =============================================================================
# _run_ws_listener — orchestrazione
# =============================================================================

class TestListenWebsocketStream(unittest.IsolatedAsyncioTestCase):

    async def test_subscribe_is_called_with_kline_req(self) -> None:
        """_run_ws_listener sottoscrive il canale kline corretto e avvia il client."""
        ws = FakeWsClient(block_on_start=False)
        w, _, _, _ = _make_worker(inst_type="USDT-FUTURES", ws=ws)

        await asyncio.wait_for(w._run_ws_listener(), timeout=2.0)

        ws.subscribe.assert_awaited_once()
        args, _ = ws.subscribe.call_args
        req = args[0][0]
        self.assertEqual(req.topic, "kline")
        self.assertEqual(req.inst_type, "usdt-futures")
        self.assertEqual(req.interval, "1m")

    async def test_stop_event_terminates_orchestrate(self) -> None:
        """stop_event settato → _orchestrate_live ritorna e chiude il WS."""
        stop = asyncio.Event()
        ws = FakeWsClient(block_on_start=True)
        w, _, _, _ = _make_worker(ws=ws, stop_event=stop)

        async def trigger_stop():
            await asyncio.sleep(0.05)
            stop.set()
            ws.release()

        asyncio.create_task(trigger_stop())
        await asyncio.wait_for(w._orchestrate_live(), timeout=2.0)
        ws.stop.assert_awaited()

    async def test_watchdog_crash_propagates(self) -> None:
        """ws_client.start() solleva → _run_ws_listener propaga → _orchestrate_live crasha."""
        ws = FakeWsClient()

        async def crash_start():
            raise RuntimeError("watchdog simulated")

        ws.start = crash_start  # type: ignore[assignment]
        w, _, _, _ = _make_worker(ws=ws)

        with self.assertRaises(RuntimeError) as ctx:
            await asyncio.wait_for(w._orchestrate_live(), timeout=2.0)
        self.assertIn("watchdog simulated", str(ctx.exception))

    async def test_backpressure_timeout_propagates(self) -> None:
        """Coda piena senza consumer → _on_ws_message solleva BackpressureTimeout."""
        from core.exceptions import BackpressureTimeout
        from core.queue import BoundedMessageQueue

        w, _, _, _ = _make_worker()
        w._msg_queue = BoundedMessageQueue[str](maxsize=1, put_timeout=0.02, name="test")
        await w._msg_queue.put("filler")

        with self.assertRaises(BackpressureTimeout):
            await w._on_ws_message("overflow")

class TestBitgetHealthDetails(unittest.TestCase):
    """Test di BitgetIngestionWorker._health_details() (A8).

    Verifica che ws_connected sia esposto nei dettagli health quando il
    ws_client ha la property `is_connected`. _make_worker è keyword-only
    e ritorna (worker, rest, ws, redis).
    """

    def _make_worker_with_ws(self, connected: bool = True):
        """Crea worker con ws_client mockato (is_connected=connected)."""
        mock_ws = MagicMock()
        mock_ws.is_connected = connected
        worker, _, _, _ = _make_worker(ws=mock_ws)
        return worker, mock_ws

    def test_ws_connected_true(self) -> None:
        worker, _ = self._make_worker_with_ws(connected=True)
        self.assertEqual(worker._health_details(), {"ws_connected": True})

    def test_ws_connected_false(self) -> None:
        worker, _ = self._make_worker_with_ws(connected=False)
        self.assertEqual(worker._health_details(), {"ws_connected": False})

    def test_ws_client_missing_returns_empty(self) -> None:
        """FakeWsClient non ha is_connected → _health_details ritorna {}."""
        # ws=None → _make_worker crea FakeWsClient (nessuna is_connected)
        worker, _, _, _ = _make_worker()
        self.assertEqual(worker._health_details(), {})

if __name__ == "__main__":
    from core.logging_setup import configure as _configure
    _configure(level="INFO")
    unittest.main()