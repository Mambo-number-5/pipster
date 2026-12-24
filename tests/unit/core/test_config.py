"""Unit test per core.config (A9).

Verifica validazione pydantic-settings, isolamento dei prefix,
caricamento da file .env, masking dei secret e immutabilità (frozen).

Convenzioni:
- Nessun assert su default (i default possono cambiare: metti un test
  dedicato se vuoi testarli esplicitamente).
- Asserzioni strutturali (loc) invece di stringhe del messaggio errore.
- Eccezioni specifiche invece di Exception generica.
"""
import os
import tempfile
import unittest
from unittest.mock import patch

from pydantic import ValidationError

from core.config import load_settings


# --------------------------------------------------------------------------
# Load minimo e campi obbligatori
# --------------------------------------------------------------------------

class TestConfigLoads(unittest.TestCase):
    """Load con env minimale: verifica che il caricamento riesca."""

    def test_loads_with_minimal_env(self):
        with patch.dict(os.environ, {"RATE_LIMIT_EXPECTED_WORKERS": "1"}, clear=True):
            s = load_settings(_env_file=None)
        # non si asserisce il default: si verifica che il load sia andato a buon fine
        # e che il campo required sia popolato.
        self.assertEqual(s.rate_limit.expected_workers, 1)
        self.assertIsInstance(s.core.symbol, str)
        self.assertIsInstance(s.core.timeframe, str)

    def test_log_json_parses_bool(self):
        with patch.dict(os.environ, {
            "RATE_LIMIT_EXPECTED_WORKERS": "1",
            "LOG_JSON": "true",
        }, clear=True):
            s = load_settings(_env_file=None)
        self.assertTrue(s.core.log_json)


class TestRequiredFields(unittest.TestCase):
    """Campi obbligatori: l'assenza deve far fallire il boot."""

    def test_missing_expected_workers_raises(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValidationError) as ctx:
                load_settings(_env_file=None)
        # verifica strutturale via loc (non stringa del messaggio)
        locs = [e["loc"] for e in ctx.exception.errors()]
        self.assertTrue(
            any("expected_workers" in loc for loc in locs),
            f"expected_workers non in {locs}",
        )

    def test_invalid_type_raises(self):
        with patch.dict(os.environ, {"RATE_LIMIT_EXPECTED_WORKERS": "abc"}, clear=True):
            with self.assertRaises(ValidationError):
                load_settings(_env_file=None)


# --------------------------------------------------------------------------
# Vincoli numerici (ge/le/gt)
# --------------------------------------------------------------------------

class TestRangeValidation(unittest.TestCase):
    """Vincoli ge/le/gt sui campi numerici."""

    def test_safety_factor_out_of_range_raises(self):
        for bad in ("0", "1.5", "-0.1"):
            with patch.dict(os.environ, {
                "RATE_LIMIT_EXPECTED_WORKERS": "1",
                "RATE_LIMIT_SAFETY_FACTOR": bad,
            }, clear=True):
                with self.assertRaises(ValidationError, msg=f"safety_factor={bad}"):
                    load_settings(_env_file=None)

    def test_expected_workers_must_be_positive(self):
        for bad in ("0", "-1"):
            with patch.dict(os.environ, {
                "RATE_LIMIT_EXPECTED_WORKERS": bad,
            }, clear=True):
                with self.assertRaises(ValidationError, msg=f"expected_workers={bad}"):
                    load_settings(_env_file=None)

    def test_cooldown_sec_non_negative(self):
        with patch.dict(os.environ, {
            "RATE_LIMIT_EXPECTED_WORKERS": "1",
            "RATE_LIMIT_COOLDOWN_SEC": "-1",
        }, clear=True):
            with self.assertRaises(ValidationError):
                load_settings(_env_file=None)

    def test_warmup_candles_range(self):
        for bad in ("-1", "1001"):
            with patch.dict(os.environ, {
                "RATE_LIMIT_EXPECTED_WORKERS": "1",
                "WARMUP_CANDLES": bad,
            }, clear=True):
                with self.assertRaises(ValidationError, msg=f"warmup_candles={bad}"):
                    load_settings(_env_file=None)

    def test_redis_port_range(self):
        for bad in ("0", "65536"):
            with patch.dict(os.environ, {
                "RATE_LIMIT_EXPECTED_WORKERS": "1",
                "REDIS_PORT": bad,
            }, clear=True):
                with self.assertRaises(ValidationError, msg=f"redis_port={bad}"):
                    load_settings(_env_file=None)

    def test_bitget_max_candles_range(self):
        for bad in ("0", "1001"):
            with patch.dict(os.environ, {
                "RATE_LIMIT_EXPECTED_WORKERS": "1",
                "BITGET_MAX_CANDLES": bad,
            }, clear=True):
                with self.assertRaises(ValidationError, msg=f"max_candles={bad}"):
                    load_settings(_env_file=None)

    def test_queue_maxsize_positive(self):
        with patch.dict(os.environ, {
            "RATE_LIMIT_EXPECTED_WORKERS": "1",
            "QUEUE_MAXSIZE": "0",
        }, clear=True):
            with self.assertRaises(ValidationError):
                load_settings(_env_file=None)

    def test_put_timeout_positive(self):
        with patch.dict(os.environ, {
            "RATE_LIMIT_EXPECTED_WORKERS": "1",
            "PUT_TIMEOUT": "0",
        }, clear=True):
            with self.assertRaises(ValidationError):
                load_settings(_env_file=None)

    def test_redis_timeouts_positive(self):
        for key in ("REDIS_SOCKET_TIMEOUT", "REDIS_SOCKET_CONNECT_TIMEOUT"):
            with patch.dict(os.environ, {
                "RATE_LIMIT_EXPECTED_WORKERS": "1",
                key: "0",
            }, clear=True):
                with self.assertRaises(ValidationError, msg=key):
                    load_settings(_env_file=None)

    def test_health_port_range(self):
        for bad in ("0", "65536"):
            with patch.dict(os.environ, {
                "RATE_LIMIT_EXPECTED_WORKERS": "1",
                "HEALTH_PORT": bad,
            }, clear=True):
                with self.assertRaises(ValidationError, msg=f"health_port={bad}"):
                    load_settings(_env_file=None)


# --------------------------------------------------------------------------
# Literal e pattern
# --------------------------------------------------------------------------

class TestLiteralValidation(unittest.TestCase):
    """I campi Literal devono rifiutare valori non nell'enum."""

    def test_timeframe_literal_rejects_invalid(self):
        with patch.dict(os.environ, {
            "RATE_LIMIT_EXPECTED_WORKERS": "1",
            "TIMEFRAME": "2m",
        }, clear=True):
            with self.assertRaises(ValidationError):
                load_settings(_env_file=None)

    def test_inst_type_literal_rejects_invalid(self):
        with patch.dict(os.environ, {
            "RATE_LIMIT_EXPECTED_WORKERS": "1",
            "INST_TYPE": "INVALID",
        }, clear=True):
            with self.assertRaises(ValidationError):
                load_settings(_env_file=None)

    def test_log_level_literal_rejects_invalid(self):
        with patch.dict(os.environ, {
            "RATE_LIMIT_EXPECTED_WORKERS": "1",
            "LOG_LEVEL": "VERBOSE",
        }, clear=True):
            with self.assertRaises(ValidationError):
                load_settings(_env_file=None)


class TestPatternValidation(unittest.TestCase):
    """Pattern regex sul simbolo."""

    def test_symbol_rejects_slash(self):
        with patch.dict(os.environ, {
            "RATE_LIMIT_EXPECTED_WORKERS": "1",
            "SYMBOL": "BTC/USDT",
        }, clear=True):
            with self.assertRaises(ValidationError):
                load_settings(_env_file=None)

    def test_symbol_rejects_lowercase(self):
        with patch.dict(os.environ, {
            "RATE_LIMIT_EXPECTED_WORKERS": "1",
            "SYMBOL": "btcusdt",
        }, clear=True):
            with self.assertRaises(ValidationError):
                load_settings(_env_file=None)


# --------------------------------------------------------------------------
# Bitget: credenziali e masking
# --------------------------------------------------------------------------

class TestBitgetSettings(unittest.TestCase):
    """Credenziali Bitget: obbligatorie se private=True, masked in repr."""

    def test_private_requires_credentials(self):
        with patch.dict(os.environ, {
            "RATE_LIMIT_EXPECTED_WORKERS": "1",
            "BITGET_PRIVATE": "true",
        }, clear=True):
            with self.assertRaises(ValidationError):
                load_settings(_env_file=None)

    def test_private_requires_all_three(self):
        # presente solo api_key: mancano secret e passphrase → errore
        with patch.dict(os.environ, {
            "RATE_LIMIT_EXPECTED_WORKERS": "1",
            "BITGET_PRIVATE": "true",
            "BITGET_API_KEY": "k",
        }, clear=True):
            with self.assertRaises(ValidationError):
                load_settings(_env_file=None)

    def test_private_with_whitespace_passphrase_raises(self):
        # passphrase = "   " deve essere considerata vuota
        with patch.dict(os.environ, {
            "RATE_LIMIT_EXPECTED_WORKERS": "1",
            "BITGET_PRIVATE": "true",
            "BITGET_API_KEY": "k",
            "BITGET_API_SECRET": "s",
            "BITGET_PASSPHRASE": "   ",
        }, clear=True):
            with self.assertRaises(ValidationError):
                load_settings(_env_file=None)

    def test_private_true_with_credentials_ok(self):
        with patch.dict(os.environ, {
            "RATE_LIMIT_EXPECTED_WORKERS": "1",
            "BITGET_PRIVATE": "true",
            "BITGET_API_KEY": "k",
            "BITGET_API_SECRET": "s",
            "BITGET_PASSPHRASE": "p",
        }, clear=True):
            s = load_settings(_env_file=None)
        self.assertTrue(s.bitget.private)
        self.assertEqual(s.bitget.api_key.get_secret_value(), "k")

    def test_secrets_masked_in_repr(self):
        with patch.dict(os.environ, {
            "RATE_LIMIT_EXPECTED_WORKERS": "1",
            "BITGET_API_KEY": "my-secret-key",
            "BITGET_API_SECRET": "my-secret",
            "BITGET_PASSPHRASE": "my-pass",
        }, clear=True):
            s = load_settings(_env_file=None)
        self.assertNotIn("my-secret-key", str(s))
        self.assertNotIn("my-secret-key", repr(s))
        self.assertNotIn("my-secret-key", str(s.bitget))
        self.assertNotIn("my-secret", str(s.bitget))
        self.assertNotIn("my-pass", str(s.bitget))


# --------------------------------------------------------------------------
# Frozen (immutabilità)
# --------------------------------------------------------------------------

class TestFrozen(unittest.TestCase):
    """Settings e le sezioni sono immutabili (frozen=True)."""

    def test_frozen_section(self):
        with patch.dict(os.environ, {"RATE_LIMIT_EXPECTED_WORKERS": "1"}, clear=True):
            s = load_settings(_env_file=None)
        # pydantic v2: ValidationError su frozen_instance;
        # AttributeError/TypeError coprono varianti/versioni future.
        with self.assertRaises((AttributeError, TypeError, ValidationError)):
            s.core.symbol = "ETHUSDT"  # type: ignore[misc]

    def test_frozen_section_bitget(self):
        with patch.dict(os.environ, {"RATE_LIMIT_EXPECTED_WORKERS": "1"}, clear=True):
            s = load_settings(_env_file=None)
        with self.assertRaises((AttributeError, TypeError, ValidationError)):
            s.bitget.demo = True  # type: ignore[misc]

    def test_frozen_settings_top_level(self):
        with patch.dict(os.environ, {"RATE_LIMIT_EXPECTED_WORKERS": "1"}, clear=True):
            s = load_settings(_env_file=None)
        with self.assertRaises((AttributeError, TypeError, ValidationError)):
            s.bitget = s.bitget  # type: ignore[misc]


# --------------------------------------------------------------------------
# Isolamento dei prefix
# --------------------------------------------------------------------------

class TestEnvPrefixIsolation(unittest.TestCase):
    """Variabili con nome simile non devono finire nella sezione sbagliata."""

    def test_redis_queue_maxsize_not_in_queue(self):
        with patch.dict(os.environ, {
            "RATE_LIMIT_EXPECTED_WORKERS": "1",
            "REDIS_QUEUE_MAXSIZE": "999",
        }, clear=True):
            s = load_settings(_env_file=None)
        self.assertNotEqual(s.queue.queue_maxsize, 999)

    def test_bitget_symbol_not_in_core(self):
        with patch.dict(os.environ, {
            "RATE_LIMIT_EXPECTED_WORKERS": "1",
            "BITGET_SYMBOL": "ETHUSDT",
        }, clear=True):
            s = load_settings(_env_file=None)
        self.assertNotEqual(s.core.symbol, "ETHUSDT")

    def test_rate_limit_symbol_not_in_core(self):
        with patch.dict(os.environ, {
            "RATE_LIMIT_EXPECTED_WORKERS": "1",
            "RATE_LIMIT_SYMBOL": "ETHUSDT",
        }, clear=True):
            s = load_settings(_env_file=None)
        self.assertNotEqual(s.core.symbol, "ETHUSDT")


# --------------------------------------------------------------------------
# Caricamento da file .env (path non esercitato con _env_file=None)
# --------------------------------------------------------------------------

class TestEnvFileLoading(unittest.TestCase):
    """Il path `load_settings()` con file .env reale va esercitato."""

    def test_loads_from_actual_env_file(self):
        with tempfile.TemporaryDirectory() as td:
            env_file = os.path.join(td, ".env")
            with open(env_file, "w") as f:
                f.write("RATE_LIMIT_EXPECTED_WORKERS=3\n")
                f.write("SYMBOL=ETHUSDT\n")
                f.write("LOG_JSON=true\n")
            with patch.dict(os.environ, {}, clear=True):
                s = load_settings(_env_file=env_file)
        self.assertEqual(s.rate_limit.expected_workers, 3)
        self.assertEqual(s.core.symbol, "ETHUSDT")
        self.assertTrue(s.core.log_json)

    def test_env_var_overrides_env_file(self):
        """Env vars hanno precedenza sul file .env (default pydantic-settings)."""
        with tempfile.TemporaryDirectory() as td:
            env_file = os.path.join(td, ".env")
            with open(env_file, "w") as f:
                f.write("RATE_LIMIT_EXPECTED_WORKERS=1\n")
                f.write("SYMBOL=BTCUSDT\n")
            with patch.dict(os.environ, {
                "RATE_LIMIT_EXPECTED_WORKERS": "5",
                "SYMBOL": "ETHUSDT",
            }, clear=True):
                s = load_settings(_env_file=env_file)
        self.assertEqual(s.rate_limit.expected_workers, 5)
        self.assertEqual(s.core.symbol, "ETHUSDT")


# --------------------------------------------------------------------------
# hide_input_in_errors
# --------------------------------------------------------------------------

class TestHideInputInErrors(unittest.TestCase):
    """hide_input_in_errors=True: il valore invalido non compare nel messaggio."""

    def test_invalid_value_not_in_error_message(self):
        with patch.dict(os.environ, {
            "RATE_LIMIT_EXPECTED_WORKERS": "1",
            "SYMBOL": "BTC/USDT",
        }, clear=True):
            with self.assertRaises(ValidationError) as ctx:
                load_settings(_env_file=None)
        # Con hide_input_in_errors=True, pydantic omette il campo `input`
        self.assertNotIn("BTC/USDT", str(ctx.exception))


if __name__ == "__main__":
    from core.logging_setup import configure
    configure(level="INFO")
    unittest.main()