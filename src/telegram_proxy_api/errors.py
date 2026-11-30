from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(slots=True)
class TelegramProxyError(Exception):
    title: str
    detail: str
    status_code: int
    type: str = "about:blank"
    headers: dict[str, str] = field(default_factory=dict)


class AuthenticationRequiredError(TelegramProxyError):
    def __init__(self, detail: str = "Telegram session is not authenticated.") -> None:
        super().__init__(
            title="Telegram authentication required",
            detail=detail,
            status_code=503,
            type="https://telegram-proxy/errors/telegram-auth-required",
        )


class TelegramFloodWaitError(TelegramProxyError):
    def __init__(self, seconds: int) -> None:
        super().__init__(
            title="Telegram flood wait",
            detail=f"Telegram asked the client to wait for {seconds} seconds.",
            status_code=429,
            type="https://telegram-proxy/errors/flood-wait",
            headers={"Retry-After": str(seconds)},
        )


class LocalRateLimitError(TelegramProxyError):
    """A local safety budget is exhausted; nothing was sent to Telegram."""

    def __init__(self, seconds: int, detail: str) -> None:
        super().__init__(
            title="Local rate limit",
            detail=detail,
            status_code=429,
            type="https://telegram-proxy/errors/local-rate-limit",
            headers={"Retry-After": str(seconds)},
        )


class TelegramAccountFrozenError(TelegramProxyError):
    def __init__(self, detail: str) -> None:
        super().__init__(
            title="Telegram account frozen",
            detail=detail,
            status_code=403,
            type="https://telegram-proxy/errors/account-frozen",
        )


class ResourceNotFoundError(TelegramProxyError):
    def __init__(self, detail: str) -> None:
        super().__init__(
            title="Resource not found",
            detail=detail,
            status_code=404,
            type="https://telegram-proxy/errors/not-found",
        )


class BadRequestError(TelegramProxyError):
    def __init__(self, detail: str) -> None:
        super().__init__(
            title="Bad request",
            detail=detail,
            status_code=400,
            type="https://telegram-proxy/errors/bad-request",
        )


class UnauthorizedError(TelegramProxyError):
    def __init__(self, detail: str = "Bearer token is invalid or missing.") -> None:
        super().__init__(
            title="Unauthorized",
            detail=detail,
            status_code=401,
            type="https://telegram-proxy/errors/unauthorized",
            headers={"WWW-Authenticate": "Bearer"},
        )


class NotJoinableError(TelegramProxyError):
    """Telegram refuses a join by public reference: private, invite-only, approval-gated or banned."""

    def __init__(self, detail: str) -> None:
        super().__init__(
            title="Chat cannot be joined",
            detail=detail,
            status_code=403,
            type="https://telegram-proxy/errors/not-joinable",
        )


class CapabilityUnavailableError(TelegramProxyError):
    def __init__(self, detail: str) -> None:
        super().__init__(
            title="Telegram capability unavailable",
            detail=detail,
            status_code=503,
            type="https://telegram-proxy/errors/telegram-capability-unavailable",
        )


class BundleTooLargeError(TelegramProxyError):
    def __init__(self, limit_bytes: int) -> None:
        super().__init__(
            title="Media bundle too large",
            detail=(
                f"The media exceeds the {limit_bytes // (1024 * 1024)} MiB bundle limit "
                "(TELEGRAM_BUNDLE_MAX_BYTES). Download the items individually."
            ),
            status_code=413,
            type="https://telegram-proxy/errors/bundle-too-large",
        )


class TelegramConnectionError(TelegramProxyError):
    def __init__(self) -> None:
        super().__init__(
            title="Telegram connection unavailable",
            detail="The connection to Telegram failed or timed out. Retry after the service reconnects.",
            status_code=503,
            type="https://telegram-proxy/errors/telegram-connection",
        )
