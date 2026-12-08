# tests/unit/test_rate_limiter.py
import asyncio
import random
import logging
import time
import unittest
from unittest.mock import AsyncMock, MagicMock
from typing import TypeVar

import redis

from core.rate_limiter import (
    LocalFixedWindow,
    LocalSlidingWindow,
    LocalTokenBucket,
    SlidingWindowManager,
    TokenBucketManager,
    RedisSlidingWindow,
    RedisTokenBucket,
    ResilientRateLimiter,
    _LocalSlidingWindowManagerFallback,
    _LocalTokenBucketManagerFallback,
    build_resilient_sliding_window_manager, 
    build_resilient_sliding_window,
    build_resilient_token_bucket,
    build_resilient_token_bucket_manager,
    _as_float,
    _as_int,
    _validate_scaling,
    _as_str,
    _scaled_capacity,
    _scaled_rate,
    _with_jitter
)

logger = logging.getLogger(__name__)

T = TypeVar("T")

def _as(proto: object, cls: type[T]) -> T:
    """Narrow con assert: se proto non è cls, fallisce subito con messaggio chiaro."""
    assert isinstance(proto, cls), f"expected {cls.__name__}, got {type(proto).__name__}"
    return proto

def _fake_redis_sliding_window(remaining: int = 9) -> MagicMock:
    """Mock per RedisSlidingWindow: wrapper di SlidingWindowManager (formato multi-key)."""
    async def _fake_lua(*args, **kwargs):
        keys = kwargs.get("keys", [])
        flat: list = []
        for k in keys:
            flat.append(k)
            flat.append(remaining)
        return (1, flat)

    fake = MagicMock()
    fake.register_script = MagicMock(return_value=AsyncMock(side_effect=_fake_lua))
    return fake


def _fake_redis_manager(remaining: int = 9) -> MagicMock:
    """
    Mock per SlidingWindowManager: emula il ritorno {1, [key1, remaining1, key2, remaining2, ...]}
    dello script Lua multi-chiave.
    """
    async def _fake_lua(*args, **kwargs):
        keys = kwargs.get("keys", [])
        flat: list = []
        for k in keys:
            flat.append(k)
            flat.append(remaining)
        return (1, flat)

    fake = MagicMock()
    fake.register_script = MagicMock(return_value=AsyncMock(side_effect=_fake_lua))
    return fake

class _FakeLimiter:
    def __init__(self, name: str,
                 fail_with: Exception | None = None,
                 ping_fail_with: Exception | None = None):
        self.name = name
        self.calls: list[tuple] = []
        self.ping_calls: int = 0
        self.fail_with = fail_with
        self.ping_fail_with = ping_fail_with

    async def acquire(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        await asyncio.sleep(0)                      # ← cede il controllo
        logger.debug("[FakeLimiter:%s] acquire(args=%s, kwargs=%s)", self.name, args, kwargs)
        if self.fail_with is not None:
            raise self.fail_with
        return "ok"

    async def ping(self) -> None:
        self.ping_calls += 1
        await asyncio.sleep(0)                      # ← cede il controllo
        if self.ping_fail_with is not None:
            raise self.ping_fail_with

    async def peek(self): ...

# =============================================================================
# LocalFixedWindow
# =============================================================================

class TestLocalFixedWindow(unittest.IsolatedAsyncioTestCase):

    async def test_limit_and_reset(self) -> None:
        logger.info("[FixedWindow] Verifica esaurimento token e lazy reset")
        throttle = LocalFixedWindow(capacity=5, window_sec=0.2, name="t")

        logger.info("[FixedWindow] Richiedo 3 token su 5 → atteso True")
        self.assertTrue(await throttle.check_and_acquire(3))

        logger.info("[FixedWindow] Richiedo altri 3 (sfora) → atteso False")
        self.assertFalse(await throttle.check_and_acquire(3))

        logger.info("[FixedWindow] Richiedo 2 (arrivo a 5) → atteso True")
        self.assertTrue(await throttle.check_and_acquire(2))

        logger.info("[FixedWindow] Richiedo 1 (saturo) → atteso False")
        self.assertFalse(await throttle.check_and_acquire(1))

        logger.info("[FixedWindow] Attendo 0.25s per scadenza finestra")
        await asyncio.sleep(0.25)

        logger.info("[FixedWindow] Richiedo 5 post-reset → atteso True")
        self.assertTrue(await throttle.check_and_acquire(5))

        logger.info("[FixedWindow] Richiedo 1 (saturo di nuovo) → atteso False")
        self.assertFalse(await throttle.check_and_acquire(1))

    async def test_concurrent_acquire_is_atomic(self) -> None:
        logger.info("[FixedWindow] 20 richieste concorrenti, capacity 10 → esattamente 10 granted")
        throttle = LocalFixedWindow(capacity=10, window_sec=1.0, name="t")
        results = await asyncio.gather(*[throttle.check_and_acquire(1) for _ in range(20)])
        granted = sum(results)
        logger.info("[FixedWindow] Granted: %d/20", granted)
        self.assertEqual(granted, 10)


# =============================================================================
# LocalSlidingWindow
# =============================================================================

class TestLocalSlidingWindow(unittest.IsolatedAsyncioTestCase):

    async def test_burst_within_capacity_is_immediate(self) -> None:
        logger.info("[SlidingWindow] Burst di 3 su capacity 3 → nessuna attesa")
        throttle = LocalSlidingWindow(capacity=3, window_sec=0.2, name="t")
        start = time.monotonic()
        for i in range(3):
            await throttle.acquire()
            logger.debug("[SlidingWindow] Token %d acquisito a %.4fs", i + 1, time.monotonic() - start)
        elapsed = time.monotonic() - start
        logger.info("[SlidingWindow] Burst completato in %.4fs", elapsed)
        self.assertLess(elapsed, 0.05)

    async def test_acquire_beyond_capacity_blocks(self) -> None:
        logger.info("[SlidingWindow] Capacity 2, window 0.3s → il terzo acquire attende ~0.3s")
        throttle = LocalSlidingWindow(capacity=2, window_sec=0.3, name="t")
        await throttle.acquire()
        await throttle.acquire()
        logger.debug("[SlidingWindow] Burst esaurito, il prossimo acquire deve bloccare")

        start = time.monotonic()
        await throttle.acquire()
        elapsed = time.monotonic() - start
        logger.info("[SlidingWindow] Attesa misurata: %.4fs", elapsed)
        self.assertGreaterEqual(elapsed, 0.25)
        self.assertLess(elapsed, 0.45)

    async def test_concurrent_acquire_serializes(self) -> None:
        logger.info("[SlidingWindow] 10 acquire concorrenti, capacity 5, window 0.1s")
        throttle = LocalSlidingWindow(capacity=5, window_sec=0.1, name="t")
        start = time.monotonic()
        await asyncio.gather(*[throttle.acquire() for _ in range(10)])
        elapsed = time.monotonic() - start
        logger.info("[SlidingWindow] Tutti completati in %.4fs (atteso >= 0.1s)", elapsed)
        self.assertGreaterEqual(elapsed, 0.1)

    async def test_acquire_multi_request(self) -> None:
        """acquire(requested=3) consuma 3 slot in un colpo."""
        w = LocalSlidingWindow(capacity=5, window_sec=0.2, name="t")
        await w.acquire(requested=3)
        self.assertEqual(len(w._timestamps), 3)

    async def test_acquire_requested_above_capacity_raises(self) -> None:
        """requested > capacity → ValueError, non loop infinito."""
        w = LocalSlidingWindow(capacity=5, window_sec=1.0, name="t")
        with self.assertRaises(ValueError):
            await asyncio.wait_for(w.acquire(requested=10), timeout=0.5)

    async def test_locked_returns_same_lock(self) -> None:
        """locked() ritorna sempre la stessa istanza di asyncio.Lock."""
        w = LocalSlidingWindow(capacity=5, window_sec=1.0, name="t")
        self.assertIs(w.locked(), w.locked())
        self.assertIsInstance(w.locked(), asyncio.Lock)

    async def test_check_and_commit_under_lock_split(self) -> None:
        """dry-run poi commit: check non consuma, commit sì."""
        w = LocalSlidingWindow(capacity=3, window_sec=1.0, name="t")
        async with w.locked():
            now = time.monotonic()
            ok, wait = w._check_under_lock(now, 2)
            self.assertTrue(ok)
            self.assertEqual(len(w._timestamps), 0)   # check non consuma
            w._commit_under_lock(now, 2)
            self.assertEqual(len(w._timestamps), 2)   # commit consuma



# =============================================================================
# LocalTokenBucket
# =============================================================================

class TestLocalTokenBucket(unittest.IsolatedAsyncioTestCase):

    async def test_burst_within_capacity_is_immediate(self) -> None:
        logger.info("[LocalTokenBucket] Burst di 5 su capacity 5 → nessuna attesa")
        bucket = LocalTokenBucket(rate=100.0, capacity=5, name="t")
        start = time.monotonic()
        for _ in range(5):
            await bucket.acquire()
        elapsed = time.monotonic() - start
        logger.info("[LocalTokenBucket] Burst completato in %.4fs", elapsed)
        self.assertLess(elapsed, 0.05)

    async def test_acquire_beyond_capacity_blocks(self) -> None:
        logger.info("[LocalTokenBucket] rate 50/s, capacity 1 → secondo acquire ~20ms")
        bucket = LocalTokenBucket(rate=50.0, capacity=1, name="t")
        await bucket.acquire()
        start = time.monotonic()
        await bucket.acquire()
        elapsed = time.monotonic() - start
        logger.info("[LocalTokenBucket] Attesa misurata: %.4fs", elapsed)
        self.assertGreaterEqual(elapsed, 0.015)
        self.assertLess(elapsed, 0.10)

    async def test_requested_zero_is_noop(self) -> None:
        logger.info("[LocalTokenBucket] acquire(requested=0) → no-op, nessun lock")
        bucket = LocalTokenBucket(rate=10.0, capacity=5, name="t")
        start = time.monotonic()
        await bucket.acquire(requested=0)
        elapsed = time.monotonic() - start
        logger.info("[LocalTokenBucket] No-op completato in %.5fs", elapsed)
        self.assertLess(elapsed, 0.01)

    async def test_requested_above_capacity_raises(self) -> None:
        logger.info("[LocalTokenBucket] requested=6 > capacity=5 → ValueError")
        bucket = LocalTokenBucket(rate=10.0, capacity=5, name="t")
        with self.assertRaises(ValueError):
            await bucket.acquire(requested=6)
        logger.info("[LocalTokenBucket] ValueError correttamente sollevata")

    async def test_negative_requested_raises(self) -> None:
        logger.info("[LocalTokenBucket] requested negativo → ValueError")
        bucket = LocalTokenBucket(rate=10.0, capacity=5, name="t")
        with self.assertRaises(ValueError):
            await bucket.acquire(requested=-1)

    async def test_invalid_constructor_args(self) -> None:
        logger.info("[LocalTokenBucket] rate=0 → ValueError")
        with self.assertRaises(ValueError):
            LocalTokenBucket(rate=0.0, capacity=5)
        logger.info("[LocalTokenBucket] capacity=0 → ValueError")
        with self.assertRaises(ValueError):
            LocalTokenBucket(rate=10.0, capacity=0)

    async def test_concurrent_acquire_no_lock_sleep(self) -> None:
        logger.info("[LocalTokenBucket] 10 acquire concorrenti, rate 100/s, capacity 5")
        bucket = LocalTokenBucket(rate=100.0, capacity=5, name="t")
        start = time.monotonic()
        await asyncio.gather(*[bucket.acquire() for _ in range(10)])
        elapsed = time.monotonic() - start
        # 5 attese da 10ms ≈ 50ms. Con sleep-dentro-lock sarebbe ~N * 50ms.
        logger.info(
            "[LocalTokenBucket] Completato in %.4fs (atteso ~0.05s; se fosse "
            "sleep-dentro-lock sarebbe molto di più)", elapsed,
        )
        self.assertGreaterEqual(elapsed, 0.04)
        self.assertLess(elapsed, 0.15)

    async def test_acquire_multi_request(self) -> None:
        """acquire(requested=3) consuma 3 token."""
        b = LocalTokenBucket(rate=10.0, capacity=10, name="t")
        await b.acquire(requested=3)
        self.assertAlmostEqual(b._tokens, 7.0, places=2)

    async def test_locked_returns_same_lock(self) -> None:
        """locked() ritorna sempre la stessa istanza di asyncio.Lock."""
        b = LocalTokenBucket(rate=10.0, capacity=5, name="t")
        self.assertIs(b.locked(), b.locked())
        self.assertIsInstance(b.locked(), asyncio.Lock)

    async def test_check_and_commit_under_lock_split(self) -> None:
        """dry-run con refill idempotente, poi commit."""
        b = LocalTokenBucket(rate=100.0, capacity=5, name="t")
        async with b.locked():
            now = time.monotonic()
            ok, _ = b._check_under_lock(now, 3)
            self.assertTrue(ok)
            self.assertAlmostEqual(b._tokens, 5.0, places=1)  # check non consuma
            b._commit_under_lock(3)
            self.assertAlmostEqual(b._tokens, 2.0, places=1)  # commit consuma


# =============================================================================
# Validazione argomenti (mock Redis, nessun I/O)
# =============================================================================

class TestRedisSlidingWindowArgs(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self) -> None:
        self.redis = _fake_redis_sliding_window()

    async def test_requested_above_limit_raises(self) -> None:
        logger.info("[RedisSlidingWindowArgs] requested=10 > limit=5 → ValueError")
        limiter = RedisSlidingWindow(self.redis, key="k", limit=5, window_ms=1000)
        with self.assertRaises(ValueError):
            await limiter.acquire(requested=10)

    async def test_requested_equal_to_limit_is_allowed(self) -> None:
        logger.info("[RedisSlidingWindowArgs] requested=limit=5 → consentito")
        limiter = RedisSlidingWindow(self.redis, key="k", limit=5, window_ms=1000)
        await limiter.acquire(requested=5)
        logger.info("[RedisSlidingWindowArgs] Nessuna eccezione: ok")


class TestSlidingWindowManagerArgs(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self) -> None:
        self.redis = _fake_redis_manager()

    async def test_unregistered_bucket_raises_keyerror(self) -> None:
        logger.info("[ManagerArgs] acquire su bucket non registrato → KeyError")
        manager = SlidingWindowManager(self.redis, exchange="test")
        with self.assertRaises(KeyError):
            await manager.acquire("unknown")

    async def test_key_naming_uses_hash_tag(self) -> None:
        logger.info("[ManagerArgs] La chiave deve contenere {exchange} per Redis Cluster")
        manager = SlidingWindowManager(self.redis, exchange="bitget")
        manager.add_limiter("candles", limit=10, window_ms=1000)

        await manager.acquire("candles")
        _, kwargs = self.redis.register_script.return_value.call_args
        logger.info("[ManagerArgs] Chiave generata: %s", kwargs["keys"])
        self.assertIn("{bitget}:rate_limit:candles", kwargs["keys"])


# =============================================================================
# ResilientRateLimiter (routing + cooldown)
# =============================================================================

class TestResilientRateLimiter(unittest.IsolatedAsyncioTestCase):

    async def test_happy_path_uses_primary(self) -> None:
        logger.info("[Resilient] Path normale: usa il primary, fallback non toccato")
        primary, fallback = _FakeLimiter("primary"), _FakeLimiter("fallback")
        wrapper = ResilientRateLimiter(primary, fallback, cooldown_sec=5.0)

        result = await wrapper.acquire(requested=1)
        logger.info("[Resilient] Result=%s, primary.calls=%d, fallback.calls=%d",
                    result, len(primary.calls), len(fallback.calls))

        self.assertEqual(result, "ok")
        self.assertEqual(len(primary.calls), 1)
        self.assertEqual(len(fallback.calls), 0)

    async def test_redis_error_switches_to_fallback(self) -> None:
        logger.info("[Resilient] Primary solleva RedisError → deve degradare sul fallback")
        primary = _FakeLimiter("primary", fail_with=redis.RedisError("boom"))
        fallback = _FakeLimiter("fallback")
        wrapper = ResilientRateLimiter(primary, fallback, cooldown_sec=5.0)

        result = await wrapper.acquire(requested=1)
        logger.info("[Resilient] Result=%s, primary.calls=%d, fallback.calls=%d",
                    result, len(primary.calls), len(fallback.calls))

        self.assertEqual(result, "ok")
        self.assertEqual(len(primary.calls), 1)
        self.assertEqual(len(fallback.calls), 1)

    async def test_during_cooldown_primary_is_not_called(self) -> None:
        logger.info("[Resilient] Dopo un fail, durante cooldown il primary non deve essere chiamato")
        primary = _FakeLimiter("primary", fail_with=redis.RedisError("boom"))
        fallback = _FakeLimiter("fallback")
        wrapper = ResilientRateLimiter(primary, fallback, cooldown_sec=0.2)

        logger.info("[Resilient] Chiamata 1: apre il circuito")
        await wrapper.acquire()
        logger.info("[Resilient] Chiamata 2: dentro il cooldown (0.2s)")
        await wrapper.acquire()
        logger.info("[Resilient] Chiamata 3: ancora dentro il cooldown")
        await wrapper.acquire()

        logger.info("[Resilient] primary.calls=%d (atteso 1), fallback.calls=%d (atteso 3)",
                    len(primary.calls), len(fallback.calls))
        self.assertEqual(len(primary.calls), 1)
        self.assertEqual(len(fallback.calls), 3)

    async def test_circuit_reopens_after_cooldown_and_closes_on_success(self) -> None:
        logger.info("[Resilient] Ciclo completo: fail → cooldown → retry → recovery")
        primary = _FakeLimiter("primary", fail_with=redis.RedisError("boom"))
        fallback = _FakeLimiter("fallback")
        wrapper = ResilientRateLimiter(primary, fallback, cooldown_sec=0.05)

        logger.info("[Resilient] Chiamata 1: fallisce, apre il circuito")
        await wrapper.acquire()
        logger.info("[Resilient] Attendo 0.06s (> cooldown 0.05s)")
        await asyncio.sleep(0.06)
        primary.fail_with = None
        logger.info("[Resilient] Chiamata 2: primary sano, deve chiudere il circuito")
        await wrapper.acquire()

        logger.info("[Resilient] primary.calls=%d (atteso 2), fallback.calls=%d (atteso 1)",
                    len(primary.calls), len(fallback.calls))
        self.assertEqual(len(primary.calls), 2)
        self.assertEqual(len(fallback.calls), 1)

    async def test_cooldown_negative_raises(self) -> None:
        logger.info("[Resilient] cooldown_sec negativo → ValueError in costruzione")
        with self.assertRaises(ValueError):
            ResilientRateLimiter(_FakeLimiter("p"), _FakeLimiter("f"), cooldown_sec=-1.0)

    async def test_args_and_kwargs_are_forwarded(self) -> None:
        logger.info("[Resilient] Gli argomenti devono essere inoltrati identici")
        primary, fallback = _FakeLimiter("primary"), _FakeLimiter("fallback")
        wrapper = ResilientRateLimiter(primary, fallback)

        await wrapper.acquire("a", "b", requested=3)
        args, kwargs = primary.calls[0]
        logger.info("[Resilient] Ricevuti dal primary: args=%s kwargs=%s", args, kwargs)

        self.assertEqual(args, ("a", "b"))
        self.assertEqual(kwargs, {"requested": 3})


# =============================================================================
# Fallback manager (composizione locale)
# =============================================================================

class TestLocalManagerFallback(unittest.IsolatedAsyncioTestCase):

    async def test_unknown_bucket_raises(self) -> None:
        """Bucket sconosciuto → KeyError."""
        fb = _LocalSlidingWindowManagerFallback(
            buckets={"a": (10, 1000)},)
        with self.assertRaises(KeyError):
            await fb.acquire("missing")

    async def test_atomic_success_returns_remaining(self) -> None:
        """Tutti i bucket hanno capacità → tutti consumati, remaining effettivo."""
        fb = _LocalSlidingWindowManagerFallback(
            buckets={"a": (10, 1000), "b": (5, 1000)},
            )
        result = await fb.acquire("a", "b")
        # capacity = limit (no scaling). Dopo 1 acquire: 9 e 4.
        self.assertEqual(result, {"a": 9, "b": 4})
        self.assertEqual(len(fb._local["a"]._timestamps), 1)
        self.assertEqual(len(fb._local["b"]._timestamps), 1)

    async def test_atomic_partial_failure_no_consumption(self) -> None:
        """Un bucket saturo → NESSUN consumo sugli altri (ADR-0009)."""
        fb = _LocalSlidingWindowManagerFallback(
            buckets={"a": (2, 1000), "b": (10, 1000)},
            )
        # Saturare 'a' (capacity=2)
        await fb.acquire("a")
        await fb.acquire("a")
        self.assertEqual(len(fb._local["a"]._timestamps), 2)
        self.assertEqual(len(fb._local["b"]._timestamps), 0)

        # Chiedere (a, b): deve bloccarsi senza consumare 'b'
        task = asyncio.create_task(fb.acquire("a", "b"))
        await asyncio.sleep(0.1)
        self.assertEqual(
            len(fb._local["b"]._timestamps), 0,
            "'b' è stato consumato nonostante 'a' fosse saturo!",
        )
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def test_requested_above_bucket_capacity_raises(self) -> None:
        """requested > capacity locale di un bucket → ValueError."""
        fb = _LocalSlidingWindowManagerFallback(
            buckets={"a": (2, 1000)},
        )
        with self.assertRaises(ValueError):
            await fb.acquire("a", requested=10)

    async def test_no_deadlock_with_overlapping_sets(self) -> None:
        """Due chiamate con set {a,b} e {b,c} non deadlockano (ordine alfabetico)."""
        fb = _LocalSlidingWindowManagerFallback(
            buckets={"a": (10, 1000), "b": (10, 1000), "c": (10, 1000)},
        )
        await asyncio.wait_for(
            asyncio.gather(fb.acquire("a", "b"), fb.acquire("b", "c")),
            timeout=1.0,
        )

    async def test_capacity_is_direct(self) -> None:
        """capacity locale = limit (no scaling nel fallback)."""
        fb = _LocalSlidingWindowManagerFallback(buckets={"a": (2, 100)})
        await fb.acquire("a")
        await fb.acquire("a")
        # capacity=2, due acquire già consumati, il terzo attende ~0.1s (window)
        start = time.monotonic()
        await fb.acquire("a")
        self.assertGreaterEqual(time.monotonic() - start, 0.05)


class TestLocalTokenBucketManagerFallback(unittest.IsolatedAsyncioTestCase):

    async def test_unknown_bucket_raises(self) -> None:
        """Bucket sconosciuto → KeyError."""
        fb = _LocalTokenBucketManagerFallback(
            buckets={"a": (10.0, 5)},
        )
        with self.assertRaises(KeyError):
            await fb.acquire("missing")

    async def test_atomic_success_returns_remaining(self) -> None:
        """Tutti i bucket consumati, remaining effettivo."""
        fb = _LocalTokenBucketManagerFallback(
            buckets={"a": (100.0, 5), "b": (100.0, 5)},
        )
        result = await fb.acquire("a", "b", requested=1)
        self.assertAlmostEqual(result["a"], 4.0, places=1)
        self.assertAlmostEqual(result["b"], 4.0, places=1)

    async def test_atomic_partial_failure_no_consumption(self) -> None:
        """Un bucket esaurito → NESSUN consumo sugli altri (ADR-0009).
    
        Rallentiamo il refill di 'a' (rate=1.0) così che il breve sleep del test
        non gli permetta di rigenerare un token: vogliamo osservare il primo
        tentativo, non un retry riuscito.
        """
        fb = _LocalTokenBucketManagerFallback(
            buckets={"a": (1.0, 2), "b": (100.0, 100)},
        )
        # Esaurire 'a' (capacity=2)
        await fb.acquire("a")
        await fb.acquire("a")
    
        task = asyncio.create_task(fb.acquire("a", "b"))
        await asyncio.sleep(0.1)
        self.assertAlmostEqual(
            fb._local["b"]._tokens, 100.0, places=1,
            msg="'b' è stato consumato nonostante 'a' fosse esaurito!",
        )
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_requested_above_bucket_capacity_raises(self) -> None:
        """requested > capacity locale di un bucket → ValueError."""
        fb = _LocalTokenBucketManagerFallback(
            buckets={"a": (10.0, 2)},
        )
        with self.assertRaises(ValueError):
            await fb.acquire("a", requested=10)

    async def test_no_deadlock_with_overlapping_sets(self) -> None:
        """Due chiamate con set {a,b} e {b,c} non deadlockano."""
        fb = _LocalTokenBucketManagerFallback(
            buckets={"a": (10.0, 10), "b": (10.0, 10), "c": (10.0, 10)},
        )
        await asyncio.wait_for(
            asyncio.gather(fb.acquire("a", "b"), fb.acquire("b", "c")),
            timeout=1.0,
        )

# =============================================================================
# Factory functions
# =============================================================================

class TestFactories(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self) -> None:
        # Le factory costruiscono sia manager sia sliding window: serve un fake
        # che sappia rispondere a entrambi i formati.
        # Il modo più semplice è un fake che decide in base al numero di chiavi.
        async def _fake_lua(*args, **kwargs):
            keys = kwargs.get("keys", [])
            flat: list = []
            for k in keys:
                flat.append(k)
                flat.append(9)            # SlidingWindowManager
            return (1, flat)

        fake = MagicMock()
        fake.register_script = MagicMock(return_value=AsyncMock(side_effect=_fake_lua))
        self.redis = fake

    async def test_build_resilient_token_bucket(self) -> None:
        logger.info("[Factory:token_bucket] rate=20, capacity=10, workers=2, safety=0.5")
        wrapper = build_resilient_token_bucket(
            self.redis, key="k", rate=20.0, capacity=10,
            expected_workers=2, safety_factor=0.5, cooldown_sec=3.0,
        )
        wrapper.primary = _as(wrapper.primary, RedisTokenBucket)
        wrapper.fallback = _as(wrapper.fallback, LocalTokenBucket)
        logger.info("[Factory:token_bucket] fallback.rate=%.2f (atteso 5.0)", wrapper.fallback.rate)
        logger.info("[Factory:token_bucket] fallback.capacity=%d (atteso 2)", wrapper.fallback.capacity)

        self.assertIsInstance(wrapper, ResilientRateLimiter)
        self.assertIsInstance(wrapper.primary, RedisTokenBucket)
        self.assertIsInstance(wrapper.fallback, LocalTokenBucket)
        self.assertAlmostEqual(wrapper.fallback.rate, 5.0)
        self.assertEqual(wrapper.fallback.capacity, 2)
        self.assertEqual(wrapper.cooldown_sec, 3.0)

    async def test_build_resilient_sliding_window(self) -> None:
        logger.info("[Factory:sliding_window] limit=10, workers=1, safety=0.8")
        wrapper = build_resilient_sliding_window(
            self.redis, key="k", limit=10, window_ms=1000,
            expected_workers=1, safety_factor=0.8,
        )
        wrapper.primary = _as(wrapper.primary, RedisSlidingWindow)
        wrapper.fallback = _as(wrapper.fallback, LocalSlidingWindow)
        logger.info("[Factory:sliding_window] fallback.capacity=%d (atteso 8)", wrapper.fallback.capacity)
        self.assertIsInstance(wrapper.fallback, LocalSlidingWindow)
        self.assertEqual(wrapper.fallback.capacity, 8)

    async def test_build_resilient_sliding_window_manager(self) -> None:
        logger.info("[Factory:manager] buckets={candles: (10,1000), time: (5,1000)}")
        wrapper = build_resilient_sliding_window_manager(
            self.redis, exchange="bitget",
            buckets={"candles": (10, 1000), "time": (5, 1000)},
            expected_workers=1, safety_factor=0.8,
        )
        wrapper.primary = _as(wrapper.primary, SlidingWindowManager)
        wrapper.fallback = _as(wrapper.fallback, _LocalSlidingWindowManagerFallback)
        logger.info("[Factory:manager] primary buckets: %s", list(wrapper.primary.buckets))
        self.assertIsInstance(wrapper.primary, SlidingWindowManager)
        self.assertIsInstance(wrapper.fallback, _LocalSlidingWindowManagerFallback)
        self.assertIn("candles", wrapper.primary.buckets)
        self.assertIn("time", wrapper.primary.buckets)

    async def test_build_resilient_token_bucket_manager(self) -> None:
        logger.info("[Factory:tb_manager] buckets={global: (50,50), candles: (10,10)}")
        wrapper = build_resilient_token_bucket_manager(
            self.redis, exchange="bitget",
            buckets={"global": (50.0, 50), "candles": (10.0, 10)},
            expected_workers=1, safety_factor=0.8,
        )
        wrapper.primary = _as(wrapper.primary, TokenBucketManager)
        wrapper.fallback = _as(wrapper.fallback, _LocalTokenBucketManagerFallback)
        logger.info("[Factory:tb_manager] primary buckets: %s", list(wrapper.primary.buckets))
        self.assertIsInstance(wrapper.fallback, _LocalTokenBucketManagerFallback)
        self.assertIn("global", wrapper.primary.buckets)
        self.assertIn("candles", wrapper.primary.buckets)

    async def test_factory_minimum_capacity_is_one(self) -> None:
        logger.info("[Factory:min_capacity] capacity=1, workers=100 → fallback.capacity deve essere 1")
        wrapper = build_resilient_token_bucket(
            self.redis, key="k", rate=1.0, capacity=1,
            expected_workers=100, safety_factor=0.8,
        )
        wrapper.primary = _as(wrapper.primary, RedisTokenBucket)
        wrapper.fallback = _as(wrapper.fallback, LocalTokenBucket)
        logger.info("[Factory:min_capacity] fallback.capacity=%d", wrapper.fallback.capacity)
        self.assertEqual(wrapper.fallback.capacity, 1)


class TestResilientHalfOpen(unittest.IsolatedAsyncioTestCase):

    async def test_half_open_one_probe_only(self) -> None:
        """10 acquire concorrenti in half-open: una sola sonda fa ping, le altre fallback."""
        primary = _FakeLimiter("primary", fail_with=redis.RedisError("boom"))
        fallback = _FakeLimiter("fallback")
        wrapper = ResilientRateLimiter(primary, fallback, cooldown_sec=0.05)

        # Apri il circuito
        await wrapper.acquire()
        self.assertEqual(len(primary.calls), 1)
        self.assertEqual(len(fallback.calls), 1)

        await asyncio.sleep(0.06)  # cooldown scaduto

        # Primary ora sano: ping OK, acquire OK
        primary.fail_with = None

        # 10 acquire concorrenti: 1 sonda, 9 fallback
        await asyncio.gather(*[wrapper.acquire() for _ in range(10)])

        # Solo la sonda ha chiamato ping
        self.assertEqual(primary.ping_calls, 1)
        # primary.calls: 1 (pre-cooldown) + 1 (dalla sonda) = 2
        self.assertEqual(len(primary.calls), 2)
        # fallback.calls: 1 (pre-cooldown) + 9 (le altre) = 10
        self.assertEqual(len(fallback.calls), 10)
        # Circuito chiuso
        self.assertEqual(wrapper._degraded_until, 0.0)

    async def test_half_open_ping_fails_keeps_circuit_open(self) -> None:
        """Se la sonda fallisce ping, il circuito resta aperto."""
        primary = _FakeLimiter(
            "primary",
            fail_with=redis.RedisError("acquire-boom"),
            ping_fail_with=redis.RedisError("ping-boom"),
        )
        fallback = _FakeLimiter("fallback")
        wrapper = ResilientRateLimiter(primary, fallback, cooldown_sec=0.05)

        await wrapper.acquire()   # apre
        await asyncio.sleep(0.06)

        # Half-open: la sonda fallisce ping → fallback, circuito ancora aperto
        await wrapper.acquire()

        self.assertEqual(primary.ping_calls, 1)
        self.assertEqual(len(primary.calls), 1)      # solo pre-cooldown
        self.assertEqual(len(fallback.calls), 2)     # pre-cooldown + half-open
        self.assertGreater(wrapper._degraded_until, 0.0)

    async def test_half_open_ping_succeeds_closes_circuit(self) -> None:
        """Ping OK → circuito chiuso → acquire successivo va su primary senza ping."""
        primary = _FakeLimiter("primary", fail_with=redis.RedisError("boom"))
        fallback = _FakeLimiter("fallback")
        wrapper = ResilientRateLimiter(primary, fallback, cooldown_sec=0.05)

        await wrapper.acquire()   # apre
        await asyncio.sleep(0.06)

        primary.fail_with = None
        await wrapper.acquire()   # half-open: ping + acquire

        self.assertEqual(wrapper._degraded_until, 0.0)
        self.assertEqual(primary.ping_calls, 1)

        # Terza chiamata: circuito chiuso, no ping
        await wrapper.acquire()
        self.assertEqual(primary.ping_calls, 1)          # invariato
        self.assertEqual(len(primary.calls), 3)          # pre + sonda + post
        self.assertEqual(len(fallback.calls), 1)         # solo pre-cooldown

    async def test_probing_reset_after_ping_failure(self) -> None:
        """Anche se ping fallisce, _probing deve tornare False (finally)."""
        primary = _FakeLimiter(
            "primary",
            fail_with=redis.RedisError("boom"),
            ping_fail_with=redis.RedisError("ping-boom"),
        )
        fallback = _FakeLimiter("fallback")
        wrapper = ResilientRateLimiter(primary, fallback, cooldown_sec=0.05)

        await wrapper.acquire()
        await asyncio.sleep(0.06)
        await wrapper.acquire()   # sonda, ping fallisce

        # Dopo il ping fallito, _probing deve essere False
        self.assertFalse(wrapper._probing)

    async def test_probing_reset_after_ping_success(self) -> None:
        """Dopo ping OK, _probing deve essere False già prima dell'acquire su primary."""
        primary = _FakeLimiter("primary", fail_with=redis.RedisError("boom"))
        fallback = _FakeLimiter("fallback")
        wrapper = ResilientRateLimiter(primary, fallback, cooldown_sec=0.05)

        await wrapper.acquire()
        await asyncio.sleep(0.06)
        primary.fail_with = None

        # Osserva _probing durante l'acquire: deve essere False (finally prima dell'acquire)
        original_acquire = primary.acquire
        probing_during_acquire: list[bool] = []

        async def _spy_acquire(*args, **kwargs):
            probing_during_acquire.append(wrapper._probing)
            return await original_acquire(*args, **kwargs)

        primary.acquire = _spy_acquire
        await wrapper.acquire()

        self.assertEqual(probing_during_acquire, [False])


class TestRedisPingPeekDispatch(unittest.IsolatedAsyncioTestCase):

    def _fake_client(self, peek_values: list | None = None) -> MagicMock:
        """Fake con ping e due script registrati separatamente (_lua_script e _peek_script)."""
        fake = MagicMock()
        fake.ping = AsyncMock(return_value=True)

        async def _fake_peek(*args, **kwargs):
            keys = kwargs.get("keys", [])
            flat: list = []
            for k in keys:
                flat.append(k)
                flat.append(peek_values.pop(0) if peek_values else 0)
            return flat

        fake.register_script = MagicMock(return_value=AsyncMock(side_effect=_fake_peek))
        return fake

    async def test_token_bucket_ping_calls_redis_ping(self) -> None:
        fake = self._fake_client()
        bucket = RedisTokenBucket(fake, key="k", rate=1.0, capacity=1)
        await bucket.ping()
        fake.ping.assert_awaited_once()

    async def test_token_bucket_peek_returns_float(self) -> None:
        fake = self._fake_client(peek_values=[2.5])
        bucket = RedisTokenBucket(fake, key="k", rate=1.0, capacity=5)
        result = await bucket.peek()
        self.assertEqual(result, 2.5)

    async def test_sliding_window_ping_calls_redis_ping(self) -> None:
        fake = self._fake_client()
        limiter = RedisSlidingWindow(fake, key="k", limit=5, window_ms=1000)
        await limiter.ping()
        fake.ping.assert_awaited_once()

    async def test_sliding_window_peek_returns_int(self) -> None:
        fake = self._fake_client(peek_values=[3])
        limiter = RedisSlidingWindow(fake, key="k", limit=5, window_ms=1000)
        result = await limiter.peek()
        self.assertEqual(result, 3)

    async def test_manager_peek_atomic_returns_all_buckets(self) -> None:
        fake = self._fake_client(peek_values=[7, 3])
        mgr = SlidingWindowManager(fake, exchange="x")
        mgr.add_limiter("a", limit=10, window_ms=1000)
        mgr.add_limiter("b", limit=5, window_ms=1000)
        result = await mgr.peek("a", "b")
        self.assertEqual(result, {"a": 7, "b": 3})

    async def test_peek_uses_peek_script_not_lua_script(self) -> None:
        fake = MagicMock()
        fake.ping = AsyncMock(return_value=True)
        lua_calls = 0
        peek_calls = 0

        async def _lua(*a, **k):
            nonlocal lua_calls
            lua_calls += 1
            return (1, ["k", 0.0])

        async def _peek(*a, **k):
            nonlocal peek_calls
            peek_calls += 1
            return ["k", 3.0]

        # register_script viene chiamato due volte: prima per _lua_script, poi per _peek_script
        fake.register_script = MagicMock(side_effect=[
            AsyncMock(side_effect=_lua),
            AsyncMock(side_effect=_peek),
        ])

        bucket = RedisTokenBucket(fake, key="k", rate=1.0, capacity=5)
        result = await bucket.peek()
        self.assertEqual(result, 3.0)
        self.assertEqual(peek_calls, 1)
        self.assertEqual(lua_calls, 0)

class TestLocalPeek(unittest.IsolatedAsyncioTestCase):

    async def test_token_bucket_peek_applies_refill(self) -> None:
        """peek deve applicare il refill, non leggere _tokens grezzo."""
        bucket = LocalTokenBucket(rate=100.0, capacity=5, name="t")
        await bucket.acquire()   # consuma 1, _tokens ~ 4
        # _tokens è ~4 ma senza refill; aspetta 50ms → +5 token (cap a 5)
        await asyncio.sleep(0.05)
        peek_value = await bucket.peek()
        self.assertAlmostEqual(peek_value, 5.0, places=1)

    async def test_token_bucket_peek_does_not_mutate(self) -> None:
        bucket = LocalTokenBucket(rate=10.0, capacity=5, name="t")
        before = bucket._tokens
        await bucket.peek()
        self.assertEqual(bucket._tokens, before)

    async def test_sliding_window_peek_ignores_expired(self) -> None:
        w = LocalSlidingWindow(capacity=5, window_sec=0.1, name="t")
        await w.acquire()
        await w.acquire()
        # Entrambi validi: peek = 3
        self.assertEqual(await w.peek(), 3)
        await asyncio.sleep(0.15)
        # Scaduti: peek = 5
        self.assertEqual(await w.peek(), 5)

    async def test_sliding_window_peek_does_not_remove_timestamps(self) -> None:
        w = LocalSlidingWindow(capacity=5, window_sec=0.05, name="t")
        await w.acquire()
        await asyncio.sleep(0.1)
        before = len(w._timestamps)
        await w.peek()
        # peek non deve rimuovere
        self.assertEqual(len(w._timestamps), before)


class TestFactoryValidation(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self) -> None:
        self.redis = _fake_redis_manager()

    async def test_max_requested_weight_raises_at_boot(self) -> None:
        """local_cap < max_requested_weight → ValueError (fail-fast al boot)."""
        with self.assertRaises(ValueError):
            build_resilient_token_bucket(
                self.redis, key="k", rate=10.0, capacity=10,
                expected_workers=10, safety_factor=0.8,   # local_cap = 1
                max_requested_weight=5,
            )

    async def test_max_requested_weight_ok(self) -> None:
        wrapper = build_resilient_token_bucket(
            self.redis, key="k", rate=10.0, capacity=10,
            expected_workers=1, safety_factor=0.8,       # local_cap = 8
            max_requested_weight=5,
        )
        self.assertIsInstance(wrapper, ResilientRateLimiter)

    async def test_jitter_cap_propagated_to_primary(self) -> None:
        wrapper = build_resilient_token_bucket(
            self.redis, key="k", rate=10.0, capacity=10,
            expected_workers=1, jitter_cap_sec=0.007,
        )
        primary = wrapper.primary
        assert isinstance(primary, RedisTokenBucket)
        self.assertEqual(primary._inner._jitter_cap_sec, 0.007)

    async def test_local_jitter_cap_propagated_to_fallback(self) -> None:
        wrapper = build_resilient_token_bucket(
            self.redis, key="k", rate=10.0, capacity=10,
            expected_workers=1, local_jitter_cap_sec=0.001,
        )
        fallback = wrapper.fallback
        assert isinstance(fallback, LocalTokenBucket)
        self.assertEqual(fallback._jitter_cap_sec, 0.001)

    async def test_empty_buckets_raises(self) -> None:
        with self.assertRaises(ValueError):
            build_resilient_sliding_window_manager(
                self.redis, exchange="x", buckets={},
                expected_workers=1,
            )

    async def test_empty_buckets_raises_token_bucket_manager(self) -> None:
        with self.assertRaises(ValueError):
            build_resilient_token_bucket_manager(
                self.redis, exchange="x", buckets={},
                expected_workers=1,
            )

class TestWithJitter(unittest.TestCase):

    def test_cap_dominates(self) -> None:
        random.seed(42)
        for _ in range(100):
            r = _with_jitter(1.0, max_perc=10.0, cap_sec=0.02)
            self.assertGreaterEqual(r, 1.0)
            self.assertLessEqual(r, 1.02)

    def test_proportional_dominates(self) -> None:
        random.seed(42)
        for _ in range(100):
            r = _with_jitter(0.1, max_perc=10.0, cap_sec=0.02)
            self.assertGreaterEqual(r, 0.1)
            self.assertLessEqual(r, 0.11)

    def test_no_concentration_at_cap(self) -> None:
        """Regression: se min è dopo random, gran parte dei campioni collide a base+cap."""
        random.seed(0)
        samples = [_with_jitter(10.0, max_perc=10.0, cap_sec=0.05) for _ in range(1000)]
        # Con uniforme in [10, 10.05], nessun punto ha massa; tolleriamo pochi bordi
        at_cap = sum(1 for s in samples if s > 10.05 - 1e-9)
        self.assertLess(at_cap, 10)

class TestConversions(unittest.TestCase):

    def test_as_str(self) -> None:
        self.assertEqual(_as_str("x"), "x")
        self.assertEqual(_as_str(b"x"), "x")

    def test_as_int(self) -> None:
        self.assertEqual(_as_int(5), 5)
        self.assertEqual(_as_int("5"), 5)
        self.assertEqual(_as_int(b"5"), 5)

    def test_as_float(self) -> None:
        self.assertEqual(_as_float(5), 5.0)
        self.assertEqual(_as_float("5.5"), 5.5)
        self.assertEqual(_as_float(b"5.5"), 5.5)
        self.assertEqual(_as_float(5.5), 5.5)

class TestScaling(unittest.TestCase):

    def test_validate_scaling_ok(self) -> None:
        _validate_scaling(1, 0.8)
        _validate_scaling(4, 1.0)

    def test_validate_scaling_bad_workers(self) -> None:
        with self.assertRaises(ValueError):
            _validate_scaling(0, 0.8)

    def test_validate_scaling_bad_factor(self) -> None:
        for bad in (0.0, -0.1, 1.1):
            with self.assertRaises(ValueError):
                _validate_scaling(1, bad)

    def test_scaled_rate(self) -> None:
        self.assertAlmostEqual(_scaled_rate(20.0, 0.8, 4), 4.0)
        self.assertAlmostEqual(_scaled_rate(10.0, 0.5, 2), 2.5)

    def test_scaled_capacity_floor_one(self) -> None:
        self.assertEqual(_scaled_capacity(1, 0.8, 100), 1)
        self.assertEqual(_scaled_capacity(10, 0.8, 4), 2)
        self.assertEqual(_scaled_capacity(100, 0.8, 1), 80)


class TestManagerEdgeCases(unittest.IsolatedAsyncioTestCase):

    async def test_dedup_names(self) -> None:
        """acquire('a', 'a') consuma una sola volta."""
        fake = _fake_redis_manager(remaining=5)
        mgr = SlidingWindowManager(fake, exchange="x")
        mgr.add_limiter("a", limit=10, window_ms=1000)
        await mgr.acquire("a", "a")
        # Se dedup non funziona, keys=['a','a'] → 2 ZADD. Il fake restituisce
        # flat=[k, v, k, v], quindi result = {"a": 5} solo se dedup.
        _, kwargs = fake.register_script.return_value.call_args
        self.assertEqual(kwargs["keys"], ["{x}:rate_limit:a"])

    async def test_empty_acquire_returns_empty_dict(self) -> None:
        fake = _fake_redis_manager()
        mgr = SlidingWindowManager(fake, exchange="x")
        mgr.add_limiter("a", limit=10, window_ms=1000)
        result = await mgr.acquire()
        self.assertEqual(result, {})
        # Non deve chiamare lo script
        self.assertFalse(fake.register_script.return_value.called)

    async def test_token_bucket_manager_empty_acquire(self) -> None:
        fake = _fake_redis_manager()
        mgr = TokenBucketManager(fake, exchange="x")
        mgr.add_bucket("a", rate=10.0, capacity=10)
        result = await mgr.acquire()
        self.assertEqual(result, {})


class TestLocalFixedWindowPeek(unittest.IsolatedAsyncioTestCase):
    async def test_peek_returns_capacity_when_window_expired(self) -> None:
        w = LocalFixedWindow(capacity=5, window_sec=0.05, name="t")
        await w.check_and_acquire(3)
        await asyncio.sleep(0.1)
        self.assertEqual(await w.peek(), 5)

    async def test_peek_returns_remaining_within_window(self) -> None:
        w = LocalFixedWindow(capacity=5, window_sec=1.0, name="t")
        await w.check_and_acquire(3)
        self.assertEqual(await w.peek(), 2)

    async def test_peek_does_not_mutate(self) -> None:
        w = LocalFixedWindow(capacity=5, window_sec=1.0, name="t")
        await w.check_and_acquire(3)
        before = w._count
        await w.peek()
        self.assertEqual(w._count, before)


class TestLocalManagerFallbackPeek(unittest.IsolatedAsyncioTestCase):
    async def test_sliding_window_fallback_peek(self) -> None:
        fb = _LocalSlidingWindowManagerFallback(buckets={"a": (5, 1000), "b": (3, 1000)})
        await fb.acquire("a")
        state = await fb.peek("a", "b")
        self.assertEqual(state, {"a": 4, "b": 3})

    async def test_sliding_window_fallback_peek_unknown_bucket(self) -> None:
        fb = _LocalSlidingWindowManagerFallback(buckets={"a": (5, 1000)})
        with self.assertRaises(KeyError):
            await fb.peek("missing")

    async def test_token_bucket_fallback_peek(self) -> None:
        fb = _LocalTokenBucketManagerFallback(buckets={"a": (100.0, 5)})
        await fb.acquire("a")
        state = await fb.peek("a")
        self.assertAlmostEqual(state["a"], 4.0, places=1)


class TestRedisEmptyKey(unittest.IsolatedAsyncioTestCase):
    async def test_token_bucket_empty_key_raises(self) -> None:
        with self.assertRaises(ValueError):
            RedisTokenBucket(_fake_redis_manager(), key="", rate=1.0, capacity=1)

    async def test_sliding_window_empty_key_raises(self) -> None:
        with self.assertRaises(ValueError):
            RedisSlidingWindow(_fake_redis_manager(), key="", limit=1, window_ms=1000)


class TestTokenBucketManagerEdgeCases(unittest.IsolatedAsyncioTestCase):
    async def test_dedup_names(self) -> None:
        fake = _fake_redis_manager(remaining=5)
        mgr = TokenBucketManager(fake, exchange="x")
        mgr.add_bucket("a", rate=10.0, capacity=10)
        await mgr.acquire("a", "a")
        _, kwargs = fake.register_script.return_value.call_args
        self.assertEqual(kwargs["keys"], ["{x}:token_bucket:a"])

    async def test_hash_tag_format(self) -> None:
        fake = _fake_redis_manager()
        mgr = TokenBucketManager(fake, exchange="bitget")
        mgr.add_bucket("candles", rate=10.0, capacity=10)
        await mgr.acquire("candles")
        _, kwargs = fake.register_script.return_value.call_args
        self.assertIn("{bitget}:token_bucket:candles", kwargs["keys"])

    async def test_peek_atomic_multi_bucket(self) -> None:
        # Fake che risponde con valori diversi per chiave
        async def _fake_peek(*args, **kwargs):
            keys = kwargs.get("keys", [])
            values = [7.5, 2.1]  # per a, b nell'ordine di keys
            flat: list = []
            for k, v in zip(keys, values):
                flat.append(k)
                flat.append(v)
            return flat

        fake = MagicMock()
        fake.register_script = MagicMock(return_value=AsyncMock(side_effect=_fake_peek))
        mgr = TokenBucketManager(fake, exchange="x")
        mgr.add_bucket("a", rate=10.0, capacity=10)
        mgr.add_bucket("b", rate=10.0, capacity=10)
        result = await mgr.peek("a", "b")
        self.assertEqual(result, {"a": 7.5, "b": 2.1})


class TestPeekUsesPeekScriptOnly(unittest.IsolatedAsyncioTestCase):
    """peek() deve chiamare _peek_script, non _lua_script.

    Il mock condiviso non distingue i due script. Questi test registrano due
    AsyncMock distinti (ordine: lua, poi peek — come in __init__) e contano le
    chiamate: se peek() usasse _lua_script (con side-effect su Redis), fallirebbero.
    """

    @staticmethod
    def _two_scripts_fake(lua_response, peek_response):
        fake = MagicMock()
        fake.ping = AsyncMock(return_value=True)
        lua_calls: list = []
        peek_calls: list = []

        async def _lua(*args, **kwargs):
            lua_calls.append((args, kwargs))
            return lua_response

        async def _peek(*args, **kwargs):
            peek_calls.append((args, kwargs))
            return peek_response

        # register_script è chiamato 2 volte nell'__init__: prima lua, poi peek.
        fake.register_script = MagicMock(side_effect=[
            AsyncMock(side_effect=_lua),
            AsyncMock(side_effect=_peek),
        ])
        return fake, lua_calls, peek_calls

    async def test_token_bucket_peek_uses_peek_script(self) -> None:
        fake, lua_calls, peek_calls = self._two_scripts_fake(
            lua_response=(1, ["k", "0.0"]),
            peek_response=["{__single__}:token_bucket:k", "3.5"],
        )
        bucket = RedisTokenBucket(fake, key="k", rate=1.0, capacity=5)
        result = await bucket.peek()

        self.assertEqual(result, 3.5)
        self.assertEqual(len(lua_calls), 0, "peek() ha chiamato _lua_script!")
        self.assertEqual(len(peek_calls), 1)

    async def test_sliding_window_peek_uses_peek_script(self) -> None:
        fake, lua_calls, peek_calls = self._two_scripts_fake(
            lua_response=(1, ["k", 0]),
            peek_response=["{__single__}:rate_limit:k", 3],
        )
        limiter = RedisSlidingWindow(fake, key="k", limit=5, window_ms=1000)
        result = await limiter.peek()

        self.assertEqual(result, 3)
        self.assertEqual(len(lua_calls), 0, "peek() ha chiamato _lua_script!")
        self.assertEqual(len(peek_calls), 1)

    async def test_manager_peek_uses_peek_script(self) -> None:
        fake, lua_calls, peek_calls = self._two_scripts_fake(
            lua_response=(1, ["{x}:rate_limit:a", 0, "{x}:rate_limit:b", 0]),
            peek_response=["{x}:rate_limit:a", 7, "{x}:rate_limit:b", 3],
        )
        mgr = SlidingWindowManager(fake, exchange="x")
        mgr.add_limiter("a", limit=10, window_ms=1000)
        mgr.add_limiter("b", limit=5, window_ms=1000)
        result = await mgr.peek("a", "b")

        self.assertEqual(result, {"a": 7, "b": 3})
        self.assertEqual(len(lua_calls), 0, "peek() ha chiamato _lua_script!")
        self.assertEqual(len(peek_calls), 1)

if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    unittest.main()