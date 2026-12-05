from datetime import time
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy import URL


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_ignore_empty=True, extra="ignore")

    database_url: SecretStr = SecretStr(
        "postgresql+asyncpg://master_kassa@127.0.0.1:5432/master_kassa"
    )
    database_host: str = "127.0.0.1"
    postgres_password: SecretStr | None = None
    codifier_path: Path = Path("codifiers/auto_service.yaml")
    business_key: str = "demo"
    owner_tg_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)
    master_tg_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)
    telegram_bot_token: SecretStr | None = None
    mcp_mode: Literal["real", "fake"] = "fake"
    yookassa_mcp_token: SecretStr | None = None
    mcp_timeout_seconds: float = Field(default=12, gt=0, le=120)
    mcp_read_attempts: int = Field(default=3, ge=1, le=5)
    mcp_tools_schema: Path | None = None
    payment_return_url: str = "https://t.me/"
    llm_base_url: str | None = None
    llm_api_key: SecretStr | None = None
    llm_model: str | None = None
    stt_mode: Literal["local", "api"] = "local"
    stt_base_url: str | None = None
    stt_api_key: SecretStr | None = None
    stt_model: str | None = None
    stt_device: Literal["cpu", "cuda", "auto"] = "cpu"
    stt_compute_type: str = "default"
    poll_seconds: float = Field(default=5, gt=0)
    reminder_hours: float = Field(default=24, gt=0)
    owner_digest_enabled: bool = False
    owner_digest_time: time = time(9)

    @field_validator("owner_digest_time")
    @classmethod
    def local_digest_time(cls, value: time) -> time:
        if value.tzinfo is not None:
            raise ValueError("Use local Moscow time without a timezone")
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
