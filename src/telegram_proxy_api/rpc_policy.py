"""Runtime verification of the read-only contract: every Telethon RPC is classified before it is sent.

The static invariant tests catch write requests the server names in its own code. Telethon's high-level helpers
build further requests internally, so `ReadOnlyTelegramClient` checks each request at the single choke point every
RPC passes through (`TelegramClient._call`, which also serves downloads on other data centres). A request that is
not a known read is refused before it reaches Telegram; refusing an unlisted read is a loud, fixable 500, while
sending an unlisted write could change the owner's account.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from telethon import TelegramClient, utils
from telethon.tl.tlobject import TLRequest

logger = logging.getLogger(__name__)

# The owner-authorized exception to read-only: join a public channel, then mute and archive it.
JOIN_REQUESTS = frozenset(
    {"channels.JoinChannelRequest", "account.UpdateNotifySettingsRequest", "folders.EditPeerFoldersRequest"}
)
# Get*-named requests that change state: pressing an inline button, incrementing view counters.
WRITE_REQUESTS_NAMED_GET = frozenset({"messages.GetBotCallbackAnswerRequest", "messages.GetMessagesViewsRequest"})
# Reads that Telethon's helpers send although they are not named Get*. Add one only with its reason.
READ_REQUESTS_NOT_NAMED_GET = frozenset(
    {
        "messages.SearchRequest",  # in-chat search and sender filters (iter_messages search/from_user)
        "messages.SearchGlobalRequest",  # cross-chat search
        "messages.CheckChatInviteRequest",  # get_entity on an invite link: previews the chat, does not join
        "contacts.ResolveUsernameRequest",  # budgeted username lookup in _resolve_remote_name
        "auth.ExportAuthorizationRequest",  # key for downloading media stored on another data centre
        "upload.ReuploadCdnFileRequest",  # asks Telegram to refill a CDN node during a download
    }
)

_join_scope: ContextVar[bool] = ContextVar("telegram_proxy_join_scope", default=False)


class ReadOnlyViolationError(RuntimeError):
    """A request outside the read-only contract was about to be sent. This is a bug, so it surfaces as a 500."""


def request_name(request: TLRequest) -> str:
    """Qualified TL name, e.g. `messages.SearchRequest`; root requests such as `InvokeWithLayerRequest` stay bare."""
    namespace = type(request).__module__.removeprefix("telethon.tl.functions").lstrip(".")
    return f"{namespace}.{type(request).__name__}" if namespace else type(request).__name__


def is_read(name: str) -> bool:
    short = name.rsplit(".", 1)[-1]
    return (short.startswith("Get") and name not in WRITE_REQUESTS_NAMED_GET) or name in READ_REQUESTS_NOT_NAMED_GET


def check_request(request: Any) -> None:
    """Raise ReadOnlyViolationError unless `request` is a read, or a join step inside `join_scope()`."""
    if not isinstance(request, TLRequest):
        return  # Telethon itself rejects non-requests with a TypeError.
    name = request_name(request)
    query = getattr(request, "query", None)
    if name.startswith("Invoke") and isinstance(query, TLRequest):
        check_request(query)  # InvokeWithLayer/InvokeWithoutUpdates and similar wrap the real request.
        return
    if is_read(name) or (name in JOIN_REQUESTS and _join_scope.get()):
        return
    logger.error("telethon_request_refused request=%s join_scope=%s", name, _join_scope.get())
    raise ReadOnlyViolationError(f"Refused to send {name}: the API is read-only except chats_join.")


@contextmanager
def join_scope() -> Iterator[None]:
    """Allow the join, mute and archive requests for the current task only; used by TelethonGateway.join_chat."""
    token = _join_scope.set(True)
    try:
        yield
    finally:
        _join_scope.reset(token)


class ReadOnlyTelegramClient(TelegramClient):  # type: ignore[misc]
    """TelegramClient that checks every request against the read-only contract before sending it."""

    async def _call(self, sender: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
        for item in request if utils.is_list_like(request) else [request]:
            check_request(item)
        return await super()._call(sender, request, *args, **kwargs)
