"""Worker di ingestion specifico per l'exchange Bitget V3.

Traduce i flussi di dati nativi di Bitget (REST V3 e WebSocket) nel DTO agnostico
`Candle`, gestendo il mapping dei timeframe, la sincronizzazione del clock
e il monitoraggio delle candele live tramite watermark e task di flush periodico.
"""
import asyncio
import logging
from typing import Any
import math

from core.base_ingestion import BaseIngestionWorker
from core.exceptions import FatalWorkerError
from core.models import Candle
from exchanges.bitget.bitget_rest import BitgetRestClient
from exchanges.bitget.bitget_ws import BitgetWsClient, SubscribeReq, WsEnvelope

logger = logging.getLogger(__name__)


# Mapping V3 unico (ADR-0007): niente distinzione SPOT/MIX.
_INTERVAL_V3: dict[str, str] = {
    "1m": "1m", "3m": "3m", "5m": "5m", "15m": "15m", "30m": "30m",
    "1h": "1H", "2h": "2H", "4h": "4H", "6h": "6H",
    "12h": "12H", "1d": "1D",
}

_INST_TYPE_V3: dict[str, str] = {
    "SPOT": "spot",
    "USDT-FUTURES": "usdt-futures",
    "COIN-FUTURES": "coin-futures",
    "USDC-FUTURES": "usdc-futures",
}

class BitgetIngestionWorker(BaseIngestionWorker):
    """Worker di ingestion specializzato per Bitget V3.

    Usa esclusivamente i client asincroni proprietari (`BitgetRestClient`,
    `BitgetWsClient`) con dipendenze iniettate dal modulo di bootstrap.

    Il worker implementa `_run_ws_listener`, `_process_message`,
      `_stop_ws_listener` e `_extra_background_tasks`.
    L'orchestrazione del ciclo live (coda bounded, consumer, stop)
      è nel BaseIngestionWorker (ADR-0013).
    """

    def __init__(
        self,
        symbol: str,
        timeframe: str,
        inst_type: str,
        redis_client: Any,
        rest_client: BitgetRestClient,
        ws_client: BitgetWsClient,
        *,
        stop_event: asyncio.Event | None = None,
        warmup_candles: int = 1000,
        queue_maxsize: int = 2000,
        put_timeout: float = 30.0,
    ):
        """Inizializza il worker Bitget validando il tipo di strumento e configurando i client.

        Args:
            symbol (str): Simbolo di mercato (es. "BTCUSDT").
            timeframe (str): Timeframe operativo (es. "1m", "15m", "1h").
            inst_type (str): Categoria dello strumento ("SPOT", "USDT-FUTURES", ecc.).
            redis_client (Any): Istanza del client Redis asincrono.
            rest_client (BitgetRestClient): Client REST proprietario per Bitget V3.
            ws_client (BitgetWsClient): Client WebSocket proprietario per Bitget V3.
            stop_event (asyncio.Event | None, optional): Evento di coordinamento per lo stop.
            warmup_candles (int, optional): Numero di candele storiche di warm-up. Defaults to 1000.
            queue_maxsize (int, optional): Dimensione massima della coda di messaggi. Defaults to 2000.
            put_timeout (float, optional): Timeout per l'operazione di put nella coda. Defaults to 30.0.

        Raises:
            ValueError: Se il parametro `inst_type` non è supportato dal dizionario V3.
        """
        inst_upper = inst_type.upper()
        if inst_upper not in _INST_TYPE_V3:
            raise ValueError(f"inst_type {inst_type!r} non supportato. "
                f"Ammessi: {list(_INST_TYPE_V3)}")

        if "/" in symbol or "-" in symbol:
            raise ValueError(f"symbol {symbol!r} non valido per Bitget. "
                f"Formato atteso: BTCUSDT (no slash, no dash).")
        
        market_type = "spot" if inst_upper == "SPOT" else "futures"

        super().__init__(
            symbol=symbol,
            timeframe=timeframe,
            market_type=market_type,
            redis_client=redis_client,
            warmup_candles=warmup_candles,
            clock=rest_client._clock.now_ms,
            stop_event=stop_event,
            queue_maxsize=queue_maxsize,
            put_timeout=put_timeout,
        )

        self.inst_type = inst_upper
        self.rest_client = rest_client
        self.ws_client = ws_client

        # Stato watermark per il live
        self._live_candle: Candle | None = None
        self.last_server_ts: int = 0
        self._flush_interval = min(self.tf_ms / 1000.0, 10.0)

    # ------------------------------------------------------------------
    # Mapping
    # ------------------------------------------------------------------


    def _interval_v3(self) -> str:
        """Converte il timeframe standard nel formato stringa atteso dalle API V3 di Bitget."""
        key = self.timeframe.lower()
        if key not in _INTERVAL_V3:
            raise ValueError(
                f"timeframe {self.timeframe!r} non mappato per V3. "
                f"Ammessi: {list(_INTERVAL_V3)}"
            )
        return _INTERVAL_V3[key]

    def _inst_type_v3(self) -> str:
        """Restituisce la tipologia di strumento normalizzata per i protocolli V3."""
        return _INST_TYPE_V3[self.inst_type]

    def _category_rest(self) -> str:
        """Restituisce la categoria formattata per le chiamate REST (es. maiuscolo per SPOT)."""
        return self.inst_type

    # ------------------------------------------------------------------
    # Astratti: sync_time, fetch_historic_klines, listen_websocket_stream
    # ------------------------------------------------------------------

    async def sync_time(self) -> None:
        """Sincronizza il clock locale invocando il metodo di allineamento del `rest_client`."""
        await self.rest_client.sync_server_time()

    async def fetch_historic_klines(
        self, since_timestamp: int | None = None, limit: int = 200,
    ) -> list[Candle]:
        """Scarica una pagina di candele storiche tramite REST V3 e le converte in oggetti `Candle`.

        Args:
            since_timestamp (int | None, optional): Timestamp di partenza in millisecondi.
            limit (int, optional): Numero massimo di candele da scaricare. Defaults to 200.

        Returns:
            list[Candle]: Lista ordinata e validata di candele storiche chiuse.
        """
        limit = min(limit, self.rest_client.max_candles_per_request)
        raw = await self.rest_client.get_candles(
            symbol=self.symbol,
            category=self._category_rest(),
            interval=self._interval_v3(),
            start_time=since_timestamp,
            limit=limit,
        )

        candles: list[Candle] = []
        for row in raw:
            try:
                candle = Candle(
                    timestamp=int(row[0]),
                    open=float(row[1]),
                    high=float(row[2]),
                    low=float(row[3]),
                    close=float(row[4]),
                    volume_base=float(row[5]),
                    volume_quote=float(row[6]),
                    is_closed=True,   # REST V3 ritorna solo candele chiuse
                )
            except (IndexError, TypeError, ValueError) as e:
                logger.warning("Candela REST malformata scartata: %s | %s", row, e)

            else:
                # Rifiuta valori non finiti (NaN, inf): sintomo di corruzione o parse fallito
                if not candle.is_valid():
                    logger.warning("Candela REST con valori non finiti scartata: %s", row)
                    continue
                candles.append(candle)

        candles.sort(key=lambda c: c.timestamp)
        return candles



    # ------------------------------------------------------------------
    # Parsing WS e watermark
    # ------------------------------------------------------------------

    async def _process_message(self, raw: str) -> None:
        """Callback asincrona invocata dal client WS per ogni messaggio grezzo ricevuto sul canale kline.

        Args:
            raw (str): Stringa JSON grezza ricevuta dal WebSocket.
        """
        try:
            env = WsEnvelope.from_json(raw)
        except ValueError:
            logger.debug("Messaggio WS non decodificabile: %s", raw[:200])
            return

        if env.arg is None or env.arg.get("topic") != "kline":
            return
        if env.data is None:
            return

        if env.ts is not None:
            self.last_server_ts = int(env.ts)

        for item in env.data:
            candle = self._parse_kline_item(item)
            if candle is None:
                continue
            await self._handle_kline(candle)

    def _parse_kline_item(self, item: dict[str, Any]) -> Candle | None:
        """Converte un singolo dizionario di dati kline grezzi in un'istanza `Candle` aperta.

        Args:
            item (dict[str, Any]): Payload grezzo della kline WebSocket.

        Returns:
            Candle | None: Istanza della candela aperta (`is_closed=False`), o None se malformata.
        """
        try:
            candle = Candle(
                timestamp=int(item["start"]),
                open=float(item["open"]),
                high=float(item["high"]),
                low=float(item["low"]),
                close=float(item["close"]),
                volume_base=float(item["volume"]),
                volume_quote=float(item["turnover"]),
                is_closed=False,   # il WS non marca chiusura; lo fa il watermark
            )
        except (KeyError, TypeError, ValueError) as e:
            logger.debug("Candela WS malformata: %s | %s", item, e)
            return None

        if not candle.is_valid():
            logger.warning("Candela WS con valori non finiti scartata: %s", item)
            return None

        return candle

    async def _handle_kline(self, current: Candle) -> None:
        """Applica la logica di watermark basata sui timestamp per chiudere la candela precedente.

        Se il timestamp della candela corrente supera quello della candela live precedente,
        contrassegna la precedente come chiusa e la inoltra alla pipeline Redis.

        Args:
            current (Candle): Candela corrente ricevuta dal flusso live.
        """
        if self._live_candle is not None and current.timestamp > self._live_candle.timestamp:
            self._live_candle.is_closed = True
            await self.process_live_candle(self._live_candle)

        self._live_candle = current
        await self.process_live_candle(self._live_candle)


    async def _flush_live_candle_if_expired(self) -> None:
        """Forza la chiusura e il salvataggio della candela live se il suo timeframe risulta scaduto.

        Utile per preservare il flusso su coppie di criptovalute a bassa liquidità in cui
        potrebbero mancare tick di aggiornamento per l'intera durata della candela.
        """
        if self._live_candle is None:
            return
        now_ms = self.last_server_ts or self.get_synced_now_ms()
        if now_ms >= self._live_candle.timestamp + self.tf_ms:
            self._live_candle.is_closed = True
            await self.process_live_candle(self._live_candle)
            self._live_candle = None

    async def _periodic_flush(self) -> None:
        """Task di background continuo che invoca periodicamente il controllo di scadenza della candela live."""
        try:
            while True:
                _ = await asyncio.sleep(self._flush_interval)
                try:
                    await self._flush_live_candle_if_expired()
                except FatalWorkerError as e:
                    logger.error("Errore fatale Redis durante il flush live candle: %s", e, exc_info=True)
                    raise   # fatale (failure threshold Redis)
                except Exception:
                    logger.exception("Errore in _flush_live_candle_if_expired")
        except asyncio.CancelledError:
            logger.info("🛑 Disconnessione WebSocket Bitget in corso...")
            raise

    async def _run_ws_listener(self) -> None:
        """Sottoscrive il canale kline e avvia il client WS (bloccante).

        Invocato dal base in un task dedicato. Il client WS (`start()`) blocca
        fino a stop o crash del watchdog; la callback è `self._on_ws_message`
        (ereditata dal base: accoda e basta).
        """
        try:
            await self.sync_time()
        except Exception as e:
            logger.warning("sync_time fallito prima del live: %s", e)

        req = SubscribeReq.kline(self._inst_type_v3(), self.symbol, self._interval_v3())
        logger.info(
            "Sottoscrizione WS kline: %s / %s / %s",
            req.inst_type, req.symbol, req.interval,
        )
        await self.ws_client.subscribe([req], callback=self._on_ws_message)
        await self.ws_client.start()

    async def _stop_ws_listener(self) -> None:
        """Chiude il client WebSocket (idempotente)."""
        await self.ws_client.stop()

    def _extra_background_tasks(self) -> list[asyncio.Task]:
        """Task di flush periodico della candela live scaduta."""
        return [
            asyncio.create_task(
                self._periodic_flush(),
                name=f"{self.symbol}:{self.timeframe}:flush",
            )
        ]

    # ------------------------------------------------------------------
    # Health check
    # ------------------------------------------------------------------
    
    def _health_details(self) -> dict[str, Any]:
        details = super()._health_details()  # base: warmup_done, last_saved_age_sec, counters
        ws = self.ws_client
        if ws is not None and hasattr(ws, "is_connected"):
            details["ws_connected"] = ws.is_connected
        rest = self.rest_client
        if rest is not None:
            details["cb_api"] = rest.http.cb_state
            details["clock_offset_ms"] = rest.clock_offset_ms
        return details