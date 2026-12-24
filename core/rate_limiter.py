# core/rate_limiter.py
"""Modulo per la gestione avanzata dei Rate Limit distribuiti e locali.

Fornisce primitive per il controllo del flusso di invio richieste verso le API
degli exchange (es. Bitget), sia a livello distribuito (tramite Redis e script Lua)
che in-memory (per singola connessione WebSocket).
"""
from contextlib import AsyncExitStack
import asyncio
import time
import uuid
import redis.asyncio as redis
from collections import deque
from typing import cast, Protocol, Awaitable, Any
import logging
import random


class RateLimiterProtocol[T](Protocol):
    """Protocollo strutturale per rate limiter asincroni compatibili con `ResilientRateLimiter`.

    Qualsiasi classe che esponga un metodo asincrono `acquire` con tipo di ritorno `T`
    soddisfa questo protocollo senza necessità di ereditarietà esplicita.
    """
    async def acquire(self, *args, **kwargs) -> T:
        """Acquisisce uno o più permessi dal rate limiter, attendendo se necessario.

        Args:
            *args (Any): Argomenti posizionali specifici dell'implementazione.
            **kwargs (Any): Argomenti nominali specifici dell'implementazione.

        Returns:
            T: Stato residuo restituito dopo l'acquisizione (es. token o slot rimanenti).
        """
        ...
    async def ping(self) -> bool | None:
        """Verifica la raggiungibilità dell'eventuale backend sottostante.

        Returns:
            bool | None: `True` se il backend distribuito risponde correttamente,
                `None` per le implementazioni locali prive di connettività esterna.
        """
        ...
    async def peek(self, *args, **kwargs) -> T:
        """Restituisce la capacità residua stimata senza consumare quote né alterare TTL.

        Args:
            *args (Any): Argomenti posizionali specifici dell'implementazione.
            **kwargs (Any): Argomenti nominali specifici dell'implementazione.

        Returns:
            T: Stato corrente residuo (es. token o slot ancora disponibili).
        """
        ...


# Logger standard per modulo
logger = logging.getLogger(__name__)

def _with_jitter(base_sec: float, *, max_perc: float = 10.0, cap_sec: float = 0.050) -> float:
    """Ritorna `base_sec` con jitter proporzionale (0..max_perc%), limitato a `cap_sec`.

    Args:
        base_sec (float): Attesa base in secondi.
        max_perc (float, optional): Jitter massimo come percentuale di `base_sec`. Default a 10.0.
        cap_sec (float, optional): Jitter massimo in secondi, qualunque sia `base_sec`. Default a 0.050.

    Returns:
        float: `base_sec` con jitter uniforme in `[0, min(base_sec * max_perc / 100, cap_sec)]`.
    """
    effective_max = min(base_sec * (max_perc / 100.0), cap_sec)
    return base_sec + effective_max * random.random()

def _as_str(v: str | bytes) -> str:
    """Converte in str, accettando input str (no-op) o bytes (decode utf-8)."""
    return v.decode('utf-8') if isinstance(v, bytes) else v

def _as_int(v: str | bytes | int) -> int:
    """Converte in int, accettando int (no-op), str o bytes."""
    if isinstance(v, bytes):
        v = v.decode('utf-8')
    return int(v)

def _as_float(v: str | bytes | int | float) -> float:
    """Converte in float, accettando int/float (no-op), str o bytes."""
    if isinstance(v, bytes):
        v = v.decode('utf-8')
    return float(v)

class RedisTokenBucket:
    """Implementazione di un Token Bucket distribuito basato su Redis e Lua script.

    Wrapper single-bucket sopra `TokenBucketManager`: garantisce il rispetto dei Rate
    Limit in architetture multi-container (Docker) utilizzando Redis come unica sorgente
    di dati atomica e `redis.call('TIME')` come clock condiviso immune al clock skew.
    """
    
    def __init__(self, redis_client: redis.Redis, key: str, rate: float, capacity: int,
                 *, jitter_cap_sec: float = 0.02, exchange: str = "__single__",):
        """Inizializza una nuova istanza di `RedisTokenBucket`.

        Args:
            redis_client (redis.Redis): Istanza attiva del client Redis asincrono.
            key (str): Identificativo univoco dell'endpoint o risorsa da limitare.
            rate (float): Frequenza di ricarica in token/secondo (es. 10.0 per 10 req/s).
            capacity (int): Numero massimo di token accumulabili per gestire burst di traffico.
            jitter_cap_sec (float, optional): Jitter massimo in secondi aggiunto alle attese
                su rate limit hit (>= 0). Default a 0.02.
            exchange (str, optional): Nome identificativo dell'exchange usato come hash tag
                Redis Cluster nel prefisso delle chiavi. Default a `"__single__"`.

        Raises:
            ValueError: Se `key` è vuota, `rate <= 0`, `capacity < 1`, `jitter_cap_sec < 0`
                oppure `exchange` contiene `'{'` o `'}'`.
        """


        if not key:
            raise ValueError("Identificativo univoco endpoint assente...")
        if '{' in exchange or '}' in exchange:
            raise ValueError(f"exchange non può contenere '{{' o '}}' (hash tag Redis): {exchange!r}")
        self._inner = TokenBucketManager(redis_client, exchange=exchange, jitter_cap_sec=jitter_cap_sec)
        self._inner.add_bucket(key, rate=rate, capacity=capacity)
        self._key = key

    async def ping(self) -> bool:
        """Verifica la connettività verso l'istanza Redis sottostante.

        Returns:
            bool: `True` se Redis risponde al comando `PING`.
        """
        return await self._inner.ping()

    async def peek(self) -> float:
        """Ritorna i token disponibili senza consumarli né estendere il TTL."""
        return (await self._inner.peek(self._key))[self._key]

    async def acquire(self, requested: int = 1) -> float:
        """Richiede l'emissione di uno o più token, sospendendo l'esecuzione se vuoto.

        Il metodo esegue atomicamente lo script Lua. Se i token richiesti non sono
        disponibili, calcola il tempo esatto di ricarica necessario ed effettua una
        pausa asincrona (`asyncio.sleep`) prima di tentare un nuovo reinserimento.

        Args:
            requested (int, optional): Numero di token da consumare. Default a 1.
        
        Returns:
            float: Numero di token residui nel bucket dopo il consumo (può essere
                frazionario, poiché il refill è continuo).

        Raises:
            ValueError: Se `requested` è negativo o supera la capacità del bucket.
        """
        return (await self._inner.acquire(self._key, requested=requested))[self._key]

class RedisSlidingWindow:
    """Rate Limiter distribuito a Finestra Scorrevole (Sliding Window) su ZSET Redis.

    Wrapper single-limiter sopra `SlidingWindowManager`: traccia le singole chiamate API
    all'interno di una finestra temporale mobile in millisecondi usando `redis.call('TIME')`
    per evitare problemi di clock drift tra container.
    """
    
    def __init__(self, redis_client: redis.Redis, key: str, limit: int, window_ms: int,
                 *, jitter_cap_sec: float = 0.02,  exchange: str = "__single__",):
        """Inizializza una finestra scorrevole su Redis.

        Args:
            redis_client (redis.Redis): Istanza del client Redis asincrono.
            key (str): Identificativo della risorsa da limitare.
            limit (int): Numero massimo di chiamate permesse nella finestra.
            window_ms (int): Durata della finestra di controllo in millisecondi (es. 60000 per 1 min).
            jitter_cap_sec (float, optional): Jitter massimo in secondi aggiunto alle attese
                su rate limit hit (>= 0). Default a 0.02.
            exchange (str, optional): Nome identificativo dell'exchange usato come hash tag
                Redis Cluster nel prefisso delle chiavi. Default a `"__single__"`.

        Raises:
            ValueError: Se `key` è vuota, `limit < 1`, `window_ms < 1`, `jitter_cap_sec < 0`
                oppure `exchange` contiene `'{'` o `'}'`.
        """
        if not key:
            raise ValueError("Identificativo della risorsa da limitare assente...")
        if '{' in exchange or '}' in exchange:
            raise ValueError(f"exchange non può contenere '{{' o '}}' (hash tag Redis): {exchange!r}")
        self._inner = SlidingWindowManager(redis_client, exchange=exchange, jitter_cap_sec=jitter_cap_sec)
        self._inner.add_limiter(key, limit=limit, window_ms=window_ms)
        self._key = key

    async def ping(self) -> bool | None:
        """Verifica la connettività verso l'istanza Redis sottostante.

        Returns:
            bool: `True` se Redis risponde al comando `PING`.
        """
        return await self._inner.ping()

    async def peek(self) -> int:
        """Ritorna gli slot disponibili senza consumarli né estendere il TTL."""
        return (await self._inner.peek(self._key))[self._key]

    async def acquire(self, requested: int = 1) -> int:
        """Acquisisce i permessi per eseguire una o più chiamate API.

        Valuta se la richiesta rientra nella finestra temporale corrente. In caso
        di superamento del limite, mette in attesa il task per il tempo strettamente
        necessario alla liberazione degli slot necessari.

        Args:
            requested (int, optional): Numero di slot da richiedere nella finestra. Default a 1.

        Returns:
            int: Numero di chiamate residue ancora disponibili nella finestra corrente.

        Raises:
            ValueError: Se `requested` è negativo o supera la capacità totale `limit`
                prevista dal limiter.
        """
        return (await self._inner.acquire(self._key, requested=requested))[self._key]

class SlidingWindowManager:
    """Manager Atomico Multi-Bucket per la gestione congiunta di Rate Limit multipli.

    Permette di acquisire contemporaneamente permessi su più limiti (es. Limite Globale IP
    + Limite specifico dell'Endpoint) secondo uno schema atomico **All-or-Nothing**
    senza side effect: se un bucket nega, nessuna scrittura avviene (dry-run prima del commit).

    Attributes:
        redis (redis.Redis): Client asincrono Redis.
        exchange (str): Nome dell'exchange (es. 'bitget') usato per il namespace delle chiavi.
        prefix (str): Prefisso Redis con Hashtag `{exchange}` per garantire il mapping nello
            stesso nodo in configurazioni Redis Cluster.
        buckets (dict[str, tuple[int, int]]): Mappa dei limitatori registrati `nome -> (limit, window_ms)`.
    """

    def __init__(self, redis_client: redis.Redis, exchange: str, *, jitter_cap_sec: float = 0.02):
        """Inizializza il SlidingWindowManager Atomico.

        Args:
            redis_client (redis.Redis): Client asincrono Redis.
            exchange (str): Nome identificativo dell'exchange usato come hash tag
                nel prefisso delle chiavi Redis.
            jitter_cap_sec (float, optional): Jitter massimo in secondi aggiunto alle attese
                su rate limit hit (>= 0). Default a 0.02.

        Raises:
            ValueError: Se `exchange` contiene `'{'` o `'}'` oppure `jitter_cap_sec < 0`.
        """
        self.redis = redis_client
        self.exchange = exchange
        # Le chiavi avranno il formato "{exchange}:limiter_name"
        # Le parentesi graffe {} dicono a Redis Cluster di mappare tutte queste chiavi
        # sullo stesso nodo fisico, requisito fondamentale per le transazioni Lua multi-key.
        if '{' in exchange or '}' in exchange:
            raise ValueError(f"exchange non può contenere '{{' o '}}': {exchange!r}")
        self.prefix = f"{{{self.exchange}}}:rate_limit:"

        # Mappa dei bucket registrati: name -> (limit, window_ms)
        self.buckets: dict[str, tuple[int, int]] = {}
        if jitter_cap_sec < 0:
            raise ValueError(f"jitter_cap_sec non può essere negativo, ricevuto {jitter_cap_sec}.")
        self._jitter_cap_sec = jitter_cap_sec

        # Script Lua Unificato: Valuta N chiavi atomicamente
        self._lua_script = self.redis.register_script("""
            local n = #KEYS
            local redis_time = redis.call('TIME')
            local now = tonumber(redis_time[1]) * 1000 + math.floor(tonumber(redis_time[2]) / 1000)
            local requested = tonumber(ARGV[1])

            -- ARGV struttura:
            -- 1: requested
            -- 2..n+1: window_ms per ogni chiave
            -- n+2..2n+1: limit per ogni chiave
            -- 2n+2... : UUIDs

            local max_wait_ms = 0
            local can_proceed = true
            local current_counts = {}

            -- FASE 1: Dry-Run (Controllo senza modificare)
            for i = 1, n do
                local key = KEYS[i]
                local window = tonumber(ARGV[1 + i])
                local limit = tonumber(ARGV[1 + n + i])
                
                -- Pulizia record scaduti
                local clear_before = now - window
                redis.call('ZREMRANGEBYSCORE', key, 0, clear_before)
                
                -- Lettura stato
                local count = redis.call('ZCARD', key)
                current_counts[i] = count
                
                if count + requested > limit then
                    can_proceed = false
                    
                    -- Calcolo dell'attesa necessaria per QUESTO bucket
                    local excess = count + requested - limit
                    local target_index = excess - 1
                    local entry = redis.call('ZRANGE', key, target_index, target_index, 'WITHSCORES')
                    
                    local wait_ms = window
                    if entry and entry[2] then
                        wait_ms = (tonumber(entry[2]) + window) - now
                    end
                    if wait_ms < 1 then wait_ms = 1 end
                    
                    -- Conserviamo il tempo di attesa maggiore tra tutti i bucket falliti
                    if wait_ms > max_wait_ms then 
                        max_wait_ms = wait_ms 
                    end
                end
            end

            -- Se anche un solo bucket fallisce, abortiamo e restituiamo l'attesa massima
            if not can_proceed then
                return {0, max_wait_ms}
            end

            -- FASE 2: Commit (Aggiorniamo tutti i bucket)
            local remaining_map = {}
            for i = 1, n do
                local key = KEYS[i]
                local window = tonumber(ARGV[1 + i])
                local limit = tonumber(ARGV[1 + n + i])
                
                -- Aggiungiamo i nuovi token
                for j = 1, requested do
                    redis.call('ZADD', key, now, ARGV[1 + 2*n + j])
                end
                redis.call('PEXPIRE', key, window)
                
                -- Calcoliamo il rimanente per il chiamante
                table.insert(remaining_map, key)
                table.insert(remaining_map, limit - (current_counts[i] + requested))
            end

            return {1, remaining_map}
        """)

        self._peek_script = self.redis.register_script("""
            local n = #KEYS
            local redis_time = redis.call('TIME')
            local now = tonumber(redis_time[1]) * 1000 + math.floor(tonumber(redis_time[2]) / 1000)

            -- ARGV: 1..n window_ms, n+1..2n limit
            local result = {}
            for i = 1, n do
                local key = KEYS[i]
                local window = tonumber(ARGV[i])
                local limit = tonumber(ARGV[n + i])

                -- ZCOUNT: conta solo gli score > (now - window), senza rimuovere nulla
                local clear_before = now - window
                local count = redis.call('ZCOUNT', key, '(' .. tostring(clear_before), '+inf')
                local remaining = limit - count

                table.insert(result, key)
                table.insert(result, remaining)
            end
            return result
        """)

    def add_limiter(self, name: str, limit: int, window_ms: int) -> None:
        """Registra una regola di rate limit all'interno del Manager.

        Args:
            name (str): Nome identificativo della regola (es. 'order_place' o 'ip_global').
            limit (int): Numero di chiamate permesse nella finestra temporale (>= 1).
            window_ms (int): Ampiezza della finestra di controllo in millisecondi (>= 1).

        Raises:
            ValueError: Se `limit < 1` o `window_ms < 1`.
        """
        if limit < 1:
            raise ValueError(f"limit deve essere almeno 1, ricevuto {limit}.")
        if window_ms < 1:
            raise ValueError(f"window_ms deve essere almeno 1, ricevuto {window_ms}.")

        self.buckets[name] = (limit, window_ms)

    async def ping(self) -> bool | None:
        """Verifica connettività a Redis (no side-effect sui bucket)."""
        return await cast(Awaitable[bool], self.redis.ping())

    async def peek(self, *limiter_names: str) -> dict[str, int]:
        """Legge gli slot disponibili senza consumarli né estendere il TTL.

        Args:
            *limiter_names: Nomi dei limiter da ispezionare.

        Returns:
            dict[str, int]: Mappa `{nome: slot_disponibili}`.

        Raises:
            KeyError: Se un limiter non è registrato.
        """
        unique_names = list(dict.fromkeys(limiter_names))
        if not unique_names:
            return {}

        keys: list[str] = list()
        windows: list[int] = list()
        limits: list[int] = list()
        for name in unique_names:
            if name not in self.buckets:
                raise KeyError(f"Bucket '{name}' non registrato.")
            limit, window = self.buckets[name]
            keys.append(f"{self.prefix}{name}")
            windows.append(window)
            limits.append(limit)

        raw = cast(list, await self._peek_script(keys=keys, args=windows + limits))

        result: dict[str, int] = {}
        for i in range(0, len(raw), 2):
            clean_name = _as_str(raw[i]).removeprefix(self.prefix)
            result[clean_name] = _as_int(raw[i + 1])
        return result

    async def acquire(self, *limiter_names: str, requested: int = 1) -> dict[str, int]:
        """Tenta l'acquisizione atomica di token da molteplici limitatori contemporaneamente.

        Se uno qualsiasi dei limitatori richiesti non dispone di spazio sufficiente,
        nessun token viene consumato da alcun bucket e la chiamata viene messa in
        attesa asincrona fino al ripristino del bucket più vincolante.

        Args:
            *limiter_names (str): Nomi dei limitatori precedentemente registrati tramite `add_limiter`.
            requested (int, optional): Quantità di token da consumare su ciascun bucket. Default a 1.

        Returns:
            dict[str, int]: Dizionario contenente le chiamate rimanenti per ciascun limiter
                specificato nella forma `{"nome_limiter": chiamate_rimanenti}`.

        Raises:
            KeyError: Se uno dei nomi specificati in `limiter_names` non è stato registrato.
            ValueError: Se `requested` è negativo o supera il `limit` di uno dei bucket richiesti.
        """


        if requested < 0:
            raise ValueError(f"requested non può essere negativo, ricevuto {requested}.")
        elif requested == 0:
            # Shortcut: zero richieste non consuma nulla, restituisce lo stato attuale
            return await self.peek(*limiter_names)

        # Prepariamo le liste per lo script Lua
        unique_names = list(dict.fromkeys(limiter_names))  # Rimuove duplicati mantenendo l'ordine
        if not unique_names:
            return dict()

        keys: list[str] = list()
        windows: list[int] = list()
        limits: list[int] = list()
        for name in unique_names:
            if name not in self.buckets:
                raise KeyError(f"Bucket '{name}' non registrato.")

            limit, window = self.buckets[name]
            if requested > limit:
                raise ValueError(
                    f"requested ({requested}) supera il limite del bucket '{name}'({limit}).")
            keys.append(f"{self.prefix}{name}")
            windows.append(window)
            limits.append(limit)

        # Generiamo gli UUID in Python per evitare randomness nello script Lua
        uuids: list[str] = [uuid.uuid4().hex for _ in range(requested)]
        args: list = [requested] + windows + limits + uuids
        while True:
            result = cast(tuple, await self._lua_script(keys=keys, args=args))
            
            if result[0] == 1:
                # Successo! Ricostruiamo il dizionario dai risultati (chiave, valore, chiave, valore...)
                raw_map = cast(list[str | bytes], result[1])
                remaining_map: dict[str, int] = {}
                for i in range(0, len(raw_map), 2):
                    # Puliamo il prefisso per restituire solo il nome originale al chiamante
                    clean_name = _as_str(raw_map[i]).removeprefix(self.prefix)
                    remaining_map[clean_name] = _as_int(raw_map[i+1])

                
                logger.debug("Acquisizione atomica success: %s", remaining_map)
                return remaining_map
            else:
                # Fallimento su uno o più bucket. Nessun token consumato.
                wait_s = _with_jitter(_as_int(cast(int | bytes, result[1])) / 1000.0, max_perc=10, cap_sec=self._jitter_cap_sec)
                logger.debug("Rate limit hit su bucket multipli. Attesa: %.3f s", wait_s)
                await asyncio.sleep(wait_s)


class TokenBucketManager:
    """Manager Atomico Multi-Bucket basato su algoritmo Token Bucket.

    Permette di acquisire contemporaneamente permessi su molteplici Token Bucket
    (es. limite IP + limite endpoint) in modo **strettamente atomico**. Se anche
    un solo bucket non possiede token sufficienti, nessuno dei bucket viene consumato,
    e la chiamata attende il ripristino del bucket più vincolante (all-or-nothing).

    Attributes:
        redis (redis.Redis): Client asincrono Redis.
        exchange (str): Nome dell'exchange usato per il namespace delle chiavi.
        prefix (str): Prefisso Redis con Hashtag `{exchange}` per garantire l'allocazione
            sullo stesso nodo in configurazioni Redis Cluster.
        buckets (dict[str, tuple[float, int]]): Mappa dei bucket registrati
            `nome -> (rate, capacity)`.
    """
    
    def __init__(self, redis_client: redis.Redis, exchange: str, *, jitter_cap_sec: float = 0.02):
        """Inizializza il TokenBucketManager Atomico.

        Args:
            redis_client (redis.Redis): Client asincrono Redis.
            exchange (str): Nome identificativo dell'exchange usato come hash tag
                nel prefisso delle chiavi Redis.
            jitter_cap_sec (float, optional): Jitter massimo in secondi aggiunto alle attese
                su rate limit hit (>= 0). Default a 0.02.

        Raises:
            ValueError: Se `exchange` contiene `'{'` o `'}'` oppure `jitter_cap_sec < 0`.
        """
        self.redis = redis_client
        self.exchange = exchange

        if '{' in exchange or '}' in exchange:
            raise ValueError(f"exchange non può contenere '{{' o '}}': {exchange!r}")
        # Hash Tag {exchange} obbligatorio per l'atomicità multi-key su Redis Cluster.
        self.prefix = f"{{{self.exchange}}}:token_bucket:"

        # Mappa locale della configurazione: name -> (rate, capacity)
        self.buckets: dict[str, tuple[float, int]] = {}
        if jitter_cap_sec < 0:
            raise ValueError(f"jitter_cap_sec non può essere negativo, ricevuto {jitter_cap_sec}.")
        self._jitter_cap_sec = jitter_cap_sec

        # Script Lua Unificato: Valuta N Token Bucket atomicamente
        self._lua_script = self.redis.register_script("""
            local n = #KEYS
            local redis_time = redis.call('TIME')
            -- redis_time[1] = secondi, redis_time[2] = microsecondi
            local now = tonumber(redis_time[1]) + (tonumber(redis_time[2]) / 1000000.0)
            local requested = tonumber(ARGV[1])

            -- Struttura ARGV:
            -- 1: requested
            -- 2 .. n+1: rate per ogni chiave
            -- n+2 .. 2n+1: capacity per ogni chiave

            local max_wait_sec = 0
            local can_proceed = true
            local current_available = {}

            -- FASE 1: Dry-Run (Controllo disponibilità senza modificare)
            for i = 1, n do
                local key = KEYS[i]
                local rate = tonumber(ARGV[1 + i])
                local capacity = tonumber(ARGV[1 + n + i])
                
                -- HMGET per leggere token residui e ultimo riempimento
                local bucket_data = redis.call('HMGET', key, 'tokens', 'last_refill')
                local tokens = tonumber(bucket_data[1])
                local last_refill = tonumber(bucket_data[2])
                
                -- Inizializzazione lazy se la chiave non esiste
                if not tokens or not last_refill then
                    tokens = capacity
                    last_refill = now
                end
                
                local elapsed = math.max(0, now - last_refill)
                local available = math.min(capacity, tokens + (elapsed * rate))
                current_available[i] = available
                
                if available < requested then
                    can_proceed = false
                    local wait_sec = (requested - available) / rate
                    if wait_sec > max_wait_sec then
                        max_wait_sec = wait_sec
                    end
                end
            end

            -- Se anche un solo bucket fallisce, abortiamo e restituiamo l'attesa.
            -- Usiamo tostring() per evitare perdite di precisione in virgola mobile verso Python.
            if not can_proceed then
                return {0, string.format("%.6f", max_wait_sec)}
            end

            -- FASE 2: Commit (Sottraiamo token da tutti i bucket)
            local remaining_map = {}
            for i = 1, n do
                local key = KEYS[i]
                local rate = tonumber(ARGV[1 + i])
                local capacity = tonumber(ARGV[1 + n + i])
                
                local new_tokens = current_available[i] - requested
                
                -- Aggiornamento stato
                redis.call('HSET', key, 'tokens', tostring(new_tokens), 'last_refill', string.format("%.6f", now))
                
                -- TTL di pulizia: il tempo (in secondi) per rigenerare tutti i token + 2s di margine
                local ttl_sec = math.ceil(capacity / rate) + 2
                redis.call('EXPIRE', key, ttl_sec)
                
                table.insert(remaining_map, key)
                table.insert(remaining_map, tostring(new_tokens))
            end

            return {1, remaining_map}
        """)

        self._peek_script = self.redis.register_script("""
            local n = #KEYS
            local redis_time = redis.call('TIME')
            local now = tonumber(redis_time[1]) + (tonumber(redis_time[2]) / 1000000.0)

            -- ARGV: 1..n rate, n+1..2n capacity
            local result = {}
            for i = 1, n do
                local key = KEYS[i]
                local rate = tonumber(ARGV[i])
                local capacity = tonumber(ARGV[n + i])

                local bucket_data = redis.call('HMGET', key, 'tokens', 'last_refill')
                local tokens = tonumber(bucket_data[1])
                local last_refill = tonumber(bucket_data[2])

                local available
                if not tokens or not last_refill then
                    available = capacity
                else
                    local elapsed = math.max(0, now - last_refill)
                    available = math.min(capacity, tokens + (elapsed * rate))
                end

                table.insert(result, key)
                table.insert(result, tostring(available))
            end
            return result
        """)

    def add_bucket(self, name: str, rate: float, capacity: int) -> None:
        """Registra una regola Token Bucket all'interno del Manager.

        Args:
            name (str): Nome identificativo della regola.
            rate (float): Tasso di ricarica dei token al secondo (> 0).
            capacity (int): Capacità massima del secchio (burst consentito, >= 1).

        Raises:
            ValueError: Se `rate <= 0` o `capacity < 1`.
        """
        if rate <= 0:
            raise ValueError(f"rate deve essere > 0, ricevuto {rate}.")
        if capacity < 1:
            raise ValueError(f"capacity deve essere almeno 1, ricevuto {capacity}.")

        self.buckets[name] = (rate, capacity)

    async def ping(self) -> bool:
        """Verifica la connettività verso l'istanza Redis sottostante.

        Returns:
            bool: `True` se Redis risponde al comando `PING`.
        """
        return await cast(Awaitable[bool], self.redis.ping())

    async def peek(self, *bucket_names: str) -> dict[str, float]:
        """Legge i token attualmente disponibili senza consumarli né estendere il TTL.

        Args:
            *bucket_names: Nomi dei bucket da ispezionare.

        Returns:
            dict[str, float]: Mappa `{nome: token_disponibili}` (valori possono essere
                frazionari, poiché il refill è continuo).

        Raises:
            KeyError: Se un bucket non è registrato.
        """
        unique_names = list(dict.fromkeys(bucket_names))
        if not unique_names:
            return {}

        keys: list[str] = list()
        rates: list[float] = list()
        capacities: list[int] = list()
        for name in unique_names:
            if name not in self.buckets:
                raise KeyError(f"Bucket '{name}' non registrato.")
            rate, capacity = self.buckets[name]
            keys.append(f"{self.prefix}{name}")
            rates.append(rate)
            capacities.append(capacity)

        raw = cast(list, await self._peek_script(keys=keys, args=rates + capacities))

        result: dict[str, float] = {}
        for i in range(0, len(raw), 2):
            clean_name = _as_str(raw[i]).removeprefix(self.prefix)
            result[clean_name] = _as_float(raw[i + 1])
        return result

    async def acquire(self, *bucket_names: str, requested: int = 1,) -> dict[str, float]:
        """Tenta l'acquisizione atomica di token da molteplici secchi contemporaneamente.

        Se uno qualsiasi dei bucket richiesti non possiede token sufficienti,
        nessun token viene scalato. La chiamata attende asincronamente il tempo
        necessario al ripristino del secchio più scarico.

        Args:
            *bucket_names (str): Nomi dei bucket precedentemente registrati.
            requested (int, optional): Quantità di token da consumare su ciascun bucket. Default a 1.

        Returns:
            dict[str, float]: Mappa contenente il numero di token rimanenti per ciascun
                bucket (es. `{"endpoint_candles": 4.5, "global": 18.2}`).

        Raises:
            KeyError: Se viene richiesto un bucket non preventivamente registrato.
            ValueError: Se `requested` è negativo o supera la `capacity` di uno dei bucket richiesti.
        """
        if requested < 0:
            raise ValueError(f"requested non può essere negativo, ricevuto {requested}.")
        elif requested == 0:
            # Shortcut: zero richieste non consuma nulla, restituisce lo stato attuale
            return await self.peek(*bucket_names)

        unique_names = list(dict.fromkeys(bucket_names))   # oppure list(set(bucket_names))
        if not unique_names:
            return dict()

        keys: list[str] = list()
        rates: list[float] = list()
        capacities: list[int] = list()

        for name in unique_names:
            if name not in self.buckets:
                raise KeyError(f"Bucket '{name}' non registrato.")
            
            rate, capacity = self.buckets[name]
            if requested > capacity:
                raise ValueError(
                    f"requested ({requested}) supera la capacità del bucket '{name}' ({self.buckets[name][1]}).")
            keys.append(f"{self.prefix}{name}")
            rates.append(rate)
            capacities.append(capacity)

        args = [requested] + rates + capacities
        while True:
            result = cast(tuple, await self._lua_script(keys=keys, args=args))

            if result[0] == 1:
                # Acquisizione riuscita
                raw_map = cast(list[str | bytes], result[1])
                remaining_map: dict[str, float] = {}
                for i in range(0, len(raw_map), 2):
                    clean_name = _as_str(raw_map[i]).removeprefix(self.prefix)
                    # Convertiamo in float poiché il bucket genera frazioni di token
                    remaining_map[clean_name] = _as_float(raw_map[i+1])
                
                logger.debug("TokenBucketManager acquisizione atomica: %s", remaining_map)
                return remaining_map
            else:
                wait_sec = max(_as_float(cast(str | bytes, result[1])), 0.001)
                # Fallimento (Rate limit). Estraggo e converto il wait_sec restituito dallo script.
                wait_sec = _with_jitter(wait_sec, max_perc=10, cap_sec=self._jitter_cap_sec)
                logger.debug("TokenBucket limit hit. Attesa %.3f sec (all-or-nothing).", wait_sec)
                await asyncio.sleep(wait_sec)


class LocalSlidingWindow:
    """Throttle in-memory ad alta frequenza per la singola connessione WebSocket.

    Sfrutta una `collections.deque` a dimensione fissa (`maxlen`) per tracciare i timestamp
    degli invii in tempo $O(1)$ senza necessità di cicli iterativi di pulizia.

    Attributes:
        capacity (int): Numero massimo di messaggi pervenuti consentiti nella finestra.
        window_sec (float): Ampiezza della finestra di controllo espressa in secondi.
        name (str): Identificativo dell'istanza utile nei log di debug.
    """

    def __init__(self, capacity: int = 10, window_sec: float = 1.0, name: str = "SlidingWindow",
                 *, jitter_cap_sec: float = 0.002):
        """Inizializza la finestra scorrevole locale in-memory.

        Args:
            capacity (int, optional): Messaggi massimi inviabili nella finestra (>= 1). Default a 10.
            window_sec (float, optional): Durata della finestra in secondi (> 0). Default a 1.0.
            name (str, optional): Nome dell'istanza per il logging. Default a `"SlidingWindow"`.
            jitter_cap_sec (float, optional): Jitter massimo in secondi aggiunto alle attese
                in caso di saturazione (>= 0). Default a 0.002.

        Raises:
            ValueError: Se `capacity < 1`, `window_sec <= 0` o `jitter_cap_sec < 0`.
        """
        self.capacity = capacity
        self.window_sec = window_sec
        self.name = name

        if capacity < 1:
            raise ValueError(f"capacity deve essere almeno 1, ricevuto {capacity}.")
        if window_sec <= 0:
            raise ValueError(f"window_sec deve essere > 0, ricevuto {window_sec}.")

        # maxlen è il trucco: se la coda è piena, un nuovo append butta fuori il primo in automatico
        self._timestamps: deque[float] = deque(maxlen=capacity)
        #: Coda circolare a dimensione fissa contenente i timestamp (monotonic) delle richieste eseguite.
        
        self._lock: asyncio.Lock = asyncio.Lock()
        #: Lock asincrono per prevenire race condition durante la verifica e l'aggiunta di nuovi timestamp.

        if jitter_cap_sec < 0:
            raise ValueError(f"jitter_cap_sec non può essere negativo, ricevuto {jitter_cap_sec}.")
        self._jitter_cap_sec = jitter_cap_sec
    
    async def ping(self) -> None:
        """No-op: il fallback locale non ha connettività da verificare."""
        return None

    async def peek(self) -> int:
        """Ritorna gli slot disponibili senza rimuovere timestamp scaduti."""
        async with self._lock:
            now = time.monotonic()
            cutoff = now - self.window_sec
            valid = sum(1 for ts in self._timestamps if ts > cutoff)
            return self.capacity - valid

    async def acquire(self, requested: int = 1) -> int:
        """Regola il flusso d'uscita dei messaggi sospendendo l'esecuzione se saturo.

        Garantisce l'accesso sequenziale tramite un `asyncio.Lock`. Se la coda interna è piena
        ed il messaggio più vecchio è stato registrato meno di `window_sec` secondi fa, il task
        attende la differenza temporale (con jitter) rilasciando il lock durante lo sleep.

        Args:
            requested (int, optional): Numero di slot da acquisire nella finestra. Default a 1.

        Returns:
            int: Numero di slot residui disponibili nella finestra dopo l'acquisizione.

        Raises:
            ValueError: Se `requested` è negativo o supera `capacity`.
        """
        if requested < 0:
            raise ValueError(f"requested non può essere negativo, ricevuto {requested}.")
        elif requested > self.capacity:
            raise ValueError(
                f"requested ({requested}) supera la capacità ({self.capacity}).")
        elif requested == 0:
            # Shortcut: zero richieste non consuma nulla, restituisce lo stato attuale
            return await self.peek()

        while True:
            async with self._lock:
                now = time.monotonic()
                ok, wait = self._check_under_lock(now, requested)

                # Se la coda non è piena, acquisisco il token ed esco
                if ok:
                    self._commit_under_lock(now, requested)
                    return self.remaining()

            wait = _with_jitter(wait, max_perc=100, cap_sec=self._jitter_cap_sec)
            logger.debug("[%s] Saturo (%d/%d, %.2fs). Attesa %.3fs.",
                         self.name, len(self._timestamps), self.capacity,
                         self.window_sec, wait)
            # Lock rilasciato: gli altri task possono valutare la propria attesa
            await asyncio.sleep(wait)

    def _check_under_lock(self, now: float, requested: int) -> tuple[bool, float]:
        """Dry-run. Ritorna (ok, wait_sec). Assume lock acquisito.

        Effetto collaterale: rimuove i timestamp scaduti (pulizia idempotente).
        """
        cutoff = now - self.window_sec
        removed = 0
        while self._timestamps and self._timestamps[0] <= cutoff:
            self._timestamps.popleft()
            removed += 1

        if removed:
            logger.debug("[%s] Finestra scorsa. Coda: %d/%d", self.name, len(self._timestamps), self.capacity)

        if len(self._timestamps) + requested <= self.capacity:
            return True, 0.0

        excess = len(self._timestamps) + requested - self.capacity
        idx = excess - 1
        if idx < len(self._timestamps):
            wait = (self._timestamps[idx] + self.window_sec) - now
        else:
            wait = self.window_sec
        return False, max(wait, 0.001)

    def _commit_under_lock(self, now: float, requested: int) -> None:
        """Consuma `requested` slot. Assume lock acquisito e check già passato."""
        for _ in range(requested):
            self._timestamps.append(now)
        logger.debug("[%s] Token acquisito. Coda: %d/%d", self.name, len(self._timestamps), self.capacity)

    def locked(self) -> asyncio.Lock:
        """Ritorna il lock interno per coordinamento multi-bucket (ADR-0009)."""
        return self._lock

    def remaining(self) -> int:
        """Slot residui dopo l'ultimo commit. Solo per introspezione."""
        return self.capacity - len(self._timestamps)


class LocalFixedWindow:
    """Throttle in-memory a Finestra Fissa per limiti a bassa frequenza e lunga durata.

    Studiato per controlli a bassa frequenza (es. massimo 240 iscrizioni ai canali per ora).
    Implementa un meccanismo di reset pigro (Lazy Reset) per azzerare i contatori senza
    necessità di task background continui.

    Non implementa `RateLimiterProtocol`: usato solo per throttling locale diretto (subscribe WS),
    non componibile con `ResilientRateLimiter`.

    Attributes:
        capacity (int): Numero massimo di azioni permesse nella finestra temporale.
        window_sec (float): Durata della finestra temporale espressa in secondi.
        name (str): Nome identificativo dell'istanza nei log.
    """

    def __init__(self, capacity: int, window_sec: float, name: str = "FixedWindow"):
        """Inizializza il contatore a finestra fissa in-memory.

        Args:
            capacity (int): Capacità massima del contatore prima del blocco (>= 1).
            window_sec (float): Ampiezza della finestra temporale in secondi (> 0, es. 3600 per 1h).
            name (str, optional): Nome dell'istanza per il logging. Default a "FixedWindow".

        Raises:
            ValueError: Se `capacity < 1` o `window_sec <= 0`.
        """
        self.capacity: int = capacity
        self.window_sec: float = window_sec
        self.name: str = name

        if capacity < 1:
            raise ValueError(f"capacity deve essere almeno 1, ricevuto {capacity}.")
        if window_sec <= 0:
            raise ValueError(f"window_sec deve essere > 0, ricevuto {window_sec}.")

        self._count: int = 0
        #: Contatore delle azioni/richieste accumulate all'interno della finestra corrente.

        self._window_start: float = time.monotonic()
        #: Timestamp (monotonic) dell'inizio della finestra corrente per la gestione del lazy reset.

        self._lock: asyncio.Lock = asyncio.Lock()
        #: Lock asincrono per prevenire race condition sul controllo, l'incremento e il reset del contatore.

    async def ping(self) -> None:
        """No-op: il fallback locale non ha connettività da verificare."""
        return None

    async def peek(self) -> int:
        """Ritorna i token disponibili senza modificare il contatore."""
        async with self._lock:
            now = time.monotonic()
            if now - self._window_start >= self.window_sec:
                return self.capacity
            return self.capacity - self._count

    async def check_and_acquire(self, amount: int = 1) -> bool:
        """Verifica la disponibilità di token ed eventuale incremento del contatore.

        Esegue un reset pigro se il tempo trascorso dall'inizio della finestra supera `window_sec`.
        A differenza dei limiter bloccanti, questo metodo **non** effettua `sleep`, ma
        restituisce immediatamente un booleano esplicito.

        Args:
            amount (int, optional): Quantità di token da registrare. Default a 1.

        Returns:
            bool: `True` se l'operazione è stata autorizzata ed allocata, `False` se il
                limite massimo della finestra verrebbe superato.

        Raises:
            ValueError: Se `amount` è negativo o supera `capacity`.
        """
        if amount < 0:
            raise ValueError(f"amount non può essere negativo, ricevuto {amount}.")
        elif amount > self.capacity:
            raise ValueError(
                f"amount ({amount}) supera la capacità ({self.capacity}).")
        elif amount == 0:
            # Shortcut: zero richieste non consuma nulla, restituisce lo stato attuale
            return True
        
        async with self._lock:
            now = time.monotonic()
            
            # Reset della finestra se è passato il tempo previsto
            if now - self._window_start >= self.window_sec:
                logger.debug(
                    "[%s] Finestra di %.1fs scaduta. Reset contatore (era: %d/%d).",
                    self.name,
                    self.window_sec,
                    self._count,
                    self.capacity,
                )
                self._count = 0
                self._window_start = now
            
            # Controlla se la richiesta sfora il limite
            if self._count + amount > self.capacity:
                logger.debug( "[%s] Richiesta di %d token RIFIUTATA. Supererebbe il limite (%d + %d > %d).",
                    self.name, amount, self._count, amount, self.capacity,)
                return False
            
            self._count += amount
            logger.debug("[%s] Acquisiti %d token. Utilizzo attuale finestra: %d/%d",
                self.name, amount, self._count, self.capacity,)
            return True


class LocalTokenBucket:
    """Implementazione in-memory dell'algoritmo Token Bucket per rate limiting locale.

    Utilizzato come fallback isolato e privo di dipendenze quando l'infrastruttura
    centralizzata (Redis) risulta irraggiungibile. Mantiene lo stato dei token in-memory,
    regolato da un lock asincrono per garantire la thread-safety all'interno dello stesso
    event loop.

    Attributes:
        rate (float): Tasso di ricarica continuo, espresso in token al secondo.
        capacity (int): Capienza massima del bucket (rappresenta il burst consentito).
        name (str): Identificativo logico del bucket per scopi di logging e tracciabilità.
    """

    def __init__(self, rate: float, capacity: int, name: str = "TokenBucket",
                 *, jitter_cap_sec: float = 0.005) -> None:
        """Inizializza il bucket locale validando i parametri di rate e capacità.

        Args:
            rate (float): Numero di token rigenerati al secondo (> 0).
            capacity (int): Numero massimo di token accumulabili (>= 1).
            name (str, optional): Nome del bucket per il logging. Default a `"TokenBucket"`.
            jitter_cap_sec (float, optional): Jitter massimo in secondi aggiunto alle attese
                in caso di esaurimento token (>= 0). Default a 0.005.

        Raises:
            ValueError: Se `rate <= 0`, `capacity < 1` o `jitter_cap_sec < 0`.
        """
        if rate <= 0:
            raise ValueError(f"rate deve essere > 0, ricevuto {rate}.")
        if capacity < 1:
            raise ValueError(f"capacity deve essere >= 1, ricevuto {capacity}.")

        self.rate = rate
        self.capacity = capacity
        self.name = name
        
        self._tokens = float(capacity)
        #: Conteggio istantaneo dei token attualmente disponibili nel bucket.
        
        self._last_refill: float = time.monotonic()
        #: Timestamp (monotonic) dell'ultimo refill dei token.
        
        self._lock: asyncio.Lock = asyncio.Lock()
        #: Lock asincrono per prevenire race condition su _tokens e _last_refill.

        if jitter_cap_sec < 0:
            raise ValueError(f"jitter_cap_sec non può essere negativo, ricevuto {jitter_cap_sec}.")
        self._jitter_cap_sec = jitter_cap_sec
    
    async def ping(self) -> None:
            """No-op: il fallback locale non ha connettività da verificare."""
            return None

    async def peek(self) -> float:
        """Ritorna i token disponibili con refill calcolato, senza consumare."""
        async with self._lock:
            now = time.monotonic()
            elapsed = now - self._last_refill
            calculated_tokens = self._tokens + elapsed * self.rate
            return min(float(self.capacity), calculated_tokens)

    async def acquire(self, requested: int = 1) -> float:
        """Acquisisce in modo asincrono la quantità di token richiesta.

        Se i token disponibili nel bucket non sono sufficienti, il metodo sospende l'esecuzione
        (`asyncio.sleep`) per il tempo necessario alla rigenerazione della quota mancante,
        rilasciando il lock durante l'attesa.

        Args:
            requested (int, optional): Numero di token da acquisire. Default a 1.

        Returns:
            float: Numero di token residui nel bucket dopo il consumo.

        Raises:
            ValueError: Se `requested` è negativo o se supera la capacità totale (`capacity`)
                del bucket, rendendo l'acquisizione strutturalmente impossibile.
        """
        if requested < 0:
            raise ValueError(f"requested non può essere negativo, ricevuto {requested}.")
        elif requested > self.capacity:
            raise ValueError(
                f"requested ({requested}) supera la capacità ({self.capacity}): "
                "il bucket non potrà mai soddisfarla.")
        elif requested == 0:
            # Shortcut: zero richieste non consuma nulla, restituisce lo stato attuale
            return await self.peek()

        while True:
            async with self._lock:
                now = time.monotonic()
                ok, wait = self._check_under_lock(now, requested)
                if ok:
                    self._commit_under_lock(requested)
                    return self.remaining()

            wait = _with_jitter(wait, max_perc=100, cap_sec=self._jitter_cap_sec)
            logger.debug(
                "[%s] Rate locale esaurito. Attesa %.3fs per %d token "
                "(disponibili: %.2f/%d).",
                self.name, wait, requested, self._tokens, self.capacity,
            )

            await asyncio.sleep(wait)

    def _check_under_lock(self, now: float, requested: int) -> tuple[bool, float]:
        """Dry-run + refill. Ritorna (ok, wait_sec). Assume lock acquisito.

        Effetto collaterale: aggiorna `_tokens` e `_last_refill` (refill idempotente).
        """
        elapsed = now - self._last_refill
        self._tokens = min(float(self.capacity), self._tokens + elapsed * self.rate)
        self._last_refill = now

        if self._tokens >= requested:
            return True, 0.0

        wait = (requested - self._tokens) / self.rate
        return False, wait

    def _commit_under_lock(self, requested: int) -> None:
        """Consuma `requested` token. Assume lock acquisito e check già passato."""
        self._tokens -= requested
        logger.debug("[%s] Token locali acquisiti: %d. Disponibili: %.2f/%d",
            self.name, requested, self._tokens, self.capacity,)

    def locked(self) -> asyncio.Lock:
        """Ritorna il lock interno per coordinamento multi-bucket (ADR-0009)."""
        return self._lock

    def remaining(self) -> float:
        """Token residui dopo l'ultimo commit. Solo per introspezione."""
        return self._tokens

class ResilientRateLimiter[T]:
    """Wrapper di composizione per il rate limiting con pattern Circuit Breaker integrato.

    Instrada le richieste primariamente verso il rate limiter distribuito (`primary`).
    Se il primary solleva un errore di infrastruttura (`redis.RedisError`), il circuito passa
    in stato *degraded* (aperto) per un intervallo temporale `cooldown_sec`, dirottando
    trasparentemente tutte le chiamate successive sul componente di `fallback` in-memory.

    Attributes:
        primary (RateLimiterProtocol[T]): Rate limiter principale centralizzato
            (es. `RedisTokenBucket`) il cui metodo `acquire` ritorna `T`.
        fallback (RateLimiterProtocol[T]): Rate limiter secondario locale
            (es. `LocalTokenBucket`) il cui metodo `acquire` ritorna `T`.
        cooldown_sec (float): Finestra temporale di degradazione (in secondi) prima di ritentare il primary.
    """

    def __init__(self, primary: RateLimiterProtocol[T], fallback: RateLimiterProtocol[T], cooldown_sec: float = 5.0):
        """Inizializza il wrapper di resilienza.

        Il `primary` e il `fallback` devono avere un metodo `acquire` che ritorni
        lo stesso tipo di output `T`.

        Args:
            primary (RateLimiterProtocol[T]): Istanza del rate limiter distribuito primario.
            fallback (RateLimiterProtocol[T]): Istanza del rate limiter locale da usare come fallback.
            cooldown_sec (float, optional): Durata in secondi dello stato di degradazione. Default a 5.0.

        Raises:
            ValueError: Se `cooldown_sec` è negativo.
        """
        if cooldown_sec < 0:
            raise ValueError("cooldown_sec non può essere negativo.")
        self.primary = primary
        self.fallback = fallback
        self.cooldown_sec = cooldown_sec

        self._degraded_until: float = 0.0
        #: Timestamp (float) monotonic che indica il limite temporale
        # dello stato di circuito aperto (degraded mode).
        self._probing = False   # ← nuovo, serve per fare da sonda

    def _is_degraded(self, now: float) -> bool:
        """Funzione helper che valuta se il circuito è degradato"""
        return self._degraded_until > 0.0 and now < self._degraded_until

    async def ping(self) -> bool | None:
        """Verifica la connettività verso il rate limiter primario.

        Se il circuito è aperto (degraded), ritorna `None` senza interrogare il primary.
        In caso contrario, tenta di pingare il primary; se questo solleva un errore
        di infrastruttura (`redis.RedisError`), ritorna `None`.

        Returns:
            bool | None: `True` se il primary risponde, `None` se il circuito è degradato
        """
        if self._is_degraded(now=time.monotonic()):
            return await self.fallback.ping()
        try:
            return await self.primary.ping()
        except redis.RedisError:
            return await self.fallback.ping()

    async def peek(self, *args, **kwargs) -> T:
        """Legge lo stato corrente senza consumare quote né estendere il TTL.

        Preferisce il `primary` (fonte di verità distribuita). Se il circuito è aperto
        o il `primary` solleva `redis.RedisError`, interroga il `fallback` locale. Non
        altera lo stato del circuit breaker.

        Args:
            *args (Any): Argomenti posizionali inoltrati al metodo `peek` sottostante.
            **kwargs (Any): Argomenti nominali inoltrati al metodo `peek` sottostante.

        Returns:
            T: Stato residuo restituito dal limiter interrogato.
        """
        if self._is_degraded(now=time.monotonic()):
            return await self.fallback.peek(*args, **kwargs)
        try:
            return await self.primary.peek(*args, **kwargs)
        except redis.RedisError:
            return await self.fallback.peek(*args, **kwargs)

    async def acquire(self, *args, **kwargs) -> T:
        """Esegue l'acquisizione delle quote dal limiter attivo.

        Sottopone l'operazione al `fallback` se il circuito è aperto (in stato degraded).
        In caso contrario tenta l'acquisizione dal `primary`; qualora questo sollevi
        un `redis.RedisError`, apre il circuito per la durata di `cooldown_sec` e
        ripiega sul `fallback`.

        Args:
            *args (Any): Argomenti posizionali inoltrati al metodo `acquire` sottostante.
            **kwargs (Any): Argomenti chiave/valore inoltrati al metodo `acquire` sottostante.

        Returns:
            T: Il risultato restituito dall'operazione `acquire` (es. remaining o dizionario di stato).
        """
        # 1. Cooldown attivo → fallback immediato
        if self._is_degraded(now=time.monotonic()):
            return await self.fallback.acquire(*args, **kwargs)

        # 2. Circuito half-open (cooldown scaduto) → una sola sonda su primary
        if self._degraded_until > 0.0:
            
            # Qualcuno sta già sondando, uso il fallback
            if self._probing:
                return await self.fallback.acquire(*args, **kwargs)

            # 3. Divento io la sonda
            self._probing = True
            try:
                await self.primary.ping()
            except redis.RedisError as e:
                logger.debug("Rate limiter: probe fallito, degraded per altri %.1fs. Causa: %s",
                 self.cooldown_sec, e)
                self._degraded_until = time.monotonic() + self.cooldown_sec
                return await self.fallback.acquire(*args, **kwargs)

            # successo: chiudo il circuito
            else:
                logger.info("Rate limiter: primary recuperato, circuito chiuso.")
                self._degraded_until = 0.0
            finally:
                self._probing = False

        # 4. Circuito chiuso (stato normale) → chiamate concorrenti libere su primary
        try:
            return await self.primary.acquire(*args, **kwargs)
        # Ci sono problemi, apriamo il circuito!
        except redis.RedisError as e:
            logger.warning("Rate limiter: primary irraggiungibile, degraded mode per %.1fs. Causa: %s",
                self.cooldown_sec, e,)
            self._degraded_until = time.monotonic() + self.cooldown_sec
            return await self.fallback.acquire(*args, **kwargs)

    @property
    def cb_state(self) -> dict[str, Any]:
        """Snapshot del CB rate limiter (semantica fallback).

        Returns:
            {"state": "closed"|"degraded"|"probing",
             "degraded_remaining_sec": float}
        """
        now = time.monotonic()
        degraded_reamining_sec: float = 0.0
        if self._degraded_until > now:
            state = "degraded"
            degraded_reamining_sec = round(self._degraded_until - now, 1)
        elif self._degraded_until > 0:
            state = "probing"
        else:
            state = "closed"
        return {
            "state": state,
            "degraded_remaining_sec": degraded_reamining_sec,
        }

# factory functions

def _validate_scaling(expected_workers: int, safety_factor: float) -> None:
    """Valida i parametri di ripartizione del carico per i limiter di fallback.

    Args:
        expected_workers (int): Numero totale di worker concorrenti stimati (>= 1).
        safety_factor (float): Fattore conservativo in `(0.0, 1.0]`.

    Raises:
        ValueError: Se `expected_workers < 1` o `safety_factor` non è in `(0, 1]`.
    """
    if expected_workers < 1:
        raise ValueError(f"expected_workers deve essere >= 1, ricevuto {expected_workers}.")
    if not (0.0 < safety_factor <= 1.0):
        raise ValueError(f"safety_factor deve essere in (0, 1], ricevuto {safety_factor}.")

def _validate_jitter(jitter_cap_sec: float, local_jitter_cap_sec: float) -> None:
    """Valida i limiti massimi di jitter per i limiter primario e di fallback.

    Args:
        jitter_cap_sec (float): Jitter massimo in secondi per il limiter primario (>= 0).
        local_jitter_cap_sec (float): Jitter massimo in secondi per il limiter locale
            di fallback (>= 0).

    Raises:
        ValueError: Se `jitter_cap_sec < 0` o `local_jitter_cap_sec < 0`.
    """
    if jitter_cap_sec < 0:
        raise ValueError(f"jitter_cap_sec non può essere negativo, ricevuto {jitter_cap_sec}.")
    if local_jitter_cap_sec < 0:
        raise ValueError(f"local_jitter_cap_sec non può essere negativo, ricevuto {local_jitter_cap_sec}.")


def _scaled_rate(rate: float, safety_factor: float, expected_workers: int) -> float:
    """Calcola il rate per singolo worker applicando il fattore di sicurezza.

    Nota:
        Si assume che i parametri siano già stati validati tramite `_validate_scaling`.

    Args:
        rate (float): Rate nominale complessivo consentito dall'exchange.
        safety_factor (float): Quota percentuale di sicurezza in `(0, 1]` (es. 0.8 per 80%).
        expected_workers (int): Numero totale di processi/worker concorrenti stimati (> 0).

    Returns:
        float: Tasso massimo calcolato per la singola istanza locale.

    Raises:
        ZeroDivisionError: Se `expected_workers == 0`.
    """
    return rate * safety_factor / expected_workers

def _scaled_capacity(capacity: int, safety_factor: float, expected_workers: int) -> int:
    """Calcola la capacità di burst per il fallback locale, garantendo almeno 1 unità.

    Nota:
        Si assume che i parametri siano già stati validati tramite `_validate_scaling`.

    Args:
        capacity (int): Capacità nominale globale del bucket.
        safety_factor (float): Fattore conservativo in `(0, 1]`.
        expected_workers (int): Numero totale di worker concorrenti stimati (> 0).

    Returns:
        int: Capacità locale arrotondata per difetto, con limite inferiore pari a 1.

    Raises:
        ZeroDivisionError: Se `expected_workers == 0`.
    """
    scaled = int(capacity * safety_factor / expected_workers)
    return scaled if scaled >= 1 else 1

def build_resilient_token_bucket(redis_client: redis.Redis, key: str, rate: float, capacity: int,
    *, expected_workers: int, safety_factor: float = 0.8, cooldown_sec: float = 5.0,
    max_requested_weight: int = 1, jitter_cap_sec: float = 0.02, local_jitter_cap_sec: float = 0.003,
    exchange: str = "__single__",) -> ResilientRateLimiter[float]:
    """Costruisce un `ResilientRateLimiter` basato su algoritmo Token Bucket.

    Configura un `RedisTokenBucket` come primario e scala automaticamente la quota per il
    `LocalTokenBucket` di fallback in base al numero di worker e al fattore di sicurezza.

    Args:
        redis_client (redis.Redis): Istanza del client Redis asincrono.
        key (str): Chiave/identificatore unico della risorsa sottoposta a rate limit.
        rate (float): Tasso teorico globale di rigenerazione token (token/sec).
        capacity (int): Capacità globale del burst (token massimi).
        expected_workers (int): Numero stimato di worker attivi per la ripartizione del fallback (>= 1).
        safety_factor (float, optional): Margine conservativo in `(0, 1]` per prevenire sforamenti
            globali durante il partizionamento locale. Default a 0.8.
        cooldown_sec (float, optional): Intervallo in secondi di isolamento Redis in caso di errori
            di rete (>= 0). Default a 5.0.
        max_requested_weight (int, optional): Peso massimo richiedibile in una singola chiamata `acquire`,
            usato per verificare che la capacità locale scalata sia sufficiente. Default a 1.
        jitter_cap_sec (float, optional): Jitter massimo in secondi per il limiter primario (>= 0).
            Default a 0.02.
        local_jitter_cap_sec (float, optional): Jitter massimo in secondi per il fallback locale (>= 0).
            Default a 0.003.
        exchange (str, optional): Nome identificativo dell'exchange usato come hash tag Redis Cluster.
            Default a `"__single__"`.

    Returns:
        ResilientRateLimiter[float]: Istanza del rate limiter resiliente pronta all'uso.

    Raises:
        ValueError: Se i parametri di scaling, jitter, bucket, `cooldown_sec` o `exchange` non
            sono validi, oppure se la capacità locale scalata risulta inferiore a `max_requested_weight`.
    """
    _validate_scaling(expected_workers=expected_workers, safety_factor=safety_factor)
    _validate_jitter(jitter_cap_sec=jitter_cap_sec, local_jitter_cap_sec=local_jitter_cap_sec)
    primary = RedisTokenBucket(redis_client, key=key, rate=rate, capacity=capacity,
                               jitter_cap_sec=jitter_cap_sec,  exchange=exchange)

    local_capacity = _scaled_capacity(capacity, safety_factor, expected_workers)
    if local_capacity < max_requested_weight:
        raise ValueError(
            f"local_capacity={local_capacity} < max_requested_weight={max_requested_weight}. "
            f"Riduci expected_workers ({expected_workers}) o aumenta capacity/safety_factor."
        )

    fallback = LocalTokenBucket(
        rate=_scaled_rate(rate, safety_factor, expected_workers),
        capacity=local_capacity, name=key, jitter_cap_sec= local_jitter_cap_sec
    )
    return ResilientRateLimiter(primary, fallback, cooldown_sec=cooldown_sec)

def build_resilient_sliding_window(redis_client: redis.Redis, key: str, limit: int, window_ms: int,
    *, expected_workers: int, safety_factor: float = 0.8, cooldown_sec: float = 5.0,
    max_requested_weight: int =1, jitter_cap_sec: float = 0.5, local_jitter_cap_sec: float = 0.002,
    exchange: str = "__single__",) -> ResilientRateLimiter[int]:
    """Costruisce un `ResilientRateLimiter` basato su algoritmo Sliding Window.

    Configura un `RedisSlidingWindow` come primario e scala automaticamente il limite per il
    `LocalSlidingWindow` di fallback in base al numero di worker e al fattore di sicurezza.

    Args:
        redis_client (redis.Redis): Istanza del client Redis asincrono.
        key (str): Chiave/identificatore unico della risorsa.
        limit (int): Numero massimo di richieste consentite nella finestra temporale.
        window_ms (int): Ampiezza della finestra temporale espressa in millisecondi.
        expected_workers (int): Numero stimato di worker attivi per la ripartizione del fallback (>= 1).
        safety_factor (float, optional): Margine conservativo in `(0, 1]` sul limite locale. Default a 0.8.
        cooldown_sec (float, optional): Durata in secondi della degraded mode su errore Redis (>= 0).
            Default a 5.0.
        max_requested_weight (int, optional): Peso massimo richiedibile in una singola chiamata `acquire`,
            usato per verificare che la capacità locale scalata sia sufficiente. Default a 1.
        jitter_cap_sec (float, optional): Jitter massimo in secondi per il limiter primario (>= 0).
            Default a 0.5.
        local_jitter_cap_sec (float, optional): Jitter massimo in secondi per il fallback locale (>= 0).
            Default a 0.002.
        exchange (str, optional): Nome identificativo dell'exchange usato come hash tag Redis Cluster.
            Default a `"__single__"`.

    Returns:
        ResilientRateLimiter[int]: Istanza del rate limiter resiliente configurata con Sliding Window.

    Raises:
        ValueError: Se i parametri di scaling, jitter, limiter, `cooldown_sec` o `exchange` non
            sono validi, oppure se la capacità locale scalata risulta inferiore a `max_requested_weight`.
    """
    _validate_scaling(expected_workers=expected_workers, safety_factor=safety_factor)
    _validate_jitter(jitter_cap_sec=jitter_cap_sec, local_jitter_cap_sec=local_jitter_cap_sec)
    primary = RedisSlidingWindow(redis_client, key=key, limit=limit, window_ms=window_ms,
                                 jitter_cap_sec=jitter_cap_sec,  exchange=exchange)
    
    local_capacity = _scaled_capacity(limit, safety_factor, expected_workers)
    if local_capacity < max_requested_weight:
        raise ValueError(
            f"local_capacity={local_capacity} < max_requested_weight={max_requested_weight}. "
            f"Riduci expected_workers ({expected_workers}) o aumenta capacity/safety_factor."
        )
    
    fallback = LocalSlidingWindow(capacity=local_capacity,
        window_sec=window_ms / 1000.0, name=key, jitter_cap_sec= local_jitter_cap_sec)
    return ResilientRateLimiter(primary, fallback, cooldown_sec=cooldown_sec)

def build_resilient_sliding_window_manager(redis_client: redis.Redis, exchange: str, buckets: dict[str, tuple[int, int]],
    *, expected_workers: int, safety_factor: float = 0.8, cooldown_sec: float = 5.0,
    max_requested_weight: int = 1, jitter_cap_sec: float = 0.5, local_jitter_cap_sec: float = 0.002,) -> ResilientRateLimiter[dict[str,int]]:
    """Costruisce un gestore di rate limit multi-bucket (es. peso/endpoint multipli) resiliente.

    Mappa un insieme di regole distribuite su un `SlidingWindowManager` e genera un componente
    `_LocalSlidingWindowManagerFallback` per coordinare i singoli bucket in-memory durante le
    interruzioni di Redis.

    Args:
        redis_client (redis.Redis): Istanza del client Redis asincrono.
        exchange (str): Nome o identificatore dell'exchange di destinazione (usato come hash tag Redis).
        buckets (dict[str, tuple[int, int]]): Mappa nel formato `{nome_bucket: (limite, finestra_ms)}`.
        expected_workers (int): Numero totale di worker concorrenti nell'architettura (>= 1).
        safety_factor (float, optional): Fattore di riduzione quota in `(0, 1]` per i bucket di fallback.
            Default a 0.8.
        cooldown_sec (float, optional): Tempo in secondi di isolamento prima di ritentare la riconnessione
            a Redis (>= 0). Default a 5.0.
        max_requested_weight (int, optional): Peso massimo richiedibile in una singola chiamata `acquire`,
            usato per verificare che il limite locale più restrittivo sia sufficiente. Default a 1.
        jitter_cap_sec (float, optional): Jitter massimo in secondi per il manager primario (>= 0).
            Default a 0.5.
        local_jitter_cap_sec (float, optional): Jitter massimo in secondi per il coordinatore locale (>= 0).
            Default a 0.002.

    Returns:
        ResilientRateLimiter[dict[str, int]]: Manager composito pronto a gestire acquisizioni arbitrarie multi-bucket.

    Raises:
        ValueError: Se i parametri di scaling, jitter, bucket, `cooldown_sec` o `exchange` non
            sono validi, oppure se il limite locale minimo risulta inferiore a `max_requested_weight`.
    """
    if not buckets:
        raise ValueError("buckets non può essere vuoto: registra almeno un limiter.")
    _validate_scaling(expected_workers=expected_workers, safety_factor=safety_factor)
    _validate_jitter(jitter_cap_sec=jitter_cap_sec, local_jitter_cap_sec=local_jitter_cap_sec)
    primary = SlidingWindowManager(redis_client, exchange=exchange, jitter_cap_sec=jitter_cap_sec)
    local_buckets: dict[str, tuple[int, int]] = dict()
    min_local_limit: int = 0
    for name, (limit, window_ms) in buckets.items():
        primary.add_limiter(name, limit=limit, window_ms=window_ms)
        local_limit = _scaled_capacity(capacity=limit, safety_factor=safety_factor, expected_workers=expected_workers)
        if min_local_limit > local_limit or min_local_limit == 0:
            min_local_limit = local_limit
        local_buckets[name] = (local_limit, window_ms)

    if min_local_limit < max_requested_weight:
        raise ValueError(
            f"min_local_limit={min_local_limit} < max_requested_weight={max_requested_weight}. "
            f"Riduci expected_workers ({expected_workers}) o aumenta capacity/safety_factor."
        )
    fallback = _LocalSlidingWindowManagerFallback(buckets=local_buckets, jitter_cap_sec=local_jitter_cap_sec)
    return ResilientRateLimiter(primary, fallback, cooldown_sec=cooldown_sec)

class _LocalSlidingWindowManagerFallback:
    """Coordinatore locale di fallback per SlidingWindowManager, atomico su multi-bucket.

    Implementa il pattern dry-run/commit (ADR-0009) speculare allo script Lua del
    primary: acquisisce i lock di tutti i bucket in ordine alfabetico, esegue il
    dry-run su ciascuno, e solo se TUTTI concedono la quota esegue il commit.
    In caso contrario rilascia i lock e attende il tempo necessario al bucket più
    vincolante, poi ritenta.

    L'ordine alfabetico dei lock previene deadlock quando chiamate concorrenti
    coinvolgono set di bucket parzialmente sovrapposti (es. {a,b} e {b,c}).
    """

    def __init__(self, buckets: dict[str, tuple[int, int]], *, jitter_cap_sec: float = 0.002) -> None:
        """Inizializza i limiter `LocalSlidingWindow` a partire dalla mappa già scalata.

        Args:
            buckets (dict[str, tuple[int, int]]): Configurazione dei bucket locali nel
                formato `{nome: (limite_locale, finestra_ms)}`.
            jitter_cap_sec (float, optional): Jitter massimo in secondi applicato all'attesa
                tra un retry multi-bucket e il successivo (>= 0). Default a 0.002.

        Raises:
            ValueError: Se `jitter_cap_sec < 0` oppure uno dei bucket ha `limite_locale < 1`
                o `finestra_ms <= 0`.
        """
        self._local: dict[str, LocalSlidingWindow] = {}
        #: Mappa (Dict[str, LocalSlidingWindow]) dei limiter locali in-memory
        # associati ai rispettivi nomi.
        
        for name, (limit, window_ms) in buckets.items():
            self._local[name] = LocalSlidingWindow(
                capacity=limit,
                window_sec=window_ms / 1000.0,
                name=name,
            )

        if jitter_cap_sec < 0:
            raise ValueError(f"jitter_cap_sec non può essere negativo, ricevuto {jitter_cap_sec}.")
        self._jitter_cap_sec = jitter_cap_sec

    async def ping(self) -> None:
            """No-op: il fallback locale non ha connettività da verificare."""
            return None

    async def peek(self, *limiter_names: str) -> dict[str, int]:
        """Stato dei limiter locali (best-effort: non atomico tra bucket)."""
        for name in limiter_names:
            if name not in self._local:
                raise KeyError(f"Bucket '{name}' non registrato nel fallback locale.")
        return {name: await self._local[name].peek() for name in limiter_names}

    async def acquire(self, *limiter_names: str, requested: int = 1) -> dict[str, int]:
        """Acquisisce atomicamente la quota da tutti i bucket richiesti.

        Implementa 2-Phase Locking e Dry-Run/Commit a specchio dello script Lua Redis.

        Args:
            *limiter_names (str): Nomi dei limiter su cui verificare e consumare la quota.
            requested (int, optional): Unità di peso da consumare per ciascun limiter. Default a 1.

        Returns:
            dict[str, int]: Mappa `{nome: remaining_after_commit}` per ogni limiter.

        Raises:
            KeyError: Se viene richiesto un limiter non registrato nella mappa iniziale dei bucket.
            ValueError: Se `requested` è negativo o supera la capacità locale di un bucket.
        """
        if requested < 0:
            raise ValueError(f"requested non può essere negativo, ricevuto {requested}.")

        for name in limiter_names:
            if name not in self._local:
                raise KeyError(f"Bucket '{name}' non registrato nel fallback locale.")
            if requested > self._local[name].capacity:
                raise ValueError(f"requested ({requested}) supera la capacità del bucket '{name}' "
                    f"({self._local[name].capacity}).")

        if requested == 0:
            # Shortcut: zero richieste non consuma nulla, restituisce lo stato attuale
            return await self.peek(*limiter_names)

        # Ordine deterministico per evitare deadlock tra set di bucket diversi
        names_sorted = sorted(set(limiter_names))

        while True:
            remaining_map: dict[str, int] = {}
            max_wait = 0.001
            can_proceed = True            

            # Acquisizione di TUTTI i lock in ordine, mantenuti fino al commit
            async with AsyncExitStack() as stack:

                for name in names_sorted:
                    await stack.enter_async_context(self._local[name].locked())
                now = time.monotonic() # ← DOPO aver acquisito tutti i lock
            
                # FASE 1: dry-run su tutti i bucket (i lock sono tenuti)
                for name in names_sorted:
                    ok, wait = self._local[name]._check_under_lock(now, requested)
                    if not ok:
                        can_proceed = False
                        if wait > max_wait:
                            max_wait = wait

                # FASE 2: commit solo se TUTTI hanno concesso (ancora sotto lock)
                if can_proceed:
                    for name in names_sorted:
                        self._local[name]._commit_under_lock(now, requested)
                        remaining_map[name] = self._local[name].remaining()
                    logger.debug("Fallback SlidingWindowManager atomico success: %s", remaining_map,)
                    return remaining_map

            # Lock rilasciati dall'AsyncExitStack prima dello sleep
            max_wait = _with_jitter(max_wait, max_perc=100, cap_sec=self._jitter_cap_sec)
            logger.debug("Fallback multi-bucket limit hit. Attesa %.3fs prima del retry.", max_wait)
            await asyncio.sleep(max_wait)



def build_resilient_token_bucket_manager(redis_client: redis.Redis, exchange: str, buckets: dict[str, tuple[float, int]],   # {name: (rate, capacity)}
    *, expected_workers: int, safety_factor: float = 0.8, cooldown_sec: float = 5.0,
    max_requested_weight: int =1, jitter_cap_sec: float = 0.02, local_jitter_cap_sec: float = 0.005,) -> ResilientRateLimiter[dict[str,float]]:
    """Costruisce un `ResilientRateLimiter` basato su un gestore multi-bucket Token Bucket.

    Mappa un insieme di regole di rate limiting (espresse come tasso e capacità) su un
    `TokenBucketManager` primario e genera un coordinatore di fallback locale
    `_LocalTokenBucketManagerFallback` con quote ricalcolate per l'esecuzione in degrado.

    Args:
        redis_client (redis.Redis): Istanza del client Redis per la gestione distribuita.
        exchange (str): Nome o identificatore logico dell'exchange target (usato come hash tag Redis).
        buckets (dict[str, tuple[float, int]]): Mappa della configurazione dei bucket
            nel formato `{nome_bucket: (rate, capacity)}`.
        expected_workers (int): Numero totale di worker concorrenti previsti nell'architettura (>= 1).
        safety_factor (float, optional): Fattore conservativo in `(0, 1]` per la ripartizione locale
            delle quote. Default a 0.8.
        cooldown_sec (float, optional): Finestra temporale in secondi di isolamento Redis in caso
            di errore di rete (>= 0). Default a 5.0.
        max_requested_weight (int, optional): Peso massimo richiedibile in una singola chiamata `acquire`,
            usato per verificare che la capacità locale più restrittiva sia sufficiente. Default a 1.
        jitter_cap_sec (float, optional): Jitter massimo in secondi per il manager primario (>= 0).
            Default a 0.02.
        local_jitter_cap_sec (float, optional): Jitter massimo in secondi per il coordinatore locale (>= 0).
            Default a 0.005.

    Returns:
        ResilientRateLimiter[dict[str, float]]: Wrapper di resilienza pronto a gestire acquisizioni
            concorrenti multi-bucket Token Bucket.

    Raises:
        ValueError: Se i parametri di scaling, jitter, bucket, `cooldown_sec` o `exchange` non
            sono validi, oppure se la capacità locale minima risulta inferiore a `max_requested_weight`.
    """
    if not buckets:
        raise ValueError("buckets non può essere vuoto: registra almeno un limiter.")
    _validate_scaling(expected_workers=expected_workers, safety_factor=safety_factor)
    _validate_jitter(jitter_cap_sec=jitter_cap_sec, local_jitter_cap_sec=local_jitter_cap_sec)
    primary = TokenBucketManager(redis_client, exchange=exchange, jitter_cap_sec=jitter_cap_sec)
    local_buckets: dict[str, tuple[float, int]] = dict()
    min_local_capacity = 0
    for name, (rate, capacity) in buckets.items():
        primary.add_bucket(name, rate=rate, capacity=capacity)
        local_rate = _scaled_rate(rate=rate, safety_factor=safety_factor, expected_workers=expected_workers)
        local_capacity = _scaled_capacity(capacity=capacity, safety_factor=safety_factor, expected_workers=expected_workers)
        if min_local_capacity > local_capacity or min_local_capacity == 0:
            min_local_capacity = local_capacity
        local_buckets[name] = (local_rate, local_capacity)


    if min_local_capacity < max_requested_weight:
        raise ValueError(
            f"min_local_capacity={min_local_capacity} < max_requested_weight={max_requested_weight}. "
            f"Riduci expected_workers ({expected_workers}) o aumenta capacity/safety_factor."
        )
    fallback = _LocalTokenBucketManagerFallback(buckets=local_buckets, jitter_cap_sec=local_jitter_cap_sec)
    return ResilientRateLimiter(primary, fallback, cooldown_sec=cooldown_sec)


class _LocalTokenBucketManagerFallback:
    """Coordinatore locale di fallback per TokenBucketManager, atomico su multi-bucket.

    Pattern dry-run/commit (ADR-0009) speculare a `TokenBucketManager`: acquisisce
    i lock di tutti i bucket in ordine alfabetico, esegue il dry-run su ciascuno,
    e solo se TUTTI concedono la quota esegue il commit. In caso contrario rilascia
    i lock, attende il tempo necessario al bucket più vincolante, e ritenta.

    """

    def __init__(self,buckets: dict[str, tuple[float, int]],*, jitter_cap_sec: float = 0.005):
        """Inizializza le istanze di `LocalTokenBucket` con tassi e capacità già scalati.

        Args:
            buckets (dict[str, tuple[float, int]]): Configurazione dei bucket locali nel
                formato `{nome: (rate_locale, capacity_locale)}`.
            jitter_cap_sec (float, optional): Jitter massimo in secondi applicato all'attesa
                tra un retry multi-bucket e il successivo (>= 0). Default a 0.005.

        Raises:
            ValueError: Se `jitter_cap_sec < 0` oppure uno dei bucket ha `rate_locale <= 0`
                o `capacity_locale < 1`.
        """
        self._local: dict[str, LocalTokenBucket] = {}
        #: Mappa (dict[str, LocalTokenBucket]) dei bucket locali
        # associati ai rispettivi nomi.
        
        for name, (rate, capacity) in buckets.items():
            self._local[name] = LocalTokenBucket(
                rate=rate,
                capacity=capacity,
                name=name,
            )

        if jitter_cap_sec < 0:
            raise ValueError(f"jitter_cap_sec non può essere negativo, ricevuto {jitter_cap_sec}.")
        self._jitter_cap_sec = jitter_cap_sec

    async def ping(self) -> None:
            """No-op: il fallback locale non ha connettività da verificare."""
            return None

    async def peek(self, *bucket_names: str) -> dict[str, float]:
        """Stato dei bucket locali (best-effort: non atomico tra bucket)."""
        for name in bucket_names:
            if name not in self._local:
                raise KeyError(f"Bucket '{name}' non registrato nel fallback locale.")
        return {name: await self._local[name].peek() for name in bucket_names}

    async def acquire(self, *bucket_names: str, requested: int = 1) -> dict[str, float]:
        """Acquisisce atomicamente la quota da tutti i bucket richiesti.

        Implementa 2-Phase Locking e Dry-Run/Commit a specchio dello script Lua Redis.

        Args:
            *bucket_names (str): Nomi dei bucket da cui consumare i token.
            requested (int, optional): Numero di token da acquisire per ciascun bucket. Default a 1.

        Returns:
            dict[str, float]: Mappa `{nome: remaining_after_commit}` per ogni bucket.

        Raises:
            KeyError: Se un bucket non è registrato.
            ValueError: Se `requested` è negativo o supera la capacità locale di un bucket.
        """
        if requested < 0:
            raise ValueError(f"requested non può essere negativo, ricevuto {requested}.")
        
        for name in bucket_names:
            if name not in self._local:
                raise KeyError(f"Bucket '{name}' non registrato nel fallback locale.")
            if requested > self._local[name].capacity:
                raise ValueError(
                    f"requested ({requested}) supera la capacità locale del bucket "
                    f"'{name}' ({self._local[name].capacity})."
                )

        if requested == 0:
            # Shortcut: zero richieste non consuma nulla, restituisce lo stato attuale
            return await self.peek(*bucket_names)

        names_sorted = sorted(set(bucket_names))

        while True:
            remaining_map: dict[str, float] = {}
            max_wait = 0.001
            can_proceed = True

            async with AsyncExitStack() as stack:

                for name in names_sorted:
                    await stack.enter_async_context(self._local[name].locked())
                now = time.monotonic() # ← DOPO aver acquisito tutti i lock

                # FASE 1: dry-run (con refill idempotente)
                for name in names_sorted:
                    ok, wait = self._local[name]._check_under_lock(now, requested)
                    if not ok:
                        can_proceed = False
                        if wait > max_wait:
                            max_wait = wait

                # FASE 2: commit
                if can_proceed:
                    for name in names_sorted:
                        self._local[name]._commit_under_lock(requested)
                        remaining_map[name] = self._local[name].remaining()
                    logger.debug("Fallback TokenBucketManager atomico success: %s", remaining_map,)
                    return remaining_map

            max_wait = _with_jitter(max_wait, max_perc=100, cap_sec=self._jitter_cap_sec)
            logger.debug("Fallback TokenBucket limit hit. Attesa %.3fs.", max_wait)
            await asyncio.sleep(max_wait)