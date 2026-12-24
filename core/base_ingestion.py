"""Modulo base per l'ingestione asincrona dei dati di mercato in tempo reale.

Fornisce la classe astratta `BaseIngestionWorker` che implementa il ciclo di vita
generico per la sincronizzazione, il warm-up storico, il gap-filling e la gestione
resiliente dei flussi live tramite Redis Streams e Hash volatili.
"""

from abc import ABC, abstractmethod
from typing import Callable, cast, Awaitable, Any
import logging
import asyncio
import time
import redis.asyncio as redis
from redis.exceptions import ConnectionError, ResponseError
from core.models import Candle
from core.utils import timeframe_to_ms, retry_async
from core.exceptions import FatalWorkerError, RedisUnavailableError
from core.queue import BoundedMessageQueue
from core.health import HealthStatus

logger = logging.getLogger(__name__)

class BaseIngestionWorker(ABC):
    """Classe base astratta per l'ingestione dei dati di mercato (Ingestion Engine).

    Questa classe implementa il ciclo di vita generico di un worker di ingestione
    seguendo lo Strategy Pattern. Gestisce in autonomia la connessione a Redis,
    la fase di riscaldamento storico (Warm-up) e la resilienza del flusso live.
    I broker specifici devono ereditare da questa classe e implementare i metodi
    astratti per l'interazione con le proprie API, convertendo i dati grezzi
    nel DTO unificato `Candle`.

    Attributes:
        symbol (str): Il simbolo di mercato da tracciare (es. "BTCUSDT").
        timeframe (str): Il time-frame delle candele (es. "15m", "1h").
        market_type (str): Il tipo di mercato ("spot", "futures").
        tf_ms (int): Durata del timeframe precomputata in millisecondi.
        redis_stream (str): Nome dello stream Redis (`stream:market:type:symbol:tf`).
        redis_live_key (str): Chiave Hash Redis per la candela live (`live:market:type:symbol:tf`).
        redis (redis.Redis): Client Redis asincrono iniettato.
        stream_maxlen (int): Lunghezza massima dello stream Redis.
        stream_approximate (bool): Flag per l'approssimazione della lunghezza dello stream.
        last_saved_timestamp (int): Timestamp (ms) dell'ultima candela chiusa salvata.
        warmup_candles (int): Numero di candele storiche da recuperare in assenza di stato.
    """

    def __init__(self,
                 symbol: str, 
                 timeframe: str, 
                 market_type: str, 
                 redis_client: redis.Redis,
                 *,
                 warmup_candles: int = 1000, 
                 stream_maxlen: int = 1000,
                 stream_approximate: bool = True,
                 clock: Callable[[], int] | None = None,
                 stop_event: asyncio.Event | None = None,
                 queue_maxsize: int = 2000,
                 put_timeout: float = 30.0,
                ):
        """Inizializza i parametri del worker, le chiavi Redis e lo stato di riconciliazione.

        Args:
            symbol (str): Il simbolo di mercato da tracciare.
            timeframe (str): Il time-frame delle candele (es. "15m", "1h").
            market_type (str): Tipo di mercato ("spot", "futures").
            redis_client (redis.Redis): Client Redis asincrono già connesso (iniettato).
            warmup_candles (int, optional): Finestra di candele storiche per il warm-up. Defaults to 1000.
            stream_maxlen (int, optional): Maxlen per XADD. Defaults to 1000.
            stream_approximate (bool, optional): Uso di troncamento approssimato. Defaults to True.
            clock (Callable[[], int] | None, optional): Funzione per il tempo sincronizzato in ms.
            stop_event (asyncio.Event | None, optional): Evento condiviso per il graceful shutdown.
            queue_maxsize(int, optional): Capacità della coda bounded tra callback WS e consumer (ADR-0013). Default 2000.
            put_timeout(float, optional): Secondi massimi di coda piena prima di BackpressureTimeout. Default 30.0.
        """
        self.symbol: str = symbol.upper()
        self.timeframe: str = timeframe

        self.tf_ms: int = timeframe_to_ms(timeframe) # Calcolo precomputato per verifiche
        self.market_type: str = market_type.lower()  # "spot", "futures", "linear", ecc.

        self.redis_stream: str = f"stream:market:{self.market_type}:{self.symbol}:{self.timeframe}"
        self.redis_live_key: str = f"live:market:{self.market_type}:{self.symbol}:{self.timeframe}"

        self.redis: redis.Redis = redis_client
        self.stream_maxlen: int = stream_maxlen
        self.stream_approximate: bool = stream_approximate
        self._clock: Callable[[], int] = clock if clock else lambda: int(time.time() * 1000)
        self._stop_event = stop_event or asyncio.Event()

        # Stato in memoria vitale per la riconciliazione rapida
        self.last_saved_timestamp: int = 0
        self.warmup_candles = warmup_candles

        # Resilienza: contatori per gestire errori consecutivi di Redis
        self._redis_consecutive_failures = 0
        self._redis_max_failures = 3

        # Coda di messaggi per il processing asincrono delle candele live
        self._msg_queue: BoundedMessageQueue[str] = BoundedMessageQueue(
            maxsize=queue_maxsize,
            put_timeout=put_timeout,
            name=f"{self.symbol}:{self.timeframe}",
        )

        # Stati utili per la diagnostica (/status)
        self._warmup_done: bool = False
        self._started_at: float = time.monotonic()
        self._candles_saved_total: int = 0
        self._candles_dropped_total: int = 0
        self._gaps_detected_total: int = 0
        self._gap_filling_call: int = 0
        self._gap_candles_recovered_total: int = 0

    def is_healthy(self) -> HealthStatus:
        """Stato di salute del worker per l'healthcheck HTTP (A8).

        Check agnostico basato sulla coda bounded (ADR-0013): degraded se
        la coda è >= 90% piena (backpressure imminente, put_timeout sta per
        scattare), healthy altrimenti.

        Il check "event loop alive" è implicito: se HealthServer risponde
        HTTP, l'event loop sta ciclando. I dettagli exchange-specifici
        (es. ws_connected) sono aggiunti via `_health_details()`.

        Returns:
            HealthStatus: stato con details arricchiti da `_health_details()`.
        """
        qsize = self._msg_queue.qsize
        maxsize = self._msg_queue.maxsize
        ratio = qsize / maxsize if maxsize > 0 else 0.0
        details: dict[str, Any] = {
            "queue_size": qsize,
            "queue_maxsize": maxsize,
            "queue_ratio": round(ratio, 3),
            "warmup_done": self._warmup_done,
            "last_saved_timestamp": self.last_saved_timestamp,
        }
        details.update(self._health_details())
        if ratio >= 0.9:
            return HealthStatus.degraded(**details)
        return HealthStatus.healthy(**details)

    def _health_details(self) -> dict[str, Any]:
        """Hook per dettagli specifici di salute (default: warm up).

        Override nelle sottoclassi per aggiungere dettagli come `ws_connected`.
        Deve essere sincrono e veloce (no I/O bloccante). Eventuali eccezioni
        sono catturate da HealthServer._safe_check e mappate a unhealthy, ma
        l'hook non dovrebbe sollevare: un check di salute non deve mai far
        crashare l'healthcheck.

        Returns:
            dict[str, Any]: dettagli da aggiungere al payload `/status`.
        """
        age = None
        if self.last_saved_timestamp:
            age = round(max(0.0, (self.get_synced_now_ms() - self.last_saved_timestamp) / 1000), 1)
        return {
            "warmup_done": self._warmup_done,
            "last_saved_age_sec": age,
            "candles_saved_total": self._candles_saved_total,
            "candles_dropped_total": self._candles_dropped_total,
            "gaps_detected_total": self._gaps_detected_total,
            "gap_candles_recovered_total": self._gap_candles_recovered_total,
            "gap_filling_call": self._gap_filling_call,
            "uptime_sec": round(time.monotonic() - self._started_at, 0),
        }

    async def _redis_call(self, coro_fn: Callable[[], Awaitable]):
        """Wrapper per operazioni Redis con failure threshold (ADR-0012).

        Su errore Redis: incrementa il contatore, propaga l'eccezione al chiamante.
        Se le failure consecutive superano la soglia, solleva RedisUnavailableError
        (fatale: il bootstrap chiude e Docker riavvia).

        Su successo: azzera il contatore.
        """
        try:
            result = await coro_fn()
            self._redis_consecutive_failures = 0
            return result
        except redis.RedisError as e:
            self._redis_consecutive_failures += 1
            logger.warning(
                "Redis: errore consecutivo %d/%d: %s",
                self._redis_consecutive_failures, self._redis_max_failures, e,
            )
            if self._redis_consecutive_failures >= self._redis_max_failures:
                logger.error(
                    "Redis irraggiungibile persistentemente (%d errori), forzo crash",
                    self._redis_consecutive_failures,
                )
                raise RedisUnavailableError(
                    f"Redis inutilizzabile dopo {self._redis_max_failures} errori"
                ) from e
            raise

    @abstractmethod
    async def sync_time(self) -> None:
        """Chiama l'API REST dell'exchange per ottenere il server time.

        Calcola e aggiorna la compensazione temporale del client.
        """
        pass

    @abstractmethod
    async def fetch_historic_klines(self, since_timestamp: int | None = None, limit: int = 200) -> list[Candle]:
        """Scarica le candele storiche tramite API REST e le converte in istanze `Candle`.

        Args:
            since_timestamp (int | None, optional): Timestamp Unix in ms di inizio finestra.
            limit (int, optional): Numero massimo di candele storiche da recuperare. Defaults to 200.

        Returns:
            list[Candle]: Lista ordinata di candele storiche normalizzate.
        """
        pass

    @abstractmethod
    async def _run_ws_listener(self) -> None:
        """Avvia il listener WebSocket e attende la sua terminazione.

        Implementazione attesa (worker concreto):
        - (opzionale) sincronizzazione clock;
        - sottoscrizione dei canali con callback `self._on_ws_message`;
        - `await ws_client.start()` (bloccante fino a stop o crash).

        Il base orchestra questo metodo con consumer e stop_event in
        `_orchestrate_live()`. Non deve gestire `stop_event` né cancellazioni:
        ci pensa il base.

        Raises:
            FatalWorkerError: se il client WS rileva un errore fatale
                (watchdog, Redis down durante una send).
        """

    @abstractmethod
    async def _process_message(self, raw: str) -> None:
        """Processa un singolo messaggio WS estratto dalla coda (parsing + persistenza).

        Eseguito dal consumer task del base, in sequenza, uno alla volta.
        Le eccezioni `FatalWorkerError` devono propagare (il consumer le re-solleva);
        le altre eccezioni vengono loggate e il consumer continua.

        Args:
            raw: messaggio grezzo ricevuto dal WebSocket.
        """

    async def _on_ws_message(self, raw: str) -> None:
        """Producer: accoda il messaggio WS con backpressure (ADR-0013).

        Invocato dalla callback del client WebSocket. Non fa parsing: delega
        a `_process_message`, eseguito dal consumer task. Su coda piena oltre
        `put_timeout`, solleva `BackpressureTimeout` (FatalWorkerError).
        """
        await self._msg_queue.put(raw)

    async def _stop_ws_listener(self) -> None:
        """Arresta il listener WebSocket. Default: no-op.

        I worker concreti che usano un client WS bloccante (es. BitgetWsClient)
        sovrascrivono questo metodo per chiudere il socket. Chiamato nel `finally`
        di `_orchestrate_live()`, dopo la cancellazione dei task pending.
        """
        pass

    def _extra_background_tasks(self) -> list[asyncio.Task]:
        """Task di background aggiuntivi da orchestrare con il live (default: nessuno).

        Il worker concreto può ritornare task aggiuntivi (es. `_periodic_flush`
        per flush della candela live scaduta). Il base li include in `asyncio.wait`
        e ne propaga le eccezioni fatali.
        """
        return []

    async def _orchestrate_live(self) -> None:
        """Orchestrazione del live: WS listener, consumer della coda, stop, extra tasks.

        - `ws_task`: `_run_ws_listener()` (astratto, worker concreto).
        - `consumer_task`: `_msg_queue.consume(_process_message)`.
        - `stop_task`: `stop_event.wait()` (unico waiter sull'evento).
        - `extra_tasks`: `_extra_background_tasks()` (default vuoto).

        Al primo task completato, cancella i pending, attende la loro terminazione,
        propaga le eccezioni fatali dei done (guard `task.cancelled()`), e nel
        `finally` chiama `_stop_ws_listener()` per chiudere il socket.
        """
        consumer_task = asyncio.create_task(
            self._msg_queue.consume(self._process_message),
            name=f"{self.symbol}:{self.timeframe}:consumer",
        )
        ws_task = asyncio.create_task(
            self._run_ws_listener(),
            name=f"{self.symbol}:{self.timeframe}:ws",
        )
        stop_task = asyncio.create_task(
            self._stop_event.wait(),
            name=f"{self.symbol}:{self.timeframe}:stop",
        )
        extra_tasks = self._extra_background_tasks()

        try:
            done, pending = await asyncio.wait(
                [ws_task, consumer_task, stop_task, *extra_tasks],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in pending:
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass

            for t in done:
                if t.cancelled():
                    continue
                exc = t.exception()
                if exc is not None:
                    logger.error("Task %s terminato con errore: %s", t.get_name(), exc)
                    raise exc
        finally:
            try:
                await self._stop_ws_listener()
            except Exception:
                logger.exception("Errore in _stop_ws_listener")

    def get_synced_now_ms(self) -> int:
        """Restituisce il timestamp corrente in millisecondi basato sul clock sincronizzato."""
        return self._clock()
    
    async def _get_last_redis_timestamp(self) -> int | None:
        """Legge l'ultimo timestamp presente nello stream Redis per prevenire duplicati o gap.
        Ritorna None se lo stream è vuoto (DB vuoto: caso normale).
        Propaga RedisError al chiamante (che attraverso _redis_call gestisce
        il failure threshold, ADR-0012).
        """
        # XREVRANGE con count=1 prende l'ultimo elemento inserito
        last_entry = await self._redis_call(
            lambda: self.redis.xrevrange(self.redis_stream, max='+', min='-', count=1)) # type: ignore
        if last_entry:
            # Struttura di ritorno: [(message_id, {fields})]
            fields = last_entry[0][1]
            return int(fields.get("timestamp", 0))
        return None

    async def push_to_redis(self, candle: Candle) -> int:
        """Inietta una candela normalizzata e chiusa all'interno dello stream Redis dedicato.

        Usa il timestamp come ID univoco del messaggio per garantire l'idempotenza
        e prevenire inserimenti duplicati o fuori sequenza.

        Args:
            candle (Candle): Istanza della candela chiusa da archiviare.

        Returns:
            int: 1 se inserita con successo, 0 se scartata come duplicato nativo.

        Raises:
            ConnectionError: Se il client Redis non risulta inizializzato.
            redis.exceptions.ResponseError: Per errori Redis imprevisti non riconducibili a duplicati.
        """
        if not self.redis:
            raise ConnectionError("Connessione Redis non inizializzata.")
        
        ts_str = str(candle.timestamp)
        fields = cast(dict, candle.to_redis_stream_fields(self.symbol))

        async def _xadd_idempotent() -> int:
            try:
                await self.redis.xadd(name=self.redis_stream,
                                      fields=fields, id=f"{ts_str}-0",
                                      maxlen=self.stream_maxlen,
                                      approximate=self.stream_approximate)
                return 1
            except ResponseError as e:
                msg = str(e)
                if "ID specified is equal or smaller" in msg or "ID specified in XADD is equal or smaller" in msg:
                    logger.debug("Duplicato/Out of order bloccato nativamente da Redis per TS: %s", ts_str)
                    return 0
                else:
                    raise

        inserted = await self._redis_call(_xadd_idempotent)
        if inserted:
            logger.debug("Candela salvata nello stream Redis: %s", ts_str)
            self.last_saved_timestamp = candle.timestamp
            self._candles_saved_total += 1
        else:
            logger.debug("Candela scartata come duplicato: %s", ts_str)
            self._candles_dropped_total += 1
        return inserted

    async def process_live_candle(self, candle: Candle):
        """Orchestra la riconciliazione in tempo reale delle candele ricevute via WebSocket.

        Instrada le candele non ancora chiuse su una chiave Hash volatile (live upsert)
        e gestisce le candele chiuse verificando lo stato del watermark, bloccando i duplicati
        e attivando procedure di gap-filling in caso di salti temporali.

        Args:
            candle (Candle): Istanza della candela normalizzata proveniente dal feed live.
        """

        # --- PROBLEMA 4: Candele parziali/in corso ---
        if not candle.is_closed:
            # Upsert su un Hash Redis: i dati live vengono sovrascritti continuamente
            # Utile per monitorare il prezzo in tempo reale, ma non sporca lo storico!
            if self.redis:
                await self._redis_call(
                    lambda: self.redis.hset(self.redis_live_key, mapping=candle.to_redis_live_hash(self.symbol))) # type: ignore
            return

        # Da qui in poi elaboriamo solo candele storicizzate (CHIUSE)

        if self.last_saved_timestamp == 0:
            self.last_saved_timestamp = await self._get_last_redis_timestamp() or 0

        # --- PROBLEMI 1, 2 e 5: Duplicati (Handoff & Riconnessioni) e Arrivi fuori ordine ---
        if candle.timestamp <= self.last_saved_timestamp:
            logger.debug("Candela scartata: %s (<= %s)", candle.timestamp, self.last_saved_timestamp)
            return

        # --- PROBLEMA 3: Buchi temporali (Gap) ---
        # Se la distanza tra l'ultima candela e questa supera un timeframe, c'è un buco.
        if self.last_saved_timestamp > 0 and (candle.timestamp - self.last_saved_timestamp) > self.tf_ms:
            logger.warning("Gap temporale rilevato! Da %s a %s. Avvio mini-warmup...", self.last_saved_timestamp, candle.timestamp)
            self._gaps_detected_total += 1
            # Sospendiamo un attimo il live processing e andiamo a scaricare i dati mancanti
            await self._fill_gap(from_ts=self.last_saved_timestamp, to_ts=candle.timestamp)

        # Inserimento sicuro nello stream
        await self.push_to_redis(candle)

    async def _fetch_and_push(
        self,
        since_timestamp: int | None,
        limit: int,
        to_ts: int | None = None,
    ) -> tuple[int, int | None, int]:
        """Scarica una pagina REST di candele, le ordina cronologicamente e le spinge su Redis.

        Args:
            since_timestamp (int | None): Timestamp di partenza in millisecondi.
            limit (int): Numero massimo di candele per pagina.
            to_ts (int | None, optional): Timestamp limite superiore di arresto.

        Returns:
            tuple[int, int | None, int]: Una tupla contenente:
                - `added`: numero di candele effettivamente inserite nello stream.
                - `last_ts`: timestamp dell'ultima candela elaborata, o None.
                - `page_len`: numero totale di elementi ricevuti dal server.
        """
        data = await retry_async(
            lambda: self.fetch_historic_klines(since_timestamp=since_timestamp, limit=limit),
            max_retries=5,
            base_delay=1.33,
            exceptions=(asyncio.TimeoutError, OSError),
        )

        if not data:
            return 0, None, 0

        data.sort(key=lambda x: x.timestamp)
        added = 0
        for kline in data:
            if to_ts is not None and kline.timestamp >= to_ts:
                break
            if since_timestamp is not None and kline.timestamp <= since_timestamp:
                continue
            if not kline.is_closed:
                continue
            added += await self.push_to_redis(kline)

        last_ts = int(data[-1].timestamp)
        return added, last_ts, len(data)

    async def _fill_gap(
        self,
        from_ts: int,
        to_ts: int | None = None,
        limit: int = 200,
    ) -> int:
        """Scarica e colma iterativamente i buchi temporali tra `from_ts` e `to_ts`.

        Args:
            from_ts (int): Timestamp di inizio del gap in millisecondi.
            to_ts (int | None, optional): Timestamp di fine gap. Se None, recupera fino ad ora.
            limit (int, optional): Dimensione della pagina REST per singola richiesta. Defaults to 200.

        Returns:
            int: Numero totale di candele di recupero inserite nello stream.
        """
        logger.info("Gap filling: da %s a %s (limit=%d)",
            from_ts, to_ts if to_ts is not None else "now", limit,
        )

        current_start = from_ts
        total_added = 0
        max_iterations = 100

        for i in range(max_iterations):
            try:
                added, last_ts, page_len = await self._fetch_and_push(
                    since_timestamp=current_start, limit=limit, to_ts=to_ts,
                )
            except FatalWorkerError:
                logger.error("Gap filling: errore fatale, il worker deve crashare")
                raise
            except Exception as e:
                logger.error(
                    "Gap filling: fetch fallita all'iterazione %d: %s",
                    i, e, exc_info=True,
                )
                break

            total_added += added

            if page_len == 0 or last_ts is None:
                logger.debug("Gap filling: pagina vuota, gap colmato")
                break

            # Raggiunto il limite superiore: la candela live prende il sopravvento
            if to_ts is not None and last_ts is not None and last_ts >= to_ts:
                logger.debug("Gap filling: raggiunto to_ts=%s", to_ts)
                self._gap_candles_recovered_total += total_added
                self._gap_filling_call += 1
                break

            # Pagina più corta del limite = ultima pagina disponibile
            if page_len < limit:
                logger.debug("Gap filling: ultima pagina (%d candele)", page_len)
                break

            current_start = ((last_ts // self.tf_ms) + 1) * self.tf_ms
        else:
            logger.warning(
                "Gap filling: raggiunto max_iterations=%d, gap potrebbe non essere colmato",
                max_iterations,
            )

        logger.info("Gap filling completato: %d candele aggiunte", total_added)
        return total_added
    
    async def _warmup_storico(self) -> bool:
        """Esegue il riscaldamento iniziale dello storico prima dell'avvio del live.

        Verifica lo stato corrente su Redis: se sono presenti dati pregressi, colma
        l'eventuale gap fino al momento corrente; altrimenti scarica la finestra
        iniziale definita da `warmup_candles`. In caso di errore, degrada la sessione
        proseguendo esclusivamente in modalità live.
        """
        logger.info("Warm-up: verifica stato per %s %s (%s)",
            self.symbol, self.timeframe, self.market_type,
        )
        try:
            last_ts = await self._get_last_redis_timestamp()

            if last_ts:
                logger.info("Warm-up: ultimo timestamp in DB %s, scarico gap mancante",
                    last_ts,
                )
                await self._fill_gap(from_ts=last_ts, to_ts=None)
            else:
                logger.info(
                    "Warm-up: nessuno storico in DB, scarico ultime %d candele",
                    self.warmup_candles,
                )
                added, _, page_len = await self._fetch_and_push(
                    since_timestamp=None,
                    limit=self.warmup_candles,
                    to_ts=None,
                )
                logger.info("Warm-up: %d candele aggiunte (pagina di %d)",
                    added, page_len,)
            return True

        except FatalWorkerError:
            logger.error("Warm-up fallito con errore fatale, il worker deve crashare")
            raise
        except Exception as e:
            logger.warning("Warm-up fallito, proseguo in modalità degradata (solo live): %s",
                e, exc_info=True,)
            return False

    async def run(self) -> None:
        """Orchestra l'intero ciclo di vita asincrono del worker.

        Esegue preliminarmente il warm-up storico e avvia l'ascolto continuo
        del feed WebSocket in tempo reale gestendo la propagazione degli errori
        e la chiusura pulita delle risorse.
        """
        logger.info("Worker avvio: %s %s %s (warmup=%d)", self.symbol, self.timeframe, self.market_type, self.warmup_candles)
        try:
            self._warmup_done = await self._warmup_storico()
            if self._warmup_done:
                logger.info("Warm-up completato, avvio live")
            else:
                logger.warning("Warm-up degradato, avvio live senza storico")
            logger.info("⚡ [LIVE] Avvio ascolto WebSocket in tempo reale...")
            await self._orchestrate_live()
        except asyncio.CancelledError:
            logger.info("🛑 [INTERRUPT] Worker cancellato.")
            raise
        finally:
            self._stop_event.set()
            logger.info("Worker terminato")