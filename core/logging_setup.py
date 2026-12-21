"""Configurazione del logging centralizzata.

Unico punto in cui il root logger è configurato. Nessun modulo chiama
`logging.basicConfig()`. I moduli usano solo `logger = logging.getLogger(__name__)`.
"""
import datetime
import json
import logging
import sys
from typing import Any

# Logger rumorosi di terze parti: a WARNING quando l'app è in INFO/DEBUG
_NOISY_LOGGERS = (
    "asyncio", "websockets", "websockets.client", "websockets.protocol",
    "aiohttp", "aiohttp.client", "aiohttp.access",
    "redis", "redis.asyncio",
    "urllib3",
)

# Attributi standard di LogRecord: non vanno duplicati nel payload JSON.
# Set basato sui docs Python + taskName (3.12+).
_RESERVED_ATTRS = frozenset({
    "args", "asctime", "created", "exc_info", "exc_text", "filename",
    "funcName", "levelname", "levelno", "lineno", "module", "msecs",
    "message", "msg", "name", "pathname", "process", "processName",
    "relativeCreated", "stack_info", "thread", "threadName", "taskName",
})

class JsonFormatter(logging.Formatter):
    """Formatter che serializza ogni LogRecord in una riga JSON.

    Campi fissi: ts (ISO 8601 UTC), level, logger, message, module, func, line.
    Campi opzionali: exc (se `exc_info`), stack (se `stack_info`).
    Campi extra: ogni chiave passata via `extra={"k": v}` o `LoggerAdapter`
    viene aggiunta al payload. Valori non serializzabili sono convertiti con repr().

    Il messaggio è già risolto (record.getMessage()): la formattazione lazy
    `logger.info("msg %s", x)` produce `"message": "msg x"`.
    """

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.datetime.fromtimestamp(
                record.created, tz=datetime.timezone.utc
            ).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "module": record.module,
            "func": record.funcName,
            "line": record.lineno,
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack"] = self.formatStack(record.stack_info)
        for key, value in record.__dict__.items():
            if key in _RESERVED_ATTRS or key.startswith("_"):
                continue
            try:
                json.dumps(value)
                payload[key] = value
            except (TypeError, ValueError):
                payload[key] = repr(value)
        return json.dumps(payload, ensure_ascii=False)


def configure(
    level: str = "INFO",
    *,
    json_format: bool = False,
    force: bool = True,
) -> logging.Logger:
    """Configura il root logger. Idempotente se force=True.

    Args:
        level: livello del root logger (DEBUG, INFO, WARNING, ERROR, CRITICAL).
        json_format: se True, usa JsonFormatter (A7). Se False, formato testo.
        force: se True, rimuove handler preesistenti (evita duplicazione in test).

    Returns:
        Il root logger configurato (comodo nei test).
    """
    root = logging.getLogger()

    if force:
        for h in list(root.handlers):
            root.removeHandler(h)

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter() if json_format else _text_formatter())

    root.addHandler(handler)
    root.setLevel(level.upper())

    # Silenzia i logger rumorosi al livello minimo WARNING, indipendentemente
    # dal livello del root.
    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)

    return root


def _text_formatter() -> logging.Formatter:
    return logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )