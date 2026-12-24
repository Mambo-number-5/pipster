"""Configurazione centralizzata (ADR-A9).

Tutte le variabili d'ambiente sono validate al boot via pydantic-settings.
Se una variabile obbligatoria manca o è invalida, l'app non parte.

Uso:
    settings = load_settings()             # in main.py
    settings.core.symbol                   # accesso tipizzato
    settings.bitget.api_key.get_secret_value()   # solo dove serve

Mai istanziare Settings a livello di modulo: i test devono poter importare
il modulo senza leggere .env.
"""

from typing import Literal
from pydantic import BaseModel, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Type alias riusabili da Settings, test e moduli consumer.
type Timeframe = Literal["1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d"]
type InstType  = Literal["SPOT", "USDT-FUTURES", "COIN-FUTURES", "USDC-FUTURES"]
type LogLevel  = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


def _section_config(prefix: str = "") -> SettingsConfigDict:
    """Costruisce il SettingsConfigDict di una sezione con il suo env_prefix.

    Nota: usare la helper evita lo spread `**base_config, env_prefix=...`
    che Pylance non riesce a verificare (TypedDict + kwargs extra).
    """
    return SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
        hide_input_in_errors=True,
        env_prefix=prefix,
    )


class CoreSettings(BaseSettings):
    model_config = _section_config("")
    symbol: str = Field(default="BTCUSDT", pattern=r"^[A-Z0-9]+$")
    timeframe: Timeframe = "1m"
    inst_type: InstType = "SPOT"
    warmup_candles: int = Field(default=1000, ge=0, le=1000)
    log_level: LogLevel = "INFO"
    log_json: bool = False
    health_port: int = Field(default=8080, ge=1, le=65535)
    cb_failure_threshold: int = Field(default=3, ge=1)
    cb_open_sec: float = Field(default=30.0, gt=0)


class RedisSettings(BaseSettings):
    model_config = _section_config("REDIS_")
    host: str = "localhost"
    port: int = Field(default=6379, ge=1, le=65535)
    db: int = Field(default=0, ge=0)
    socket_timeout: float = Field(default=10.0, gt=0)
    socket_connect_timeout: float = Field(default=10.0, gt=0)


class BitgetSettings(BaseSettings):
    model_config = _section_config("BITGET_")
    api_key: SecretStr = SecretStr("")
    api_secret: SecretStr = SecretStr("")
    passphrase: SecretStr = SecretStr("")
    demo: bool = False
    private: bool = False
    max_candles: int = Field(default=1000, ge=1, le=1000)

    @model_validator(mode="after")
    def _check_private_credentials(self) -> "BitgetSettings":
        if self.private:
            for name, value in (
                ("BITGET_API_KEY", self.api_key),
                ("BITGET_API_SECRET", self.api_secret),
                ("BITGET_PASSPHRASE", self.passphrase),
            ):
                if not value.get_secret_value().strip():
                    raise ValueError(f"{name} obbligatoria con BITGET_PRIVATE=true")
        return self


class RateLimitSettings(BaseSettings):
    model_config = _section_config("RATE_LIMIT_")
    expected_workers: int = Field(ge=1)
    safety_factor: float = Field(default=0.8, gt=0.0, le=1.0)
    cooldown_sec: float = Field(default=5.0, ge=0.0)


class QueueSettings(BaseSettings):
    model_config = _section_config("")
    queue_maxsize: int = Field(default=2000, ge=1)
    put_timeout: float = Field(default=30.0, gt=0)


class Settings(BaseModel):
    model_config = {"frozen": True}
    core: CoreSettings
    redis: RedisSettings
    bitget: BitgetSettings
    rate_limit: RateLimitSettings
    queue: QueueSettings


def load_settings(_env_file: str | None = ".env") -> Settings:
    """Carica e valida la config. Solleva ValidationError se invalida.

    `_env_file=None` salta la lettura del file (per test).
    """
    return Settings(
        core=CoreSettings(_env_file=_env_file),          # type: ignore[call-arg]
        redis=RedisSettings(_env_file=_env_file),        # type: ignore[call-arg]
        bitget=BitgetSettings(_env_file=_env_file),      # type: ignore[call-arg]
        rate_limit=RateLimitSettings(_env_file=_env_file),  # type: ignore[call-arg]
        queue=QueueSettings(_env_file=_env_file),        # type: ignore[call-arg]
    )