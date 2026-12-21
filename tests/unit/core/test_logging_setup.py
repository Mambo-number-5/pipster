"""Unit test per core.logging_setup (A9, A7).

Verifica:
- JsonFormatter: campi fissi, exception, extra, non-serializzabili, lazy formatting, unicode
- configure(): json vs text, force, silenziamento logger rumorosi, livello root
"""
import io
import json
import logging
import unittest
from typing import Any

from core.logging_setup import JsonFormatter, configure


# --------------------------------------------------------------------------
# Helper: cattura l'output del logger in un buffer
# --------------------------------------------------------------------------

def _capture_logging(logger: logging.Logger) -> tuple[logging.Logger, io.StringIO, logging.Handler]:
    """Sostituisce gli handler del logger con uno StreamHandler su StringIO.

    Uso tipico:
        logger, buf, handler = _capture_logging(logging.getLogger("test"))
        try:
            ...
        finally:
            logger.removeHandler(handler)
    """
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    return logger, buf, handler


class _NoFilterHandler(logging.Handler):
    """Handler che non filtra: utile per testare il formatter direttamente."""
    pass


# --------------------------------------------------------------------------
# JsonFormatter
# --------------------------------------------------------------------------

class TestJsonFormatter(unittest.TestCase):
    """Serializzazione di un LogRecord a JSON."""

    def _record(self, **kwargs) -> logging.LogRecord:
        defaults: dict[str, Any] = dict(
            name="pipster.test",
            level=logging.INFO,
            pathname="x.py",
            lineno=42,
            msg="hello",
            args=(),
            exc_info=None,
        )
        defaults.update(kwargs)
        return logging.LogRecord(**defaults)

    def test_basic_fields(self):
        formatter = JsonFormatter()
        record = self._record(msg="ciao %s", args=("mondo",))
        payload = json.loads(formatter.format(record))

        self.assertEqual(payload["message"], "ciao mondo")
        self.assertEqual(payload["level"], "INFO")
        self.assertEqual(payload["logger"], "pipster.test")
        self.assertEqual(payload["line"], 42)
        self.assertIn("ts", payload)
        self.assertIn("module", payload)
        self.assertIn("func", payload)

    def test_ts_is_iso8601_utc(self):
        formatter = JsonFormatter()
        record = self._record()
        payload = json.loads(formatter.format(record))
        # Esempio: 2026-12-20T10:00:00+00:00
        self.assertIn("T", payload["ts"])
        self.assertTrue(payload["ts"].endswith("+00:00"))

    def test_exception_is_included(self):
        formatter = JsonFormatter()
        try:
            raise ValueError("boom")
        except ValueError:
            import sys
            record = self._record(exc_info=sys.exc_info())
        payload = json.loads(formatter.format(record))
        self.assertIn("exc", payload)
        self.assertIn("ValueError", payload["exc"])
        self.assertIn("boom", payload["exc"])

    def test_stack_info_is_included(self):
        formatter = JsonFormatter()
        record = self._record(sinfo="line1\nline2")
        payload = json.loads(formatter.format(record))
        self.assertIn("stack", payload)
        self.assertIn("line1", payload["stack"])

    def test_extra_fields_included(self):
        formatter = JsonFormatter()
        record = self._record()
        record.__dict__["symbol"] = "BTCUSDT"
        record.__dict__["timeframe"] = "1m"
        payload = json.loads(formatter.format(record))
        self.assertEqual(payload["symbol"], "BTCUSDT")
        self.assertEqual(payload["timeframe"], "1m")

    def test_extra_non_serializable_is_repr(self):
        formatter = JsonFormatter()
        record = self._record()
        record.__dict__["weird"] = object()
        payload = json.loads(formatter.format(record))
        self.assertIn("weird", payload)
        self.assertIsInstance(payload["weird"], str)
        self.assertIn("object", payload["weird"])

    def test_unicode_preserved(self):
        formatter = JsonFormatter()
        record = self._record(msg="città àèìòù 日本語")
        raw = formatter.format(record)
        # ensure_ascii=False → caratteri non ASCII presenti nel JSON grezzo
        self.assertIn("città", raw)
        payload = json.loads(raw)
        self.assertEqual(payload["message"], "città àèìòù 日本語")

    def test_reserved_attrs_not_duplicated(self):
        formatter = JsonFormatter()
        record = self._record()
        payload = json.loads(formatter.format(record))
        # i nomi riservati non devono comparire come campi separati
        # (es. `name` è usato come `logger`, non come `name` separato)
        self.assertNotIn("name", payload)
        self.assertNotIn("levelno", payload)
        self.assertNotIn("lineno", payload)
        self.assertNotIn("pathname", payload)

    def test_private_attrs_excluded(self):
        formatter = JsonFormatter()
        record = self._record()
        record.__dict__["_internal"] = "should_not_appear"
        payload = json.loads(formatter.format(record))
        self.assertNotIn("_internal", payload)


# --------------------------------------------------------------------------
# configure()
# --------------------------------------------------------------------------

class TestConfigure(unittest.TestCase):
    """configure() sceglie il formatter, gestisce force, silenzia i rumorosi."""

    def _cleanup_root(self):
        """Rimuove tutti gli handler dal root (per non sporcare tra test)."""
        root = logging.getLogger()
        for h in list(root.handlers):
            root.removeHandler(h)

    def tearDown(self):
        self._cleanup_root()

    def test_json_format_uses_json_formatter(self):
        self._cleanup_root()
        root = configure(level="INFO", json_format=True, force=True)
        try:
            self.assertEqual(len(root.handlers), 1)
            self.assertIsInstance(root.handlers[0].formatter, JsonFormatter)
        finally:
            self._cleanup_root()

    def test_text_format_uses_text_formatter(self):
        self._cleanup_root()
        root = configure(level="INFO", json_format=False, force=True)
        try:
            self.assertEqual(len(root.handlers), 1)
            self.assertNotIsInstance(root.handlers[0].formatter, JsonFormatter)
        finally:
            self._cleanup_root()

    def test_force_removes_existing_handlers(self):
        self._cleanup_root()
        root = logging.getLogger()
        root.addHandler(logging.NullHandler())
        root.addHandler(logging.NullHandler())
        self.assertEqual(len(root.handlers), 2)

        configure(level="INFO", json_format=False, force=True)
        self.assertEqual(len(root.handlers), 1)
        self._cleanup_root()

    def test_level_is_set(self):
        self._cleanup_root()
        for lvl in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
            configure(level=lvl, json_format=False, force=True)
            self.assertEqual(logging.getLogger().level, getattr(logging, lvl))
        self._cleanup_root()

    def test_noisy_loggers_silenced(self):
        self._cleanup_root()
        configure(level="DEBUG", json_format=False, force=True)
        try:
            for name in ("asyncio", "websockets", "aiohttp", "redis", "urllib3"):
                self.assertEqual(
                    logging.getLogger(name).level,
                    logging.WARNING,
                    f"{name} non è a WARNING",
                )
        finally:
            self._cleanup_root()

    def test_configure_returns_root(self):
        self._cleanup_root()
        root = configure(level="INFO", json_format=False, force=True)
        self.assertIs(root, logging.getLogger())
        self._cleanup_root()


if __name__ == "__main__":
    from core.logging_setup import configure as _configure
    _configure(level="INFO")
    unittest.main()