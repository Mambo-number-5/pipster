# tests/integration/test_rate_limiter.py
import asyncio
import logging
import os
import time
from typing import TypeVar, Any, Awaitable, cast
import unittest
from unittest.mock import AsyncMock

import redis.asyncio as redis

from core.rate_limiter import (
    SlidingWindowManager,
    LocalTokenBucket,
    ResilientRateLimiter,
    TokenBucketManager,
    RedisSlidingWindow,
    RedisTokenBucket,
    TokenBucketManager,
    build_resilient_token_bucket,
    build_resilient_token_bucket_manager,
    build_resilient_sliding_window,
    build_resilient_sliding_window_manager
)

T = TypeVar("T")

logger = logging.getLogger(__name__)

def _redis_available(host: str = "localhost", port: int = 6379) -> bool:
    """Verifica una volta sola se Redis è raggiungibile."""
    import socket
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except (OSError, ConnectionError):
        return False


def _as(proto: object, cls: type[T]) -> T:
    """Narrow con assert: se proto non è cls, fallisce subito con messaggio chiaro."""
    assert isinstance(proto, cls), f"expected {cls.__name__}, got {type(proto).__name__}"
    return proto

def _aw(value: Any, return_cls: type[T]) -> Awaitable[T]:
    """Workaround stub redis-py: i comandi sync per stub sono awaitable a runtime."""
    return cast(Awaitable[T], value)

def _full_key(limiter) -> str:
    """Chiave Redis completa per un wrapper single-key."""
    assert isinstance(limiter, (RedisTokenBucket, RedisSlidingWindow))
    return f"{limiter._inner.prefix}{limiter._key}"

REDIS_HOST = os.getenv("REDIS_HOST", "localhost")
REDIS_PORT = int(os.getenv("REDIS_PORT", 6379))
_REDIS_AVAILABLE = _redis_available(REDIS_HOST, REDIS_PORT)

@unittest.skipUnless(_REDIS_AVAILABLE, f"Redis non raggiungibile su {REDIS_HOST}:{REDIS_PORT}")
class TestRateLimiterIntegration(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self) -> None:
        self.host = os.getenv("REDIS_HOST", "localhost")
        self.port = int(os.getenv("REDIS_PORT", 6379))
        self.redis_client = redis.Redis(
            host=self.host, port=self.port, db=15, decode_responses=True
        )
        logger.info("[Setup] Connessione a Redis %s:%d db=15", self.host, self.port)
        await self.redis_client.flushdb()
        logger.debug("[Setup] DB 15 pulito")

    async def asyncTearDown(self) -> None:
        await self.redis_client.flushdb()
        await self.redis_client.aclose()
        logger.debug("[Teardown] DB 15 pulito, connessione chiusa")

    # ---------- RedisTokenBucket ----------

    async def test_token_bucket_burst_and_recovery(self) -> None:
        logger.info("[TB] Burst di 5 immediato (capacity 5), poi attesa ~1s per 5 token a rate 5/s")
        limiter = RedisTokenBucket(self.redis_client, key="it_tb_1", rate=5.0, capacity=5)
        await limiter.acquire(requested=0)  # Warm-up script
        await self.redis_client.delete(_full_key(limiter))
        logger.debug("[TB] Script Lua compilato e bucket azzerato")

        start = time.monotonic()
        await asyncio.gather(*[limiter.acquire() for _ in range(5)])
        burst_elapsed = time.monotonic() - start
        logger.info("[TB] Burst di 5 completato in %.4fs", burst_elapsed)
        self.assertLess(burst_elapsed, 0.1)

        start = time.monotonic()
        await limiter.acquire(requested=5)   # 5 token a 5/s → ~1s
        elapsed = time.monotonic() - start
        logger.info("[TB] Attesa per 5 token: %.4fs", elapsed)
        self.assertGreaterEqual(elapsed, 0.9)
        self.assertLess(elapsed, 1.3)

    async def test_token_bucket_manager_atomic_basic(self) -> None:
        """TokenBucketManager: acquire atomico su due bucket in condizioni normali."""
        logger.info("[TBManager] Due bucket atomici: a(50/s) + b(10/s)")
        mgr = TokenBucketManager(self.redis_client, exchange="it_tb_mgr")
        mgr.add_bucket("a", rate=50.0, capacity=50)
        mgr.add_bucket("b", rate=10.0, capacity=10)

        result = await mgr.acquire("a", "b", requested=1)
        self.assertIn("a", result)
        self.assertIn("b", result)
        # Entrambi consumati: remaining ~49 e ~9 (refill continuo)
        self.assertGreater(result["a"], 48.0)
        self.assertLess(result["a"], 50.0)

    # ---------- RedisSlidingWindow ----------

    async def test_sliding_window_enforcement(self) -> None:
        logger.info("[SW] limit=5, window=2s: la sesta richiesta deve attendere ~2s")
        limiter = RedisSlidingWindow(self.redis_client, key="it_sw_1", limit=5, window_ms=2000)
        await limiter.acquire(requested=0)
        await self.redis_client.delete(_full_key(limiter))

        await asyncio.gather(*[limiter.acquire() for _ in range(5)])
        logger.debug("[SW] 5 richieste consumate, il bucket è saturo")

        start = time.monotonic()
        await limiter.acquire()
        elapsed = time.monotonic() - start
        logger.info("[SW] Attesa sesta richiesta: %.4fs", elapsed)
        self.assertGreaterEqual(elapsed, 1.8)
        self.assertLess(elapsed, 2.5)

    async def test_sliding_window_recovery_full(self) -> None:
        logger.info("[SW] limit=3, window=1s: dopo 1.1s di sleep, 3 richieste di nuovo immediate")
        limiter = RedisSlidingWindow(self.redis_client, key="it_sw_2", limit=3, window_ms=1000)
        for _ in range(3):
            await limiter.acquire()
        logger.debug("[SW] Capacità esaurita, dormo 1.1s")

        await asyncio.sleep(1.1)

        start = time.monotonic()
        await asyncio.gather(*[limiter.acquire() for _ in range(3)])
        elapsed = time.monotonic() - start
        logger.info("[SW] Post-recovery 3 richieste in %.4fs", elapsed)
        self.assertLess(elapsed, 0.1)

    # ---------- SlidingWindowManager ----------

    async def test_manager_atomic_multi_bucket(self) -> None:
        logger.info("[Manager:atomic] fast(10), slow(2): se 'slow' saturo, nessun consumo su 'fast'")
        mgr = SlidingWindowManager(self.redis_client, exchange="it_mgr_2")
        mgr.add_limiter("fast", limit=10, window_ms=60000)
        mgr.add_limiter("slow", limit=2, window_ms=60000)

        r1 = await mgr.acquire("fast", "slow")
        logger.info("[Manager:atomic] Giro 1: fast=%d slow=%d", r1["fast"], r1["slow"])
        self.assertEqual(r1["fast"], 9)
        self.assertEqual(r1["slow"], 1)

        r2 = await mgr.acquire("fast", "slow")
        logger.info("[Manager:atomic] Giro 2: fast=%d slow=%d", r2["fast"], r2["slow"])
        self.assertEqual(r2["fast"], 8)
        self.assertEqual(r2["slow"], 0)

        fast_key = "{it_mgr_2}:rate_limit:fast"
        before = await _aw(self.redis_client.zcard(fast_key), int)
        logger.info("[Manager:atomic] ZCARD(fast) prima del giro 3: %d", before)

        task = asyncio.create_task(mgr.acquire("fast", "slow"))
        await asyncio.sleep(0.3)

        during = await _aw(self.redis_client.zcard(fast_key), int)
        logger.info("[Manager:atomic] ZCARD(fast) durante l'attesa del giro 3: %d", during)
        self.assertEqual(during, before, "Il bucket 'fast' è stato alterato durante un'acquisizione fallita!")

        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        logger.info("[Manager:atomic] Task annullato correttamente")

    async def test_manager_routing_mixed_limits(self) -> None:
        logger.info("[Manager:mixed] fast(10/s) + slow(2/s): 3 slow + 10 fast in parallelo")
        mgr = SlidingWindowManager(self.redis_client, exchange="it_mgr_1")
        mgr.add_limiter("fast", limit=10, window_ms=1000)
        mgr.add_limiter("slow", limit=2, window_ms=1000)

        start = time.monotonic()
        await asyncio.gather(
            *([mgr.acquire("slow") for _ in range(3)] +
              [mgr.acquire("fast") for _ in range(10)])
        )
        elapsed = time.monotonic() - start
        logger.info("[Manager:mixed] Tempo totale: %.4fs (atteso ~1s, dominato da 'slow')", elapsed)
        self.assertGreaterEqual(elapsed, 0.9)
        self.assertLess(elapsed, 1.5)


    async def test_manager_atomic_under_concurrency(self) -> None:
        """50 task concorrenti su un manager con bucket ristretto: nessun consumo parziale."""
        mgr = SlidingWindowManager(self.redis_client, exchange="concurrent_sw")
        mgr.add_limiter("plenty", limit=100, window_ms=10_000)
        mgr.add_limiter("scarce", limit=5, window_ms=10_000)

        # 50 acquire atomici su (plenty, scarce): solo 5 possono passare
        async def _try_acquire() -> bool:
            try:
                await mgr.acquire("plenty", "scarce")
                return True
            except asyncio.TimeoutError:
                return False

        results = await asyncio.gather(
            *[asyncio.wait_for(_try_acquire(), timeout=2.0) for _ in range(50)],
            return_exceptions=True,
        )
        granted = sum(1 for r in results if r is True)
        self.assertLessEqual(granted, 5, f"più di 5 acquire riuscite: {granted}")

        # 'plenty' deve avere consumato esattamente lo stesso numero di 'scarce' (atomicità)
        plenty_key = f"{mgr.prefix}plenty"
        scarce_key = f"{mgr.prefix}scarce"
        plenty_card = await _aw(self.redis_client.zcard(plenty_key), int)
        scarce_card = await _aw(self.redis_client.zcard(scarce_key), int)
        self.assertEqual(
            plenty_card, scarce_card,
            f"consumo non atomico: plenty={plenty_card}, scarce={scarce_card}",
        )
        self.assertLessEqual(scarce_card, 5)

    async def test_token_bucket_manager_atomic_under_concurrency(self) -> None:
        """50 acquire concorrenti: solo 5 passano (capacity scarce), atomicità su entrambi."""
        mgr = TokenBucketManager(self.redis_client, exchange="concurrent_tb")
        # rate bassissimo: refill trascurabile in 2s → capacity è il vero limite
        mgr.add_bucket("plenty", rate=0.1, capacity=100)   # non è il collo di bottiglia
        mgr.add_bucket("scarce", rate=0.1, capacity=5)     # collo di bottiglia

        async def _try_acquire() -> bool:
            try:
                await mgr.acquire("plenty", "scarce")
                return True
            except asyncio.TimeoutError:
                return False

        results = await asyncio.gather(
            *[asyncio.wait_for(_try_acquire(), timeout=2.0) for _ in range(50)],
            return_exceptions=True,
        )
        granted = sum(1 for r in results if r is True)
        self.assertLessEqual(granted, 5, f"più di 5 acquire riuscite: {granted}")

        plenty_h = await _aw(self.redis_client.hgetall(f"{mgr.prefix}plenty"), dict[str, str])
        scarce_h = await _aw(self.redis_client.hgetall(f"{mgr.prefix}scarce"), dict[str, str])
        plenty_consumed = 100.0 - float(plenty_h["tokens"])
        scarce_consumed = 5.0 - float(scarce_h["tokens"])

        # Atomicità: ogni acquire riuscita ha consumato 1 su entrambi i bucket.
        # Con rate=0.1 e ~2s di test, il refill è ~0.2 token → delta=0.5 è sicuro.
        self.assertAlmostEqual(
            plenty_consumed, scarce_consumed, delta=0.5,
            msg=f"consumo non atomico: plenty={plenty_consumed}, scarce={scarce_consumed}",
        )
        self.assertLessEqual(scarce_consumed, 5.5)

    # ---------- ResilientRateLimiter (ADR-0005) ----------
    async def test_resilient_token_bucket_switches_to_local_on_redis_error(self) -> None:
        """Failover completo: rompi ping() E _lua_script, verifica fallback e recovery."""
        logger.info("[Resilient:int] Degradazione su RedisError e recovery end-to-end")
        wrapper = build_resilient_token_bucket(
            self.redis_client, key="it_res_1",
            rate=50.0, capacity=10, expected_workers=1, safety_factor=0.8, cooldown_sec=0.1,
        )
        wrapper.primary = _as(wrapper.primary, RedisTokenBucket)
        await wrapper.acquire()  # warm-up

        primary = wrapper.primary
        assert isinstance(primary, RedisTokenBucket)
        inner = primary._inner  # TokenBucketManager

        original_ping = inner.redis.ping
        original_lua = primary._inner._lua_script

        async def _boom_ping(*a, **k):
            raise redis.RedisError("simulated ping outage")

        async def _boom_lua(*a, **k):
            raise redis.RedisError("simulated lua outage")

        inner.redis.ping = _boom_ping
        primary._inner._lua_script = _boom_lua # type: ignore

        try:
            start = time.monotonic()
            await wrapper.acquire()  # apre il circuito
            await wrapper.acquire()  # degraded
            elapsed = time.monotonic() - start
            self.assertLess(elapsed, 0.5)
            self.assertGreater(wrapper._degraded_until, 0.0)

            # Ripristina Redis e attendi il cooldown
            inner.redis.ping = original_ping
            primary._inner._lua_script = original_lua
            await asyncio.sleep(0.15)

            # Half-open: ping OK → circuito chiuso
            await wrapper.acquire()
            self.assertEqual(wrapper._degraded_until, 0.0)
            logger.info("[Resilient:int] Recovery completata")
        finally:
            inner.redis.ping = original_ping
            primary._inner._lua_script = original_lua

# tests/integration/test_rate_limiter.py
@unittest.skipUnless(_REDIS_AVAILABLE, f"Redis non raggiungibile su {REDIS_HOST}:{REDIS_PORT}")
class TestPeekNoSideEffect(unittest.IsolatedAsyncioTestCase):
    """peek() deve essere read-only su Redis reale: nessuna scrittura, TTL invariato."""

    async def asyncSetUp(self) -> None:
        self.host = os.getenv("REDIS_HOST", "localhost")
        self.port = int(os.getenv("REDIS_PORT", 6379))
        self.redis_client = redis.Redis(
            host=self.host, port=self.port, db=15, decode_responses=True
        )
        await self.redis_client.flushdb()

    async def asyncTearDown(self) -> None:
        await self.redis_client.flushdb()
        await self.redis_client.aclose()

    # ---- TokenBucket ----

    async def test_token_bucket_peek_does_not_create_key(self) -> None:
        """peek() su bucket mai usato ritorna capacity, ma NON crea la chiave Redis."""
        bucket = RedisTokenBucket(
            self.redis_client, key="peek_new", rate=10.0, capacity=5,
        )
        key = _full_key(bucket)

        self.assertEqual(await _aw(self.redis_client.exists(key), int), 0, "pre: chiave non deve esistere")

        result = await bucket.peek()
        self.assertEqual(result, 5.0, "peek su bucket nuovo → capacity")
        self.assertEqual(await _aw(self.redis_client.exists(key), int), 0, "post: peek non deve creare la chiave")

    async def test_token_bucket_peek_preserves_state_and_ttl(self) -> None:
        """Dopo un acquire, peek() non altera tokens/last_refill né il TTL."""
        bucket = RedisTokenBucket(
            self.redis_client, key="peek_state", rate=10.0, capacity=5,
        )
        await bucket.acquire(requested=1)
        key = _full_key(bucket)

        before_hash = await _aw(self.redis_client.hgetall(key), dict[str, str])
        before_pttl = await _aw(self.redis_client.pttl(key), int)
        self.assertGreater(before_pttl, 0, "post-acquire: TTL deve essere impostato")

        await bucket.peek()

        after_hash = await _aw(self.redis_client.hgetall(key), dict[str, str])
        after_pttl = await _aw(self.redis_client.pttl(key), int)
        self.assertEqual(before_hash, after_hash, "peek ha modificato l'hash")
        # PTTL può diminuire di pochi ms per il tempo trascorso, ma non deve
        # essere azzerato (-1 = no TTL) né ripristinato a un valore più alto.
        self.assertGreater(after_pttl, 0, "peek ha rimosso il TTL")
        self.assertLessEqual(after_pttl, before_pttl, "peek ha esteso il TTL")

    # ---- SlidingWindow ----

    async def test_sliding_window_peek_preserves_zset_and_ttl(self) -> None:
        """Dopo acquire, peek() non altera ZSET né TTL."""
        limiter = RedisSlidingWindow(
            self.redis_client, key="peek_sw", limit=5, window_ms=10_000,
        )
        await limiter.acquire(requested=2)
        key = _full_key(limiter)

        before_zset = await _aw(self.redis_client.zrange(key, 0, -1, withscores=True), list)
        before_pttl = await _aw(self.redis_client.pttl(key), int)
        before_card = await _aw(self.redis_client.zcard(key), int)
        self.assertEqual(before_card, 2)

        result = await limiter.peek()
        self.assertEqual(result, 3, "peek → remaining = limit - count")

        after_zset = await _aw(self.redis_client.zrange(key, 0, -1, withscores=True), list)
        after_pttl = await _aw(self.redis_client.pttl(key), int)
        after_card = await _aw(self.redis_client.zcard(key), int)
        self.assertEqual(before_zset, after_zset, "peek ha modificato lo ZSET")
        self.assertEqual(before_card, after_card, "peek ha aggiunto/rimosso entry")
        self.assertGreater(after_pttl, 0, "peek ha rimosso il TTL")
        self.assertLessEqual(after_pttl, before_pttl, "peek ha esteso il TTL")

    async def test_sliding_window_peek_does_not_remove_expired(self) -> None:
        """Entry fuori finestra: peek le ignora ma NON le rimuove (ZCOUNT, non ZREMRANGE)."""
        limiter = RedisSlidingWindow(
            self.redis_client, key="peek_sw_expired", limit=5, window_ms=500,
        )
        key = _full_key(limiter)
        await limiter.acquire(requested=2)
        # Tre member DISTINTI con score vecchi (fuori finestra)
        stale = {"stale_1": 1.0, "stale_2": 2.0, "stale_3": 3.0}
        await self.redis_client.zadd(key, stale)

        before_card = await _aw(self.redis_client.zcard(key), int)
        self.assertEqual(before_card, 5, "2 fresche + 3 stale")

        result = await limiter.peek()
        self.assertEqual(result, 3, "ZCOUNT esclude le stale: 5 - 2 = 3 remaining")

        after_card = await _aw(self.redis_client.zcard(key), int)
        self.assertEqual(after_card, before_card, "peek ha rimosso entry stale (ZREMRANGE?)")

    # ---- Manager multi-bucket ----

    async def test_manager_peek_atomic_no_write(self) -> None:
        """peek() su multi-bucket: valori corretti, nessuna scrittura su nessuna chiave."""
        mgr = TokenBucketManager(self.redis_client, exchange="peek_mgr")
        mgr.add_bucket("a", rate=3.0, capacity=5)
        mgr.add_bucket("b", rate=3.0, capacity=5)

        await mgr.acquire("a", requested=2)
        await mgr.acquire("b", requested=1)

        keys = [f"{mgr.prefix}a", f"{mgr.prefix}b"]
        before = {
            k: (await _aw(self.redis_client.hgetall(k), dict[str, str]),
                await _aw(self.redis_client.pttl(k), int))
            for k in keys
        }

        result = await mgr.peek("a", "b")
        self.assertAlmostEqual(result["a"], 3.0, places=1)
        self.assertAlmostEqual(result["b"], 4.0, places=1)

        after = {
            k: (await _aw(self.redis_client.hgetall(k), dict[str, str]),
                await _aw(self.redis_client.pttl(k), int))
            for k in keys
        }
        for k in keys:
            self.assertEqual(before[k][0], after[k][0], f"peek ha modificato {k}")
            self.assertLessEqual(after[k][1], before[k][1], f"peek ha esteso il TTL di {k}")

    async def test_sliding_window_manager_peek_no_write(self) -> None:
        """peek() su SlidingWindowManager multi-bucket: valori corretti, nessuna scrittura."""
        mgr = SlidingWindowManager(self.redis_client, exchange="peek_sw_mgr")
        mgr.add_limiter("a", limit=10, window_ms=10_000)
        mgr.add_limiter("b", limit=5, window_ms=10_000)

        await mgr.acquire("a", requested=3)
        await mgr.acquire("b", requested=2)

        keys = [f"{mgr.prefix}a", f"{mgr.prefix}b"]
        before = {
            k: (await _aw(self.redis_client.zrange(k, 0, -1, withscores=True), list),
                await _aw(self.redis_client.pttl(k), int))
            for k in keys
        }

        result = await mgr.peek("a", "b")
        self.assertEqual(result["a"], 7)   # 10 - 3
        self.assertEqual(result["b"], 3)   # 5 - 2

        after = {
            k: (await _aw(self.redis_client.zrange(k, 0, -1, withscores=True), list),
                await _aw(self.redis_client.pttl(k), int))
            for k in keys
        }
        for k in keys:
            self.assertEqual(before[k][0], after[k][0], f"peek ha modificato lo ZSET {k}")
            self.assertLessEqual(after[k][1], before[k][1], f"peek ha esteso il TTL di {k}")

@unittest.skipUnless(_REDIS_AVAILABLE, f"Redis non raggiungibile su {REDIS_HOST}:{REDIS_PORT}")
class TestHalfOpenEndToEnd(unittest.IsolatedAsyncioTestCase):
    """Half-open end-to-end: Redis down reale (porta chiusa) + recovery controllata."""

    async def asyncSetUp(self) -> None:
        from redis.backoff import NoBackoff
        from redis.asyncio.retry import Retry
        self.host = os.getenv("REDIS_HOST", "localhost")
        self.port = int(os.getenv("REDIS_PORT", 6379))
        self.redis_client = redis.Redis(
            host=self.host, port=self.port, db=15, decode_responses=True
        )
        await self.redis_client.flushdb()

        # Client "morto": porta 1 quasi certamente chiusa → ConnectionError immediato
        self.dead_redis = redis.Redis(
            host="127.0.0.1", port=1,
            socket_connect_timeout=0.1,
            socket_timeout=0.1,
            retry=Retry(NoBackoff(), 0),   # ← niente retry
            decode_responses=True,
        )

    async def asyncTearDown(self) -> None:
        await self.redis_client.flushdb()
        await self.redis_client.aclose()
        await self.dead_redis.aclose()

    # ---- 1. Apertura circuito con Redis davvero morto ----

    async def test_circuit_opens_on_real_connection_failure(self) -> None:
        """Redis down reale: acquire solleva RedisError → circuito OPEN."""
        primary = RedisTokenBucket(self.dead_redis, key="dead_k", rate=10.0, capacity=5)
        fallback = LocalTokenBucket(rate=10.0, capacity=5, name="dead_k")
        wrapper = ResilientRateLimiter(primary, fallback, cooldown_sec=0.1)

        await wrapper.acquire()  # fallisce su primary, fallback

        self.assertGreater(wrapper._degraded_until, 0.0, "circuito deve essere OPEN")
        self.assertFalse(wrapper._probing)

    # ---- 2. Durante cooldown, niente tentativi su Redis ----

    async def test_during_cooldown_no_primary_calls(self) -> None:
        """Durante OPEN, tutte le chiamate vanno al fallback senza toccare Redis."""
        primary = RedisTokenBucket(self.dead_redis, key="dead_k2", rate=10.0, capacity=5)
        fallback = LocalTokenBucket(rate=10.0, capacity=5, name="dead_k2")
        wrapper = ResilientRateLimiter(primary, fallback, cooldown_sec=0.3)

        await wrapper.acquire()  # apre
        # Monitora eventuali chiamate su primary durante il cooldown
        dead_ping_calls = 0
        original_ping = primary.ping
        async def _spy_ping():
            nonlocal dead_ping_calls
            dead_ping_calls += 1
            return await original_ping()
        primary.ping = _spy_ping

        await wrapper.acquire()
        await wrapper.acquire()
        self.assertEqual(dead_ping_calls, 0, "durante cooldown non deve esserci ping")

    # ---- 3. Half-open: sonda con Redis ancora morto → resta OPEN ----

    async def test_half_open_probe_fails_keeps_open(self) -> None:
        """Dopo cooldown, Redis ancora morto: ping fallisce → circuito resta OPEN."""
        primary = RedisTokenBucket(self.dead_redis, key="dead_k3", rate=10.0, capacity=5)
        fallback = LocalTokenBucket(rate=10.0, capacity=5, name="dead_k3")
        wrapper = ResilientRateLimiter(primary, fallback, cooldown_sec=0.1)

        await wrapper.acquire()  # apre
        self.assertGreater(wrapper._degraded_until, 0.0)

        await asyncio.sleep(0.15)  # cooldown scaduto → half-open

        # Half-open: sonda chiama ping, fallisce (Redis morto), riapre
        await wrapper.acquire()
        self.assertGreater(wrapper._degraded_until, 0.0, "circuito deve restare OPEN")
        self.assertFalse(wrapper._probing, "flag resettato dal finally")

    # ---- 4. Half-open: sonda OK (mock recovery) → CLOSED ----

    async def test_half_open_probe_succeeds_closes(self) -> None:
        """Dopo cooldown, Redis recuperato: ping OK → circuito CLOSED.

        Per simulare il recovery, sostituiamo ping e _lua_script con mock che
        replicano il comportamento del client reale. L'apertura del circuito è
        già stata verificata end-to-end nel test 1; qui verifichiamo solo la
        transizione OPEN → CLOSED.
        """
        primary = RedisTokenBucket(self.dead_redis, key="dead_k4", rate=10.0, capacity=5)
        fallback = LocalTokenBucket(rate=10.0, capacity=5, name="dead_k4")
        wrapper = ResilientRateLimiter(primary, fallback, cooldown_sec=0.1)

        await wrapper.acquire()  # apre
        await asyncio.sleep(0.15)  # cooldown scaduto

        # Simula recovery: ping OK + acquire OK
        primary._inner.redis.ping = AsyncMock(return_value=True)
        primary._inner._lua_script = AsyncMock(return_value=(1, ["{__single__}:token_bucket:dead_k4", "4.0"]))

        try:
            await wrapper.acquire()
            self.assertEqual(wrapper._degraded_until, 0.0, "circuito deve essere CLOSED")
        finally:
            # Ripristina (per igiene, anche se il client è dead)
            del primary._inner.redis.ping

    # ---- 5. Thundering herd: N coroutine in half-open, una sola sonda ----

    async def test_thundering_herd_one_probe(self) -> None:
        """20 coroutine in half-open: una sola sonda, le altre fallback."""
        primary = RedisTokenBucket(self.dead_redis, key="dead_k5", rate=10.0, capacity=100)
        fallback = LocalTokenBucket(rate=1000.0, capacity=100, name="dead_k5")
        wrapper = ResilientRateLimiter(primary, fallback, cooldown_sec=0.1)

        await wrapper.acquire()  # apre
        await asyncio.sleep(0.15)  # cooldown scaduto → half-open

        # Conta i ping (sarà la sonda)
        ping_calls = 0
        original_ping = primary.ping
        async def _spy_ping():
            nonlocal ping_calls
            ping_calls += 1
            return await original_ping()
        primary.ping = _spy_ping

        # 20 acquire concorrenti
        await asyncio.gather(*[wrapper.acquire() for _ in range(20)], return_exceptions=True)

        self.assertEqual(ping_calls, 1, "una sola sonda deve fare ping")
        self.assertFalse(wrapper._probing)

@unittest.skipUnless(_REDIS_AVAILABLE, f"Redis non raggiungibile su {REDIS_HOST}:{REDIS_PORT}")
class TestEdgeCasesOnRealRedis(unittest.IsolatedAsyncioTestCase):
    """Edge case che richiedono Redis reale: no-write, dedup, hash tag, factory end-to-end."""

    async def asyncSetUp(self) -> None:
        self.host = os.getenv("REDIS_HOST", "localhost")
        self.port = int(os.getenv("REDIS_PORT", 6379))
        self.redis_client = redis.Redis(
            host=self.host, port=self.port, db=15, decode_responses=True
        )
        await self.redis_client.flushdb()

    async def asyncTearDown(self) -> None:
        await self.redis_client.flushdb()
        await self.redis_client.aclose()

    # ---- 1. requested=0: nessuna scrittura su Redis ----

    async def test_token_bucket_acquire_zero_does_not_consume(self) -> None:
        """acquire(requested=0): non consuma token (il write path gira per warmup)."""
        bucket = RedisTokenBucket(
            self.redis_client, key="zero_tb", rate=10.0, capacity=5,
        )
        key = _full_key(bucket)
        await bucket.acquire(requested=1)   # crea il bucket
        current_tokens = await _aw(self.redis_client.hgetall(key), dict[str, str])
        before_tokens = float(current_tokens["tokens"])
        before_last_refill = float(current_tokens["last_refill"])

        await bucket.acquire(requested=0)

        h = await _aw(self.redis_client.hgetall(key), dict[str, str])
        after_tokens = float(h["tokens"])
        after_last_refill = float(h["last_refill"])

        # Non consuma: tokens può solo aumentare (refill) o restare uguale, mai diminuire
        self.assertGreaterEqual(
            after_tokens, before_tokens - 0.01,
            "acquire(0) ha consumato token",
        )
        # Il write path è girato (warmup): last_refill aggiornato
        self.assertGreater(
            after_last_refill, before_last_refill,
            "acquire(0) non ha eseguito il write path (warmup rotto)",
        )

    async def test_sliding_window_acquire_zero_does_not_consume(self) -> None:
        """acquire(requested=0): nessuna entry aggiunta (PEXPIRE gira, ma ZSET invariato)."""
        limiter = RedisSlidingWindow(
            self.redis_client, key="zero_sw", limit=5, window_ms=10_000,
        )
        key = _full_key(limiter)
        await limiter.acquire(requested=2)
        before = await self.redis_client.zrange(key, 0, -1, withscores=True)

        await limiter.acquire(requested=0)

        after = await self.redis_client.zrange(key, 0, -1, withscores=True)
        self.assertEqual(before, after, "acquire(0) ha aggiunto/rimosso entry")

    async def test_peek_is_true_no_write_unlike_acquire_zero(self) -> None:
        """peek() non scrive mai; acquire(0) scrive (warmup). Differenza voluta."""
        bucket = RedisTokenBucket(
            self.redis_client, key="peek_vs_zero", rate=10.0, capacity=5,
        )
        key = _full_key(bucket)
        await bucket.acquire(requested=1)
        h1 = await _aw(self.redis_client.hgetall(key), dict[str, str])
        await bucket.peek()
        h2 = await _aw(self.redis_client.hgetall(key), dict[str, str])
        self.assertEqual(h1, h2, "peek ha scritto")

        await asyncio.sleep(0.02)  # garantisce refill visibile
        await bucket.acquire(requested=0)
        h3 = await _aw(self.redis_client.hgetall(key), dict[str, str])
        self.assertNotEqual(h2, h3, "acquire(0) non ha scritto (warmup rotto)")
    
    # ---- 2. Dedup reale ----
    async def test_token_bucket_manager_dedup_consumes_once(self) -> None:
        """acquire('a', 'a') consuma 1 sola volta, non 2."""
        mgr = TokenBucketManager(self.redis_client, exchange="dedup_tb")
        mgr.add_bucket("a", rate=1.0, capacity=10)
        key = f"{mgr.prefix}a"

        await mgr.acquire("a", "a", requested=3)
        # tokens = 10 - 3 = 7 (non 10 - 6 = 4)
        h = await _aw(self.redis_client.hgetall(key), dict[str, str])
        self.assertAlmostEqual(float(h["tokens"]), 7.0, delta=0.1)

    async def test_sliding_window_manager_dedup_consumes_once(self) -> None:
        """acquire('a', 'a') aggiunge 1 sola entry, non 2."""
        mgr = SlidingWindowManager(self.redis_client, exchange="dedup_sw")
        mgr.add_limiter("a", limit=10, window_ms=10_000)
        key = f"{mgr.prefix}a"

        await mgr.acquire("a", "a", requested=2)
        card = await _aw(self.redis_client.zcard(key), int)
        self.assertEqual(card, 2, "dedup fallito: 2 entry invece di 1 richiesta da 2")

    # ---- 3. Hash tag ----
    async def test_single_wrapper_default_exchange(self) -> None:
        """RedisTokenBucket: chiave usa {__single__} di default."""
        bucket = RedisTokenBucket(
            self.redis_client, key="ht_default", rate=10.0, capacity=5,
        )
        await bucket.acquire()
        key = _full_key(bucket)
        self.assertTrue(key.startswith("{__single__}:token_bucket:"))

    async def test_single_wrapper_custom_exchange(self) -> None:
        """exchange personalizzato: {sym_BTC} invece di {__single__}."""
        bucket = RedisTokenBucket(
            self.redis_client, key="ht_custom", rate=10.0, capacity=5,
            exchange="sym_BTC",
        )
        await bucket.acquire()
        key = _full_key(bucket)
        self.assertTrue(key.startswith("{sym_BTC}:token_bucket:"))

    async def test_custom_exchange_with_braces_raises(self) -> None:
        """exchange contenente { o } → ValueError (hash tag non valido)."""
        with self.assertRaises(ValueError):
            RedisTokenBucket(
                self.redis_client, key="k", rate=10.0, capacity=5,
                exchange="bad{tag",
            )

    # ---- 4. Factory end-to-end ----

    async def test_factory_token_bucket_end_to_end(self) -> None:
        """build_resilient_token_bucket: acquire reali vanno a buon fine."""
        wrapper = build_resilient_token_bucket(
            self.redis_client, key="factory_tb",
            rate=50.0, capacity=10,
            expected_workers=1, safety_factor=0.8, cooldown_sec=0.1,
        )
        for _ in range(5):
            remaining = await wrapper.acquire()
            self.assertIsInstance(remaining, float)
        # Circuito sano
        self.assertEqual(wrapper._degraded_until, 0.0)

    async def test_factory_sliding_window_end_to_end(self) -> None:
        """build_resilient_sliding_window: acquire reali."""
        wrapper = build_resilient_sliding_window(
            self.redis_client, key="factory_sw",
            limit=10, window_ms=10_000,
            expected_workers=1, safety_factor=0.8, cooldown_sec=0.1,
        )
        for _ in range(3):
            remaining = await wrapper.acquire()
            self.assertIsInstance(remaining, int)
        self.assertEqual(wrapper._degraded_until, 0.0)

    async def test_factory_manager_end_to_end(self) -> None:
        """build_resilient_token_bucket_manager: acquire atomico su più bucket."""
        wrapper = build_resilient_token_bucket_manager(
            self.redis_client, exchange="factory_mgr",
            buckets={"a": (50.0, 10), "b": (50.0, 10)},
            expected_workers=1, safety_factor=0.8,
        )
        result = await wrapper.acquire("a", "b")
        self.assertIn("a", result)
        self.assertIn("b", result)
        self.assertIsInstance(result["a"], float)
        self.assertIsInstance(result["b"], float)

    async def test_factory_sliding_window_manager_end_to_end(self) -> None:
        """build_resilient_sliding_window_manager: acquire atomico."""
        wrapper = build_resilient_sliding_window_manager(
            self.redis_client, exchange="factory_sw_mgr",
            buckets={"a": (10, 10_000), "b": (10, 10_000)},
            expected_workers=1, safety_factor=0.8,
        )
        result = await wrapper.acquire("a", "b")
        self.assertIn("a", result)
        self.assertIn("b", result)
        self.assertIsInstance(result["a"], int)
        self.assertIsInstance(result["b"], int)


    async def test_factory_max_requested_weight_fails_at_boot(self) -> None:
        """max_requested_weight troppo alto per la capacità locale → ValueError al boot."""
        with self.assertRaises(ValueError):
            build_resilient_token_bucket(
                self.redis_client, key="factory_weight",
                rate=10.0, capacity=10,
                expected_workers=10, safety_factor=0.8,   # local_cap = 1
                max_requested_weight=5,                  # > 1 → fail
            )

    async def test_factory_sliding_window_max_requested_weight_fails_at_boot(self) -> None:
        """max_requested_weight > local capacity → ValueError al boot."""
        with self.assertRaises(ValueError):
            build_resilient_sliding_window(
                self.redis_client, key="factory_sw_weight",
                limit=10, window_ms=10_000,
                expected_workers=10, safety_factor=0.8,   # local_cap = 1
                max_requested_weight=5,                  # > 1 → fail
            )

if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",)
    unittest.main()