from __future__ import annotations

import base64
import binascii
from functools import lru_cache
from pathlib import Path
from typing import Literal, Self

from pydantic import AliasChoices, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .bot_client import validate_bot_api_base_url


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        hide_input_in_errors=True,
    )

    app_name: str = Field(default="Telegram Proxy API", alias="APP_NAME")
    # Loopback by default; the container image sets 0.0.0.0 and Compose publishes it on loopback only.
    app_host: str = Field(default="127.0.0.1", alias="APP_HOST")
    app_port: int = Field(
        default=4040,
        validation_alias=AliasChoices("PORT", "APP_PORT"),
    )
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")

    telegram_api_id: int = Field(default=0, alias="TELEGRAM_API_ID")
    telegram_api_hash: SecretStr = Field(default=SecretStr(""), alias="TELEGRAM_API_HASH")
    telegram_session_name: str = Field(
        default="telegram_proxy",
        alias="TELEGRAM_SESSION_NAME",
    )
    telegram_session_string: SecretStr | None = Field(
        default=None,
        alias="TELEGRAM_SESSION_STRING",
    )
    telegram_session_dir: Path = Field(
        default=Path("/data/telegram"),
        alias="TELEGRAM_SESSION_DIR",
    )
    telegram_request_timeout: int = Field(default=10, alias="TELEGRAM_REQUEST_TIMEOUT")
    telegram_request_retries: int = Field(default=3, alias="TELEGRAM_REQUEST_RETRIES")
    telegram_connection_retries: int = Field(
        default=3,
        alias="TELEGRAM_CONNECTION_RETRIES",
    )
    telegram_retry_delay: int = Field(default=1, alias="TELEGRAM_RETRY_DELAY")
    # Seconds between Telethon health checks; the supervisor reconnects after Telethon's own retries give up.
    telegram_reconnect_interval: float = Field(default=5.0, alias="TELEGRAM_RECONNECT_INTERVAL", ge=0)
    telegram_flood_sleep_threshold: int = Field(
        default=5,
        alias="TELEGRAM_FLOOD_SLEEP_THRESHOLD",
    )
    telegram_entity_cache_limit: int = Field(
        default=5000,
        alias="TELEGRAM_ENTITY_CACHE_LIMIT",
    )
    telegram_history_wait_time: float = Field(
        default=1.0,
        alias="TELEGRAM_HISTORY_WAIT_TIME",
    )
    telegram_history_concurrency: int = Field(
        default=1,
        alias="TELEGRAM_HISTORY_CONCURRENCY",
    )
    telegram_album_window: int = Field(default=24, alias="TELEGRAM_ALBUM_WINDOW")
    # Account-safety pacing. Telegram publishes no limits for user accounts, so these are
    # conservative local budgets that keep request bursts and username lookups rare.
    telegram_max_concurrent_requests: int = Field(default=2, alias="TELEGRAM_MAX_CONCURRENT_REQUESTS", ge=1)
    telegram_min_request_interval: float = Field(default=0.35, alias="TELEGRAM_MIN_REQUEST_INTERVAL", ge=0)
    telegram_download_concurrency: int = Field(default=2, alias="TELEGRAM_DOWNLOAD_CONCURRENCY", ge=1)
    telegram_resolve_limit: int = Field(default=20, alias="TELEGRAM_RESOLVE_LIMIT", ge=1)
    telegram_resolve_window: int = Field(default=3600, alias="TELEGRAM_RESOLVE_WINDOW", ge=1)
    telegram_resolve_negative_ttl: int = Field(default=3600, alias="TELEGRAM_RESOLVE_NEGATIVE_TTL", ge=0)
    # Joining channels is the only write the API performs; keep it rare and serialized.
    telegram_join_limit: int = Field(default=20, alias="TELEGRAM_JOIN_LIMIT", ge=1)
    telegram_join_window: int = Field(default=3600, alias="TELEGRAM_JOIN_WINDOW", ge=1)
    # Peers that broke a batched dialogs lookup are skipped for this long, so polling stays one request.
    telegram_latest_nonmember_ttl: int = Field(default=600, alias="TELEGRAM_LATEST_NONMEMBER_TTL", ge=0)
    # Passive updates feed /updates/stream; Telethon fetches gap differences itself, outside the pacer.
    telegram_receive_updates: bool = Field(default=True, alias="TELEGRAM_RECEIVE_UPDATES")
    telegram_updates_queue_limit: int = Field(default=1000, alias="TELEGRAM_UPDATES_QUEUE_LIMIT", ge=1)
    # Kept below the CLI's 60 s stream read timeout.
    telegram_updates_ping_interval: float = Field(default=15, alias="TELEGRAM_UPDATES_PING_INTERVAL", gt=0, le=45)
    # ZIP bundles are spooled to disk before sending; larger media must be downloaded item by item.
    telegram_bundle_max_bytes: int = Field(default=256 * 1024 * 1024, alias="TELEGRAM_BUNDLE_MAX_BYTES", ge=1)

    telegram_bot_mode: Literal["off", "shadow", "primary"] = Field(default="off", alias="TELEGRAM_BOT_MODE")
    telegram_bot_token: SecretStr = Field(default=SecretStr(""), alias="TELEGRAM_BOT_TOKEN")
    telegram_bot_owner_user_id: int | None = Field(default=None, alias="TELEGRAM_BOT_OWNER_USER_ID", gt=0)
    telegram_bot_store_key: SecretStr = Field(default=SecretStr(""), alias="TELEGRAM_BOT_STORE_KEY")
    telegram_bot_api_base_url: str = Field(default="https://api.telegram.org", alias="TELEGRAM_BOT_API_BASE_URL")
    telegram_bot_request_timeout: float = Field(default=10, alias="TELEGRAM_BOT_REQUEST_TIMEOUT", gt=0)
    telegram_bot_poll_timeout: int = Field(default=30, alias="TELEGRAM_BOT_POLL_TIMEOUT", ge=1, le=50)
    telegram_bot_store_path: Path = Field(
        default=Path("/data/telegram/bot-cache.sqlite3"), alias="TELEGRAM_BOT_STORE_PATH"
    )
    telegram_bot_retention_days: int = Field(default=30, alias="TELEGRAM_BOT_RETENTION_DAYS", ge=1, le=365)

    @model_validator(mode="after")
    def validate_bot_configuration(self) -> Self:
        validate_bot_api_base_url(self.telegram_bot_api_base_url)
        if self.telegram_bot_mode != "off":
            if not self.telegram_bot_token.get_secret_value().strip() or not self.telegram_bot_owner_user_id:
                raise ValueError("Bot mode requires a token and positive owner user ID")
            try:
                key = base64.b64decode(self.telegram_bot_store_key.get_secret_value(), altchars=b"-_", validate=True)
            except (ValueError, binascii.Error):
                raise ValueError("Bot store key must be base64-encoded 32 random bytes") from None
            if len(key) != 32:
                raise ValueError("Bot store key must be base64-encoded 32 random bytes")
        return self

    max_page_size: int = Field(default=100, alias="MAX_PAGE_SIZE")
    max_context_size: int = Field(default=20, alias="MAX_CONTEXT_SIZE")

    api_auth_enabled: bool = Field(default=False, alias="API_AUTH_ENABLED")
    api_bearer_token: SecretStr | None = Field(default=None, alias="API_BEARER_TOKEN")

    @property
    def session_path(self) -> Path:
        return self.telegram_session_dir / self.telegram_session_name

    @property
    def session_file_path(self) -> Path:
        return session_file_for(self.session_path)

    def validate_telegram_credentials(self) -> None:
        if not self.telegram_api_id or not self.telegram_api_hash.get_secret_value():
            raise ValueError("Telegram API credentials are required")


def session_file_for(session_path: Path) -> Path:
    """Telethon's SQLiteSession appends `.session` unless the name already ends with it."""
    return (
        session_path
        if session_path.name.endswith(".session")
        else session_path.with_name(session_path.name + ".session")
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()
