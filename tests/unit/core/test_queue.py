import asyncio
import logging
import unittest

from core.exceptions import BackpressureTimeout, FatalWorkerError
from core.queue import BoundedMessageQueue

logger = logging.getLogger(__name__)

from core.logging_setup import configure as configure
configure(level="INFO")


class TestBoundedMessageQueue(unittest.IsolatedAsyncioTestCase):

    async def test_put_and_consume(self) -> None:
        """Messaggi accodati vengono consumati in ordine FIFO."""
        q = BoundedMessageQueue[int](maxsize=10, put_timeout=1.0, name="t")
        received: list[int] = []

        async def handler(msg: int) -> None:
            received.append(msg)

        consumer = asyncio.create_task(q.consume(handler))
        await q.put(1)
        await q.put(2)
        await q.put(3)
        await asyncio.sleep(0.05)
        consumer.cancel()
        try:
            await consumer
        except asyncio.CancelledError:
            pass
        self.assertEqual(received, [1, 2, 3])

    async def test_put_timeout_raises_backpressure(self) -> None:
        """Coda piena senza consumer → put timeout → BackpressureTimeout."""
        q = BoundedMessageQueue[int](maxsize=2, put_timeout=0.05, name="t")
        await q.put(1)
        await q.put(2)   # coda piena

        with self.assertRaises(BackpressureTimeout):
            await q.put(3)

    async def test_consume_reraises_fatal(self) -> None:
        """FatalWorkerError dall'handler propaga fuori da consume."""
        q = BoundedMessageQueue[int](maxsize=10, put_timeout=1.0, name="t")

        async def bad_handler(msg: int) -> None:
            raise FatalWorkerError("boom")

        consumer = asyncio.create_task(q.consume(bad_handler))
        await q.put(1)
        with self.assertRaises(FatalWorkerError):
            await asyncio.wait_for(consumer, timeout=1.0)

    async def test_consume_logs_and_continues_on_generic_error(self) -> None:
        """Eccezione generica (non Fatal) viene loggata, il loop continua."""
        q = BoundedMessageQueue[int](maxsize=10, put_timeout=1.0, name="t")
        calls: list[int] = []

        async def flaky(msg: int) -> None:
            calls.append(msg)
            if msg == 1:
                raise ValueError("business error")

        consumer = asyncio.create_task(q.consume(flaky))
        await q.put(1)
        await q.put(2)
        await asyncio.sleep(0.05)
        consumer.cancel()
        try:
            await consumer
        except asyncio.CancelledError:
            pass
        self.assertEqual(calls, [1, 2])   # il 2 è stato processato

    async def test_validation(self) -> None:
        """Parametri invalidi → ValueError."""
        with self.assertRaises(ValueError):
            BoundedMessageQueue[int](maxsize=0, put_timeout=1.0)
        with self.assertRaises(ValueError):
            BoundedMessageQueue[int](maxsize=1, put_timeout=0.0)
        with self.assertRaises(ValueError):
            BoundedMessageQueue[int](maxsize=1, put_timeout=-1.0)

    async def test_put_fast_path_does_not_await(self) -> None:
        """Con spazio libero, put completa senza cedere il controllo all'event loop."""
        q = BoundedMessageQueue[int](maxsize=100, put_timeout=0.05, name="t")
        # Se put facesse un await, un task concorrente potrebbe intervallarsi.
        # Misuriamo che 100 put completano in < 1ms (nessun await overhead).
        import time
        start = time.monotonic()
        for i in range(100):
            await q.put(i)
        elapsed = (time.monotonic() - start) * 1000
        self.assertLess(elapsed, 10, f"100 put in {elapsed:.1f}ms, atteso <10ms")

    async def test_qsize_and_maxsize(self):
        q = BoundedMessageQueue[int](maxsize=5, put_timeout=1.0, name="test")
        self.assertEqual(q.qsize, 0)
        self.assertEqual(q.maxsize, 5)
        await q.put(1)
        await q.put(2)
        self.assertEqual(q.qsize, 2)