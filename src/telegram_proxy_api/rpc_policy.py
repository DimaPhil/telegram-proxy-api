"""Runtime verification of the read-only contract: Telethon requests are checked against an allowlist before sending.

The static invariant tests catch write requests the server names in its own code. Telethon's high-level helpers
build further requests internally, so `ReadOnlyTelegramClient` checks each request in `TelegramClient._call`, which
every client call goes through, including downloads on other data centres. Telethon's own connection setup
(`InitConnection`, `ImportAuthorization`) goes straight to the sender and is not checked; the gateway cannot reach
the sender because `tests/test_repo_invariants.py` allowlists the client members it may use.

Requests are allowed by exact name, not by a `Get` prefix: Telegram has `Get*` methods that press buttons, count
views or revoke credentials. A read missing from the list is refused as a loud, fixable 500; an unlisted write could
change the owner's account.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from telethon import TelegramClient, utils
from telethon.tl.functions.upload import GetFileRequest
from telethon.tl.tlobject import TLRequest
from telethon.tl.types import InputDocumentFileLocation, InputPhotoFileLocation

logger = logging.getLogger(__name__)

# The owner-authorized exception to read-only: join a public channel, then mute and archive it.
JOIN_REQUESTS = frozenset(
    {"channels.JoinChannelRequest", "account.UpdateNotifySettingsRequest", "folders.EditPeerFoldersRequest"}
)
# Every request the gateway and the Telethon helpers it uses send. Add a read only after checking it changes nothing.
READ_REQUESTS = frozenset(
    {
        # Entities and chats: get_me, get_entity, get_input_entity, the gateway's own lookups.
        "users.GetUsersRequest",
        "users.GetFullUserRequest",
        "channels.GetChannelsRequest",
        "channels.GetFullChannelRequest",
        "messages.GetChatsRequest",
        "messages.GetFullChatRequest",
        "messages.GetCommonChatsRequest",
        "messages.GetForumTopicsRequest",  # List forum topics without marking messages as read.
        "messages.CheckChatInviteRequest",  # previews an invite link's chat; does not join
        "contacts.GetContactsRequest",
        "contacts.ResolveUsernameRequest",  # budgeted lookup in _resolve_remote_name
        # Dialogs and history: get_dialogs, chats latest, iter_messages, get_messages, search.
        "messages.GetDialogsRequest",
        "messages.GetPeerDialogsRequest",
        "messages.GetHistoryRequest",
        "messages.GetMessagesRequest",
        "channels.GetMessagesRequest",
        "messages.GetRepliesRequest",
        "messages.SearchRequest",
        "messages.SearchGlobalRequest",
        # Downloads, including profile photos, CDN nodes and other data centres.
        "upload.GetFileRequest",
        "upload.GetCdnFileRequest",
        "upload.GetCdnFileHashesRequest",
        "upload.ReuploadCdnFileRequest",  # asks Telegram to refill a CDN node
        "photos.GetUserPhotosRequest",
        "auth.ExportAuthorizationRequest",  # key for a download on another data centre
        "help.GetConfigRequest",
        "help.GetCdnConfigRequest",
        # Telethon's update loop and authorization check.
        "updates.GetStateRequest",
        "updates.GetDifferenceRequest",
        "updates.GetChannelDifferenceRequest",
    }
)

# The task inside `join_scope()`; a child task inherits the variable but is not this task, so it stays read-only.
_join_task: ContextVar[asyncio.Task[Any] | None] = ContextVar("telegram_proxy_join_task", default=None)

# Telegram interrupts long downloads with waits of 6 to 12 seconds. An aborted download restarts from its first byte,
# so message files wait these out inside Telethon; every other request keeps `telegram_flood_sleep_threshold`.
DOWNLOAD_FLOOD_SLEEP_SECONDS = 30
_message_file_call: ContextVar[bool] = ContextVar("telegram_proxy_message_file_call", default=False)


class ReadOnlyViolationError(RuntimeError):
    """A request outside the read-only contract was about to be sent. This is a bug, so it surfaces as a 500."""


def request_name(request: TLRequest) -> str:
    """Qualified TL name, e.g. `messages.SearchRequest`; root requests such as `InvokeWithLayerRequest` stay bare."""
    namespace = type(request).__module__.removeprefix("telethon.tl.functions").lstrip(".")
    return f"{namespace}.{type(request).__name__}" if namespace else type(request).__name__


def is_read(name: str) -> bool:
    return name in READ_REQUESTS


def _current_task() -> asyncio.Task[Any] | None:
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


def _in_join_scope() -> bool:
    task = _join_task.get()
    return task is not None and task is _current_task()


def check_request(request: Any) -> None:
    """Raise ReadOnlyViolationError unless `request` is a read, or a join step inside `join_scope()`."""
    if not isinstance(request, TLRequest):
        return  # Telethon itself rejects non-requests with a TypeError.
    name = request_name(request)
    query = getattr(request, "query", None)
    if name.startswith("Invoke") and isinstance(query, TLRequest):
        check_request(query)  # InvokeWithLayer/InvokeWithoutUpdates and similar wrap the real request.
        return
    if is_read(name) or (name in JOIN_REQUESTS and _in_join_scope()):
        return
    logger.error("telethon_request_refused request=%s join_scope=%s", name, _in_join_scope())
    raise ReadOnlyViolationError(f"Refused to send {name}: the API is read-only except chats_join.")


@contextmanager
def join_scope() -> Iterator[None]:
    """Allow the join, mute and archive requests in the calling task only; used by TelethonGateway.join_chat."""
    task = _current_task()
    if task is None:
        raise RuntimeError("join_scope() needs a running task")
    token = _join_task.set(task)
    try:
        yield
    finally:
        _join_task.reset(token)


def is_message_file(request: Any) -> bool:
    """A chunk of a message's file. Chat photos are excluded: they hold a pacer slot other requests need."""
    return isinstance(request, GetFileRequest) and isinstance(
        request.location, (InputDocumentFileLocation, InputPhotoFileLocation)
    )


class ReadOnlyTelegramClient(TelegramClient):  # type: ignore[misc]
    """TelegramClient that checks every request against the read-only contract before sending it.

    Message downloads also wait out longer floods; see `DOWNLOAD_FLOOD_SLEEP_SECONDS`.
    """

    @property
    def flood_sleep_threshold(self) -> int:
        # Telethon reads this property when a flood answer arrives; `_call`'s argument of the same name only covers
        # waits it already remembers. The variable is per task, so concurrent requests keep the configured value.
        configured: int = self._flood_sleep_threshold
        return max(DOWNLOAD_FLOOD_SLEEP_SECONDS, configured) if _message_file_call.get() else configured

    @flood_sleep_threshold.setter
    def flood_sleep_threshold(self, value: int | None) -> None:
        TelegramClient.flood_sleep_threshold.fset(self, value)

    async def _call(self, sender: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
        for item in request if utils.is_list_like(request) else [request]:
            check_request(item)
        token = _message_file_call.set(is_message_file(request))
        try:
            return await super()._call(sender, request, *args, **kwargs)
        finally:
            _message_file_call.reset(token)
