from __future__ import annotations

import ipaddress
import logging

import uvicorn

from .app import create_app
from .config import Settings, get_settings

logger = logging.getLogger(__name__)


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def configure_logging(settings: Settings) -> None:
    """Route the application's own loggers to stderr; uvicorn configures only its loggers."""
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


def main() -> None:
    settings = get_settings()
    configure_logging(settings)
    if not settings.api_auth_enabled and not _is_loopback(settings.app_host):
        logger.warning(
            "api_auth_disabled host=%s every client that can reach this port can read the account; "
            "set API_AUTH_ENABLED=true with API_BEARER_TOKEN, or bind APP_HOST=127.0.0.1",
            settings.app_host,
        )
    uvicorn.run(
        create_app(settings=settings),
        host=settings.app_host,
        port=settings.app_port,
        log_level=settings.log_level.lower(),
        # Open update streams never finish on their own; bound the wait so the lifespan
        # shutdown still disconnects Telethon (and saves its session) before Docker's kill.
        timeout_graceful_shutdown=5,
    )


if __name__ == "__main__":
    main()
