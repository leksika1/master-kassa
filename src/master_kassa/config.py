import os
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy import URL

# The Go worker multiplies a signed 64-bit nanosecond duration by three.
MAX_REMINDER_HOURS = ((2**63 - 1) // 3) / 3_600_000_000_000
SERVICE_TIME = timezone(timedelta(hours=3), "MSK")


def available_cpu_count() -> int:
    return getattr(os, "process_cpu_count", os.cpu_count)() or 1


class ConsentSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_ignore_empty=True, extra="ignore", hide_input_in_errors=True,
    )

    consent_reminder_minutes: Annotated[tuple[int, int], NoDecode] = (15, 60)
    consent_evening_time: time = time(19)
    quiet_hours: Annotated[tuple[time, time], NoDecode] = (time(22), time(9))
    consent_ttl_hours: float = Field(default=24, gt=0, allow_inf_nan=False)

    @field_validator("consent_reminder_minutes", mode="before")
    @classmethod
    def split_reminder_minutes(cls, value):
        return value.split(",") if isinstance(value, str) else value

    @field_validator("consent_reminder_minutes")
    @classmethod
    def check_reminder_minutes(cls, value: tuple[int, int]) -> tuple[int, int]:
        first, second = value
        if not 0 < first < second:
            raise ValueError("Use two positive reminder intervals in increasing order")
        return value

    @field_validator("quiet_hours", mode="before")
    @classmethod
    def split_quiet_hours(cls, value):
        return value.split("-") if isinstance(value, str) else value

    @field_validator("quiet_hours")
    @classmethod
    def check_quiet_hours(cls, value: tuple[time, time]) -> tuple[time, time]:
        if any(boundary.tzinfo is not None for boundary in value):
            raise ValueError("Use local service time for quiet hours")
        return value

    @field_validator("consent_evening_time")
    @classmethod
    def check_evening_time(cls, value: time) -> time:
        if value.tzinfo is not None:
            raise ValueError("Use local service time for the evening reminder")
        return value

    def quiet_until(self, at: datetime) -> datetime | None:
        start, end = self.quiet_hours
        local = at.astimezone(SERVICE_TIME)
        day, current = local.date(), local.time()
        if start <= current < end or (start > end and current < end):
            return datetime.combine(day, end, SERVICE_TIME)
        if start > end and current >= start:
            return datetime.combine(day + timedelta(days=1), end, SERVICE_TIME)
        return None


class Settings(ConsentSettings):
    database_url: SecretStr = SecretStr(
        "postgresql+asyncpg://master_kassa@127.0.0.1:5432/master_kassa"
    )
    database_host: str = "127.0.0.1"
    postgres_password: SecretStr | None = None
    codifier_path: Path = Path("codifiers/auto_service.yaml")
    business_key: str = "demo"
    mcp_mode: Literal["real", "fake"] = "fake"
    owner_tg_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)
    master_tg_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)
    telegram_bot_token: SecretStr | None = None
    telegram_api_base: str | None = None
    telegram_proxy: SecretStr | None = None
    production: bool = False
    mcp_url: str | None = None
    yookassa_mcp_token: SecretStr | None = None
    mcp_timeout_seconds: float = Field(default=12, gt=0, le=120)
    mcp_read_attempts: int = Field(default=3, ge=1, le=5)
    mcp_tools_schema: Path | None = None
    payment_return_url: str = "https://t.me/"
    llm_base_url: str | None = None
    llm_api_key: SecretStr | None = None
    llm_model: str | None = None
    llm_proxy: SecretStr | None = None
    stt_mode: Literal["local", "api"] = "local"
    stt_base_url: str | None = None
    stt_api_key: SecretStr | None = None
    stt_model: str | None = None
    stt_device: Literal["cpu", "cuda", "auto"] = "cpu"
    stt_compute_type: str = "int8"
    stt_cpu_threads: int = Field(default_factory=available_cpu_count, ge=1)
    stt_timeout_seconds: float = Field(default=30, gt=0, le=120)
    poll_seconds: float = Field(default=5, gt=0)
    reminder_hours: float = Field(default=24, gt=0)
    owner_digest_enabled: bool = False
    owner_digest_time: time = time(9)

    @model_validator(mode="after")
    def validate_production_mcp(self):
        if self.production and self.mcp_mode != "real":
            raise ValueError("Укажите MCP_MODE=real в production.")
        if self.production and (
            self.yookassa_mcp_token is None or not self.yookassa_mcp_token.get_secret_value().strip()
        ):
            raise ValueError("Укажите YOOKASSA_MCP_TOKEN в production.")
        return self

    @field_validator("telegram_proxy", "llm_proxy")
    @classmethod
    def validate_proxy(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        raw_url = value.get_secret_value()
        try:
            url = urlsplit(raw_url)
            port = url.port
        except ValueError:
            raise ValueError("Proxy URL must have a valid host and port") from None
        if url.scheme not in {"http", "https", "socks5"}:
            raise ValueError("Proxy scheme must be http://, https:// or socks5://")
        if (not url.hostname or not port or url.path not in ("", "/") or url.query or url.fragment
                or any(char.isspace() for char in raw_url)):
            raise ValueError("Proxy URL must contain a host and port, without a path, query or fragment")
        return value

    @field_validator("owner_digest_time")
    @classmethod
    def local_digest_time(cls, value: time) -> time:
        if value.tzinfo is not None:
            raise ValueError("Use local Moscow time without a timezone")
        return value

    @field_validator("reminder_hours")
    @classmethod
    def validate_reminder_hours(cls, value: float) -> float:
        if value > MAX_REMINDER_HOURS:
            raise ValueError("Интервал напоминаний вне допустимого диапазона.") from None
        if not timedelta(hours=value):
            raise ValueError("Интервал напоминаний слишком мал.")
        return value

    @property
    def database_connection_url(self) -> str:
        if "database_url" in self.model_fields_set:
            return self.database_url.get_secret_value()
        password = self.postgres_password.get_secret_value() if self.postgres_password else None
        return URL.create(
            "postgresql+asyncpg", username="master_kassa", password=password,
            host=self.database_host, port=5432, database="master_kassa",
        ).render_as_string(hide_password=False)

    @field_validator("master_tg_ids", "owner_tg_ids", mode="before")
    @classmethod
    def parse_ids(cls, value: object) -> object:
        if isinstance(value, str):
            value = [int(part.strip()) for part in value.split(",") if part.strip()]
        if isinstance(value, list) and any(int(actor) <= 0 for actor in value):
            raise ValueError("Telegram IDs must be positive")
        return value

    @field_validator("owner_tg_ids")
    @classmethod
    def require_owners_in_real_mode(cls, value: list[int], info: ValidationInfo) -> list[int]:
        if info.data.get("mcp_mode") == "real" and not value:
            raise ValueError("Укажите хотя бы один Telegram ID владельца при MCP_MODE=real.")
        return value
