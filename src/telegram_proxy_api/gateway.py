from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import tempfile
import time
import zipfile
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import aclosing
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import IO, Any, Literal

from telethon import errors as tg_errors
from telethon import events, utils
from telethon.errors import (
    AuthKeyDuplicatedError,
    ChannelInvalidError,
    ChannelPrivateError,
    ChannelPublicGroupNaError,
    ChannelsTooMuchError,
    ChatForbiddenError,
    ChatIdInvalidError,
    FloodError,
    FrozenMethodInvalidError,
    FrozenParticipantMissingError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    InviteRequestSentError,
    PeerIdInvalidError,
    RPCError,
    UserAlreadyParticipantError,
    UserBannedInChannelError,
    UserIdInvalidError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
)
from telethon.sessions import SQLiteSession
from telethon.tl import types
from telethon.tl.functions.account import UpdateNotifySettingsRequest
from telethon.tl.functions.channels import GetChannelsRequest, GetFullChannelRequest, JoinChannelRequest
from telethon.tl.functions.contacts import GetContactsRequest
from telethon.tl.functions.folders import EditPeerFoldersRequest
from telethon.tl.functions.messages import (
    GetCommonChatsRequest,
    GetForumTopicsRequest,
    GetFullChatRequest,
    GetPeerDialogsRequest,
)
from telethon.tl.functions.users import GetFullUserRequest, GetUsersRequest

from .bot_client import BotApiClient, BotApiError, BotFileStream
from .bot_serializers import bot_media_object, serialize_bot_chat, serialize_bot_message
from .bot_store import BotUpdateStore
from .config import Settings
from .errors import (
    AuthenticationRequiredError,
    BadRequestError,
    BundleTooLargeError,
    CapabilityUnavailableError,
    LocalRateLimitError,
    NotJoinableError,
    ResourceNotFoundError,
    TelegramAccountFrozenError,
    TelegramConnectionError,
    TelegramFloodWaitError,
    TelegramProxyError,
)
from .models import (
    BotHealth,
    ChatDetail,
    ChatJoinResult,
    ChatLatest,
    ChatSummary,
    ContactSummary,
    ForumTopic,
    HealthStatus,
    MediaItem,
    MessageContext,
    MessageDetail,
    MessageSummary,
    PeerRef,
    ResolveResult,
    ResponseMeta,
    TelethonHealth,
)
from .pacing import ExpiringKeys, RequestPacer, SlidingWindowBudget
from .rpc_policy import ReadOnlyTelegramClient, join_scope
from .serializers import (
    MediaDescriptor,
    build_media_descriptors,
    serialize_chat_detail,
    serialize_chat_summary,
    serialize_contact,
    serialize_message_detail,
    serialize_message_summary,
    serialize_resolve_result,
    unique_archive_name,
)
from .session import normalize_string_session, open_private_session
from .updates import UpdateHub, message_event

_INTEGER_REF = re.compile(r"^-?\d+$")
_MAX_SIGNED_CHAT_ID = 2_147_483_647
_COMMON_CHATS_BATCH = 100
_INPUT_PEER_TYPES = (types.InputPeerUser, types.InputPeerSelf, types.InputPeerChat, types.InputPeerChannel)
_UNRESOLVABLE_CACHE_LIMIT = 1000
_ARCHIVE_FOLDER_ID = 1
# Global search has no cursor; pages are sliced from one bounded scan.
_GLOBAL_SEARCH_WINDOW = 1000
# Sender-filtered private chats are filtered locally; bound the history scanned per request.
_LOCAL_FILTER_SCAN_LIMIT = 2000
_SESSION_REJECTED_DETAIL = (
    "Telegram session is missing or was rejected (revoked, expired or deactivated). "
    "Run telegram-proxy-auth and restart the service."
)
_DIALOGS_PER_REQUEST = 100
_DIALOGS_CACHE_TTL = 30.0
_DOWNLOAD_SPOOL_BYTES = 8 * 1024 * 1024
_BUNDLE_READ_CHUNK = 256 * 1024
# Telegram errors that blame one peer of a batched request rather than the whole request.
_PEER_ERRORS = (
    ChannelPrivateError,
    ChannelInvalidError,
    ChannelPublicGroupNaError,
    ChatForbiddenError,
    ChatIdInvalidError,
    PeerIdInvalidError,
    UserIdInvalidError,
)
# Telegram's "muted forever": the largest 32-bit timestamp.
_MUTE_FOREVER = datetime.fromtimestamp(2**31 - 1, UTC)
logger = logging.getLogger(__name__)


class _PeerBatchRejected(Exception):
    """Telegram rejected a batched peer request because of at least one peer in it."""


class _AlreadyParticipant(Exception):
    pass


async def _reject_bad_peers(awaitable: Any) -> Any:
    try:
        return await awaitable
    except _PEER_ERRORS as exc:
        raise _PeerBatchRejected(type(exc).__name__) from exc


async def _guard_join(awaitable: Any) -> Any:
    """Name join refusals before generic RPC translation turns them into 502s."""
    try:
        return await awaitable
    except UserAlreadyParticipantError as exc:
        raise _AlreadyParticipant() from exc
    except ChannelsTooMuchError as exc:
        raise NotJoinableError("The account has joined the maximum number of channels and supergroups.") from exc
    except InviteRequestSentError as exc:
        raise NotJoinableError("This chat requires admin approval; Telegram recorded a join request.") from exc
    except (ChannelPrivateError, ChannelPublicGroupNaError) as exc:
        raise NotJoinableError("The chat is private or unavailable to this account.") from exc
    except UserBannedInChannelError as exc:
        raise NotJoinableError("This account is banned from the chat.") from exc
    except ChannelInvalidError as exc:
        raise ResourceNotFoundError("Telegram does not recognize this channel.") from exc


def _is_public(channel: Any) -> bool:
    return bool(getattr(channel, "username", None)) or any(
        getattr(item, "active", False) for item in getattr(channel, "usernames", None) or []
    )


@dataclass(slots=True)
class MediaStream:
    file_name: str
    content_type: str
    size_bytes: int | None
    chunks: AsyncIterator[bytes]
    provider: Literal["bot_api", "telethon"] = "telethon"
    fallback_used: bool = False


@dataclass(slots=True)
class MediaBundle:
    """A finished ZIP spooled to memory or a temporary file; `chunks()` streams and then closes it."""

    file_name: str
    file: IO[bytes]
    size_bytes: int
    provider: Literal["bot_api", "telethon"] = "telethon"
    fallback_used: bool = False

    def chunks(self) -> AsyncIterator[bytes]:
        return _FileChunks(self.file)


class _FileChunks(AsyncIterator[bytes]):
    """Stream a spooled file; `aclose` releases it even if the response never started."""

    def __init__(self, file: IO[bytes]) -> None:
        self._file = file
        self._file.seek(0)

    def __aiter__(self) -> _FileChunks:
        return self

    async def __anext__(self) -> bytes:
        chunk = self._file.read(_BUNDLE_READ_CHUNK)
        if not chunk:
            self._file.close()
            raise StopAsyncIteration
        return chunk

    async def aclose(self) -> None:
        self._file.close()


class _PrefetchedStream(AsyncIterator[bytes]):
    """Yield an already fetched first chunk, then the rest; `aclose` releases the download permit."""

    def __init__(self, first: bytes, rest: AsyncIterator[bytes]) -> None:
        self._first: bytes | None = first
        self._rest = rest

    def __aiter__(self) -> _PrefetchedStream:
        return self

    async def __anext__(self) -> bytes:
        if self._first is not None:
            first, self._first = self._first, None
            if first:
                return first
        return await self._rest.__anext__()

    async def aclose(self) -> None:
        close = getattr(self._rest, "aclose", None)
        if close is not None:
            await close()


@dataclass(slots=True)
class ChatPhoto:
    file_name: str
    content_type: str
    content: bytes
    provider: Literal["bot_api", "telethon"] = "telethon"
    fallback_used: bool = False


# Telegram serves profile photos as JPEG; the signatures guard the declared Content-Type.
_IMAGE_SIGNATURES: tuple[tuple[bytes, str, str], ...] = (
    (b"\xff\xd8\xff", "image/jpeg", "jpg"),
    (b"\x89PNG\r\n\x1a\n", "image/png", "png"),
)


def _image_type(content: bytes) -> tuple[str, str]:
    for signature, content_type, extension in _IMAGE_SIGNATURES:
        if content.startswith(signature):
            return content_type, extension
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp", "webp"
    return "application/octet-stream", "bin"


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class MessageFilter:
    """History filters. `since` is inclusive, `until` and `before_id` are exclusive; naive times are UTC."""

    from_user: str | None = None
    since: datetime | None = None
    until: datetime | None = None
    before_id: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "since", _as_utc(self.since))
        object.__setattr__(self, "until", _as_utc(self.until))
        if self.since is not None and self.until is not None and self.since >= self.until:
            raise BadRequestError("since must be earlier than until")
        if self.before_id is not None and self.before_id < 1:
            raise BadRequestError("before_id must be positive")

    @property
    def active(self) -> bool:
        return any(value is not None for value in (self.from_user, self.since, self.until, self.before_id))


class TelethonGateway:
    def __init__(
        self,
        settings: Settings,
        *,
        client_factory: Callable[..., Any] = ReadOnlyTelegramClient,
    ) -> None:
        self.settings = settings
        self._client_factory = client_factory
        self._client: Any | None = None
        self._started = False
        self._start_lock = asyncio.Lock()
        self._history_limiter = asyncio.Semaphore(settings.telegram_history_concurrency)
        self._pacer = RequestPacer(settings.telegram_max_concurrent_requests, settings.telegram_min_request_interval)
        self._download_limiter = asyncio.Semaphore(settings.telegram_download_concurrency)
        self._resolve_lock = asyncio.Lock()
        self._resolve_budget = SlidingWindowBudget(settings.telegram_resolve_limit, settings.telegram_resolve_window)
        self._unresolvable = ExpiringKeys(settings.telegram_resolve_negative_ttl, _UNRESOLVABLE_CACHE_LIMIT)
        self._entity_cache: dict[str, Any] = {}
        self._self_peer: Any | None = None
        self._topic_lock = asyncio.Lock()
        self._topic_cache: dict[str, tuple[float, list[ForumTopic]]] = {}
        self._dialogs_cache: tuple[float, int, list[Any]] | None = None
        self._join_lock = asyncio.Lock()
        self._join_budget = SlidingWindowBudget(settings.telegram_join_limit, settings.telegram_join_window)
        self._latest_skip = ExpiringKeys(settings.telegram_latest_nonmember_ttl, _UNRESOLVABLE_CACHE_LIMIT)
        # Set when the session is missing or Telegram rejects it (revoked, duplicated); terminal until restart.
        self.auth_failed = False
        self.updates = UpdateHub(settings.telegram_updates_queue_limit)

    @property
    def client(self) -> Any:
        if self._client is None:
            raise AuthenticationRequiredError("Telegram client has not been started.")
        return self._client

    async def start(self) -> None:
        async with self._start_lock:
            if self._started:
                return

            try:
                self.settings.validate_telegram_credentials()
            except ValueError as exc:
                raise self._session_rejected("missing-credentials", str(exc)) from exc

            session_string = self.settings.telegram_session_string
            normalize_string_session(
                session_string.get_secret_value() if session_string else None,
                self.settings.session_path,
            )

            session: SQLiteSession = open_private_session(self.settings.session_path)
            self._client = self._client_factory(
                session,
                self.settings.telegram_api_id,
                self.settings.telegram_api_hash.get_secret_value(),
                auto_reconnect=True,
                connection_retries=self.settings.telegram_connection_retries,
                retry_delay=self.settings.telegram_retry_delay,
                flood_sleep_threshold=self.settings.telegram_flood_sleep_threshold,
                # Telethon's default catch_up=False skips replaying missed updates on connect.
                receive_updates=self.settings.telegram_receive_updates,
                request_retries=self.settings.telegram_request_retries,
                timeout=self.settings.telegram_request_timeout,
            )
            try:
                await self.client.connect()
                authorized = await self.client.is_user_authorized()
            except BaseException:
                await self._close_client()
                raise
            if not authorized:
                await self._close_client()
                hint = (
                    " TELEGRAM_SESSION_STRING is only imported when no session file exists; remove "
                    f"{self.settings.session_file_path} to re-import it."
                    if session_string
                    else ""
                )
                raise self._session_rejected(
                    "unauthorized", f"Telegram session is missing or expired. Run telegram-proxy-auth first.{hint}"
                )
            if self.settings.telegram_receive_updates:
                self.client.add_event_handler(self._on_new_message, events.NewMessage())

            self.auth_failed = False
            self._started = True

    async def reconnect(self) -> None:
        """Re-open a connection that Telethon's own bounded auto-reconnect gave up on.

        A full disconnect first: `connect()` starts new update and keepalive tasks, and Telethon's
        sender-level give-up leaves the old ones running. The session is then re-checked with a
        request that needs authorization, since `connect()` alone succeeds for a revoked session.
        """
        async with self._start_lock:
            if self._client is None or not self._started:
                raise AuthenticationRequiredError("Telegram client has not been started.")
            await self._client.disconnect()
            await self._translate_errors(self._client.connect())
            await self._translate_errors(self._client(GetUsersRequest([types.InputUserSelf()])))

    def _session_rejected(self, reason: str, detail: str = _SESSION_REJECTED_DETAIL) -> AuthenticationRequiredError:
        """Mark the session unusable until restart and end open update streams so monitors exit."""
        self.auth_failed = True
        logger.error("telegram_session_rejected reason=%s", reason)
        self.updates.close_all("telegram-auth-required")
        return AuthenticationRequiredError(detail)

    async def _close_client(self) -> None:
        client, self._client = self._client, None
        if client is None:
            return
        try:
            await client.disconnect()
        finally:
            session = getattr(client, "session", None)
            if session is not None and hasattr(session, "close"):
                session.close()

    async def stop(self) -> None:
        async with self._start_lock:
            self.updates.close_all()
            try:
                await self._close_client()
            finally:
                self._started = False
                self._self_peer = None
                self._dialogs_cache = None
                self._topic_cache.clear()

    def is_connected(self) -> bool:
        if self._client is None:
            return False
        is_connected = getattr(self._client, "is_connected", None)
        if callable(is_connected):
            return bool(is_connected())
        return False

    def healthy(self) -> bool:
        return self._started and self.is_connected() and not self.auth_failed

    async def get_me(self) -> ContactSummary:
        user = await self._call(self.client.get_me())
        if user is None:  # Telethon returns None instead of raising when the session was revoked.
            raise self._session_rejected("get-me-unauthorized")
        return serialize_contact(user)

    async def list_contacts(
        self,
        *,
        page: int,
        page_size: int,
    ) -> tuple[list[ContactSummary], ResponseMeta]:
        self._validate_page_size(page_size)
        self._validate_page(page)
        result = await self._call(self.client(GetContactsRequest(hash=0)))
        contacts = [serialize_contact(user) for user in getattr(result, "users", [])]
        start = (page - 1) * page_size
        end = start + page_size
        sliced = contacts[start:end]
        return sliced, ResponseMeta(
            page=page,
            page_size=page_size,
            total=len(contacts),
        )

    async def list_chats(
        self,
        *,
        page: int,
        page_size: int,
    ) -> tuple[list[ChatSummary], ResponseMeta]:
        self._validate_page_size(page_size)
        self._validate_page(page)
        limit = page * page_size + 1
        dialogs = await self._dialogs(limit)
        start = (page - 1) * page_size
        end = start + page_size
        items = [serialize_chat_summary(dialog) for dialog in dialogs[start:end]]
        return items, ResponseMeta(
            page=page,
            page_size=page_size,
            total=len(dialogs) if len(dialogs) < limit else None,
        )

    async def _dialogs(self, limit: int) -> list[Any]:
        """Dialogs from the top, reused briefly so paging does not refetch every earlier page."""
        cached = self._dialogs_cache
        if cached is not None and time.monotonic() - cached[0] < _DIALOGS_CACHE_TTL:
            _, fetched_limit, dialogs = cached
            if len(dialogs) >= limit or len(dialogs) < fetched_limit:
                return dialogs[:limit]
        # Telegram returns up to 100 dialogs per request, so fetching whole requests costs nothing extra
        # and lets the next forward pages hit the cache.
        fetch_limit = math.ceil(limit / _DIALOGS_PER_REQUEST) * _DIALOGS_PER_REQUEST
        dialogs = list(await self._call(self.client.get_dialogs(limit=fetch_limit)))
        self._dialogs_cache = (time.monotonic(), fetch_limit, dialogs)
        return dialogs

    async def get_chat(self, chat_ref: str) -> ChatDetail:
        entity = await self._chat_entity(await self._resolve_entity(chat_ref))
        about, participant_count = await self._chat_extras(entity)
        return serialize_chat_detail(entity, about=about, participant_count=participant_count)

    async def list_topics(self, *, chat_ref: str, page: int, page_size: int) -> tuple[list[ForumTopic], ResponseMeta]:
        self._validate_page_size(page_size)
        self._validate_page(page)
        # Page a single directory snapshot: topic activity changes the Telegram ordering.
        peer = await self._resolve_entity(chat_ref)
        key = self._entity_key(chat_ref, peer)
        async with self._topic_lock:
            now = time.monotonic()
            self._topic_cache = {k: v for k, v in self._topic_cache.items() if now - v[0] < _DIALOGS_CACHE_TTL}
            cached = self._topic_cache.get(key)
            if cached is None:
                if not getattr(await self._chat_entity(peer), "forum", False):
                    raise BadRequestError("chat_id must reference a forum")
                directory = await self._topic_directory(peer)
                self._topic_cache[key] = (time.monotonic(), directory)
            else:
                directory = cached[1]
        end = page * page_size
        return directory[end - page_size : end], ResponseMeta(page=page, page_size=page_size, total=len(directory))

    async def _chat_entity(self, peer: Any) -> Any:
        # A name lookup can cache a Channel indefinitely, but its forum flag can change.
        if isinstance(peer, types.Channel) and peer.megagroup and peer.access_hash is not None:
            peer = utils.get_input_peer(peer)
        return await self._full_entity(peer)

    async def _topic_directory(self, peer: Any) -> list[ForumTopic]:
        topics: dict[int, ForumTopic] = {}
        offset_date = None
        offset_id = offset_topic = 0
        for _ in range(100):
            result = await self._call(
                self.client(GetForumTopicsRequest(peer, offset_date, offset_id, offset_topic, limit=100))
            )
            # Telegram may return fewer topics than requested, including deleted placeholders.
            batch = [topic for topic in result.topics if not isinstance(topic, types.ForumTopicDeleted)]
            previous = len(topics)
            for topic in batch:
                topics[topic.id] = ForumTopic(
                    id=str(topic.id),
                    title=topic.title,
                    icon_color=topic.icon_color,
                    closed=bool(topic.closed),
                    hidden=bool(topic.hidden),
                )
            # An exhausted cursor is authoritative even if count still includes deleted topics.
            if not result.topics or len(topics) >= result.count:
                return list(topics.values())
            if len(topics) == previous:
                raise TelegramProxyError("Incomplete topic list", "Telegram stopped advancing the topic cursor.", 502)
            last = batch[-1]
            offset_id, offset_topic = last.top_message, last.id
            offset_date = (
                last.date
                if result.order_by_create_date
                else next(
                    (getattr(message, "date", None) for message in result.messages if message.id == offset_id), None
                )
            )

        raise TelegramProxyError("Incomplete topic list", "Topic scan limit reached.", 502)

    async def _chat_extras(self, entity: Any) -> tuple[str | None, int | None]:
        """About text and member count live on the full chat/user objects, one extra request."""
        if isinstance(entity, types.User):
            full = await self._call(self.client(GetFullUserRequest(utils.get_input_user(entity))))
            return getattr(getattr(full, "full_user", None), "about", None), None
        if isinstance(entity, types.Channel):
            full = await self._call(self.client(GetFullChannelRequest(utils.get_input_channel(entity))))
        elif isinstance(entity, types.Chat):
            full = await self._call(self.client(GetFullChatRequest(entity.id)))
        else:
            return None, None
        full_chat = getattr(full, "full_chat", None)
        count = getattr(full_chat, "participants_count", None)
        if count is None:
            participants = getattr(getattr(full_chat, "participants", None), "participants", None)
            count = len(participants) if participants is not None else None
        return getattr(full_chat, "about", None), count

    async def download_chat_photo(self, chat_ref: str) -> ChatPhoto:
        input_entity = await self._resolve_entity(chat_ref)
        entity = await self._full_entity(input_entity)
        content = await self._call(self.client.download_profile_photo(entity, file=bytes, download_big=False))
        if not content:
            raise ResourceNotFoundError(f"Chat {chat_ref} has no profile photo.")
        content_type, extension = _image_type(content)
        chat_id = self._entity_key(chat_ref, input_entity)
        return ChatPhoto(file_name=f"chat-{chat_id}-photo.{extension}", content_type=content_type, content=content)

    async def list_common_chats(
        self,
        *,
        user_ref: str,
        page: int,
        page_size: int,
    ) -> tuple[list[ChatSummary], ResponseMeta]:
        self._validate_page_size(page_size)
        self._validate_page(page)
        user = await self._resolve_entity(user_ref, allow_remote_lookup=True)
        try:
            input_user = utils.get_input_user(user)
        except TypeError:
            raise BadRequestError("user_id must reference a user") from None
        chats: list[Any] = []
        max_id = 0
        while True:
            result = await self._call(
                self.client(GetCommonChatsRequest(user_id=input_user, max_id=max_id, limit=_COMMON_CHATS_BATCH))
            )
            batch = list(getattr(result, "chats", []))
            chats.extend(batch)
            next_max_id = min((chat.id for chat in batch), default=0)
            if len(batch) < _COMMON_CHATS_BATCH or (max_id and next_max_id >= max_id):
                break
            max_id = next_max_id
        start = (page - 1) * page_size
        items = [serialize_chat_summary(chat) for chat in chats[start : start + page_size]]
        return items, ResponseMeta(page=page, page_size=page_size, total=len(chats))

    async def list_messages(
        self,
        *,
        chat_ref: str,
        page: int,
        page_size: int,
        filters: MessageFilter = MessageFilter(),
        include_raw: bool = True,
    ) -> tuple[list[MessageSummary], ResponseMeta]:
        self._validate_page_size(page_size)
        self._validate_page(page)
        entity = await self._resolve_entity(chat_ref)
        chat_id = self._entity_key(chat_ref, entity)
        items, next_before_id = await self._query_messages(
            entity,
            chat_id=chat_id,
            search=None,
            page=page,
            page_size=page_size,
            filters=filters,
            include_raw=include_raw,
        )
        total = len(items) if page == 1 and next_before_id is None else None
        return items, ResponseMeta(page=page, page_size=page_size, total=total, next_before_id=next_before_id)

    async def _query_messages(
        self,
        entity: Any,
        *,
        chat_id: str | None,
        search: str | None,
        page: int,
        page_size: int,
        filters: MessageFilter,
        include_raw: bool,
    ) -> tuple[list[MessageSummary], int | None]:
        """Query history or search. `entity=None` is a global search, whose hits carry their own chat id."""
        global_search = entity is None
        if global_search and (filters.from_user is not None or filters.before_id is not None):
            raise BadRequestError("from_user and before_id require chat_id")
        if global_search and page * page_size > _GLOBAL_SEARCH_WINDOW:
            raise BadRequestError(
                f"Global search pages reach at most {_GLOBAL_SEARCH_WINDOW} results; narrow the query or add chat_id"
            )
        if not global_search and filters.active and page != 1:
            raise BadRequestError("Filtered queries paginate with before_id; page must be 1")
        sender = (
            await self._resolve_entity(filters.from_user, allow_remote_lookup=True)
            if filters.from_user is not None
            else None
        )
        # Telegram ignores from_id in private chats and Telethon then drops other senders before its
        # range checks, so private chats filter locally over a bounded window and return a cursor.
        local_sender_id = utils.get_peer_id(sender) if sender is not None and self._is_private(entity) else None
        server_sender = sender if local_sender_id is None else None
        since, until = filters.since, filters.until
        # SearchGlobalRequest has no add_offset, so global pages are sliced locally.
        skip = (page - 1) * page_size if global_search else 0
        if local_sender_id is not None:
            limit: int | None = _LOCAL_FILTER_SCAN_LIMIT
        elif until is not None:
            # Telegram can return messages at the `until` boundary; they are dropped below and must not
            # use up the limit. The loop stops as soon as the page is full.
            limit = None
        else:
            limit = skip + page_size + 1

        async def collect() -> tuple[list[Any], int | None]:
            found: list[Any] = []
            scanned = 0
            last_id: int | None = None
            async for message in self.client.iter_messages(
                entity,
                limit=limit,
                offset_date=until,
                offset_id=filters.before_id or 0,
                add_offset=0 if global_search else (page - 1) * page_size,
                search=search,
                from_user=server_sender,
                wait_time=self.settings.telegram_history_wait_time,
            ):
                scanned += 1
                last_id = int(message.id)
                date = getattr(message, "date", None)
                if since is not None and date is not None and date < since:
                    return found, None
                if until is not None and date is not None and date >= until:
                    continue
                if local_sender_id is not None and getattr(message, "sender_id", None) != local_sender_id:
                    continue
                found.append(message)
                if len(found) > skip + page_size:
                    break
            exhausted_window = local_sender_id is not None and scanned >= _LOCAL_FILTER_SCAN_LIMIT
            return found, last_id if exhausted_window and len(found) <= page_size else None

        found, scan_cursor = await self._history_call(collect())
        messages = found[skip:]
        items = [
            serialize_message_summary(message, chat_id=chat_id, include_raw=include_raw)
            for message in messages[:page_size]
        ]
        if len(messages) > page_size and not global_search:
            return items, int(messages[page_size - 1].id)
        return items, scan_cursor

    @staticmethod
    def _is_private(entity: Any) -> bool:
        return isinstance(entity, (types.InputPeerUser, types.InputPeerSelf, types.User))

    async def get_message(self, *, chat_ref: str, message_id: int) -> MessageDetail:
        entity = await self._resolve_entity(chat_ref)
        chat_id = self._entity_key(chat_ref, entity)
        message = await self._fetch_message(entity, message_id)
        media_descriptors = build_media_descriptors(
            chat_id=chat_id,
            anchor_message_id=message_id,
            messages=[message],
        )
        return serialize_message_detail(message, chat_id=chat_id, media_descriptors=media_descriptors)

    async def get_message_context(
        self,
        *,
        chat_ref: str,
        message_id: int,
        context_size: int,
    ) -> MessageContext:
        if context_size < 1 or context_size > self.settings.max_context_size:
            raise BadRequestError(f"context_size must be between 1 and {self.settings.max_context_size}")
        entity = await self._resolve_entity(chat_ref)
        chat_id = self._entity_key(chat_ref, entity)
        message = await self._fetch_message(entity, message_id)

        before = await self._history_call(
            self.client.get_messages(
                entity,
                limit=context_size,
                max_id=message_id,
                wait_time=self.settings.telegram_history_wait_time,
            )
        )
        after = await self._history_call(
            self.client.get_messages(
                entity,
                limit=context_size,
                min_id=message_id,
                reverse=True,
                wait_time=self.settings.telegram_history_wait_time,
            )
        )
        media_descriptors = build_media_descriptors(
            chat_id=chat_id,
            anchor_message_id=message_id,
            messages=[message],
        )
        return MessageContext(
            before=[serialize_message_summary(item, chat_id=chat_id) for item in reversed(before)],
            message=serialize_message_detail(
                message,
                chat_id=chat_id,
                media_descriptors=media_descriptors,
            ),
            after=[serialize_message_summary(item, chat_id=chat_id) for item in after],
        )

    async def search_messages(
        self,
        *,
        query: str | None,
        chat_ref: str | None,
        page: int,
        page_size: int,
        filters: MessageFilter = MessageFilter(),
        include_raw: bool = True,
    ) -> tuple[list[MessageSummary], ResponseMeta]:
        search = query.strip() if query else ""
        if not search and filters.from_user is None:
            raise BadRequestError("query or from_user is required")
        self._validate_page_size(page_size)
        self._validate_page(page)
        entity = await self._resolve_entity(chat_ref) if chat_ref else None
        chat_id = self._entity_key(chat_ref, entity) if chat_ref else None
        items, next_before_id = await self._query_messages(
            entity,
            chat_id=chat_id,
            search=query if search else None,
            page=page,
            page_size=page_size,
            filters=filters,
            include_raw=include_raw,
        )
        return items, ResponseMeta(page=page, page_size=page_size, total=None, next_before_id=next_before_id)

    async def resolve(self, peer_ref: str) -> ResolveResult:
        entity = await self._resolve_entity(peer_ref, allow_remote_lookup=True)
        return serialize_resolve_result(peer_ref, await self._full_entity(entity))

    async def _on_new_message(self, event: Any) -> None:
        payload = message_event(getattr(event, "message", None))
        if payload is not None:
            self.updates.publish(payload)

    def knows_peer(self, peer_ref: str) -> bool:
        """Whether the session database already holds this peer (no network)."""
        if peer_ref in self._entity_cache:
            return True
        if self._is_numeric_reference(peer_ref):
            return any(
                self._session_input_entity(candidate) is not None for candidate in self._lookup_candidates(peer_ref)
            )
        return self._session_input_entity(peer_ref.strip()) is not None

    def updates_hub(self) -> UpdateHub:
        if not self.settings.telegram_receive_updates:
            raise CapabilityUnavailableError("Passive updates are disabled (TELEGRAM_RECEIVE_UPDATES=false).")
        return self.updates

    async def join_chat(self, chat_ref: str) -> ChatJoinResult:
        """Join a public channel or supergroup, then mute and archive it. The API's only write action."""
        try:
            peer = utils.get_input_peer(await self._resolve_entity(chat_ref))
        except TypeError:
            raise ResourceNotFoundError(f"Unknown chat reference '{chat_ref}'.") from None
        if isinstance(peer, (types.InputPeerUser, types.InputPeerSelf)):
            raise BadRequestError("chat_id references a user; only public channels and supergroups can be joined.")
        if not isinstance(peer, types.InputPeerChannel):
            raise BadRequestError("Basic groups cannot be joined by id; only public channels and supergroups.")
        with join_scope():
            return await self._join_channel(chat_ref, peer)

    async def _join_channel(self, chat_ref: str, peer: types.InputPeerChannel) -> ChatJoinResult:
        chat_id = str(utils.get_peer_id(peer))
        input_channel = types.InputChannel(peer.channel_id, peer.access_hash)
        # Check membership under the lock so a concurrent retry sees the first join and never re-mutes.
        async with self._join_lock:
            chats = await self._call(_guard_join(self.client(GetChannelsRequest(id=[input_channel]))))
            channel = next(iter(getattr(chats, "chats", [])), None)
            if channel is None:
                raise ResourceNotFoundError(f"Unknown chat reference '{chat_ref}'.")
            if isinstance(channel, types.ChannelForbidden):
                raise NotJoinableError("The chat is private or this account is banned from it.")
            if not getattr(channel, "left", False):
                return await self._existing_membership(chat_id, peer)
            if not _is_public(channel):
                raise NotJoinableError("Only public channels and supergroups can be joined; this chat needs an invite.")
            if getattr(channel, "join_request", False):
                raise NotJoinableError("This chat requires admin approval to join.")
            retry_after = self._join_budget.reserve()
            if retry_after:
                logger.warning("telegram_join_budget_exhausted retry_after=%s", retry_after)
                raise LocalRateLimitError(retry_after, "Too many chats were joined recently. Retry later.")
            try:
                await self._call(_guard_join(self.client(JoinChannelRequest(channel=input_channel))))
            except _AlreadyParticipant:
                return await self._existing_membership(chat_id, peer)
        logger.info("telegram_chat_joined chat_id=%s", chat_id)
        self._latest_skip.discard(chat_id)
        self._dialogs_cache = None
        muted = await self._best_effort(
            "mute",
            UpdateNotifySettingsRequest(
                peer=types.InputNotifyPeer(peer=peer),
                settings=types.InputPeerNotifySettings(mute_until=_MUTE_FOREVER),
            ),
        )
        archived = await self._best_effort(
            "archive",
            EditPeerFoldersRequest(folder_peers=[types.InputFolderPeer(peer=peer, folder_id=_ARCHIVE_FOLDER_ID)]),
        )
        return ChatJoinResult(chat_id=chat_id, already_member=False, muted=muted, archived=archived)

    async def _existing_membership(self, chat_id: str, peer: Any) -> ChatJoinResult:
        # Chats the owner joined themselves keep their notification and folder settings.
        self._latest_skip.discard(chat_id)
        result = await self._call(self.client(GetPeerDialogsRequest(peers=[types.InputDialogPeer(peer=peer)])))
        dialog = next((item for item in getattr(result, "dialogs", []) if isinstance(item, types.Dialog)), None)
        mute_until = getattr(getattr(dialog, "notify_settings", None), "mute_until", None)
        muted = isinstance(mute_until, datetime) and mute_until > datetime.now(UTC)
        archived = getattr(dialog, "folder_id", None) == _ARCHIVE_FOLDER_ID
        return ChatJoinResult(chat_id=chat_id, already_member=True, muted=muted, archived=archived)

    async def _best_effort(self, action: str, request: Any) -> bool:
        try:
            await self._call(self.client(request))
        except Exception as exc:  # The join already happened; report the follow-up instead of failing it.
            detail = exc.title if isinstance(exc, TelegramProxyError) else type(exc).__name__
            logger.warning("telegram_join_followup_failed action=%s error=%s", action, detail)
            return False
        return True

    async def latest_messages(self, chat_ids: list[str]) -> list[ChatLatest]:
        """Top message ids for member chats in one GetPeerDialogs request; never resolves unknown peers."""
        batch: list[tuple[str, Any]] = []
        status: dict[str, Literal["member", "not_member", "unknown", "skipped"]] = {}
        for chat_id in chat_ids:
            if chat_id in self._latest_skip:
                status[chat_id] = "skipped"
                continue
            peer = self._session_peer(chat_id)
            if peer is None:
                status[chat_id] = "unknown"
            else:
                status[chat_id] = "not_member"
                batch.append((chat_id, peer))
        tops: dict[str, int] = {}
        rejected: set[str] = set()
        if batch:
            await self._collect_top_messages(batch, tops, rejected)
        for chat_id, _ in batch:
            if chat_id in tops:
                status[chat_id] = "member"
            elif chat_id in rejected:
                status[chat_id] = "skipped"
        return [
            ChatLatest(
                chat_id=chat_id,
                member=status[chat_id] == "member",
                status=status[chat_id],
                top_message_id=tops.get(chat_id),
            )
            for chat_id in chat_ids
        ]

    def _session_peer(self, chat_id: str) -> Any | None:
        try:
            peer = utils.get_peer(int(chat_id))
        except (TypeError, ValueError):
            return None
        entity = self._session_input_entity(peer)
        return entity if isinstance(entity, _INPUT_PEER_TYPES) else None

    async def _collect_top_messages(
        self, batch: list[tuple[str, Any]], tops: dict[str, int], rejected: set[str]
    ) -> None:
        request = GetPeerDialogsRequest(peers=[types.InputDialogPeer(peer=peer) for _, peer in batch])
        try:
            result = await self._call(_reject_bad_peers(self.client(request)))
        except _PeerBatchRejected as exc:
            # One unusable peer fails the whole request; bisect to isolate it and skip it for a while.
            if len(batch) == 1:
                logger.info("telegram_latest_peer_rejected chat_id=%s error=%s", batch[0][0], exc)
                rejected.add(batch[0][0])
                self._latest_skip.add(batch[0][0])
                return
            middle = len(batch) // 2
            await self._collect_top_messages(batch[:middle], tops, rejected)
            await self._collect_top_messages(batch[middle:], tops, rejected)
            return
        not_member = {
            utils.get_peer_id(chat)
            for chat in getattr(result, "chats", [])
            if isinstance(chat, (types.ChannelForbidden, types.ChatForbidden))
            or getattr(chat, "left", False)
            or getattr(chat, "deactivated", False)
        }
        requested = {chat_id for chat_id, _ in batch}
        for dialog in getattr(result, "dialogs", []):
            if not isinstance(dialog, types.Dialog):
                continue
            peer_id = utils.get_peer_id(dialog.peer)
            if str(peer_id) in requested and peer_id not in not_member:
                tops[str(peer_id)] = dialog.top_message

    async def _full_entity(self, entity: Any) -> Any:
        # Session-cache hits are InputPeer* objects carrying only id and access hash, so metadata
        # reads fetch the full entity by id (users.getUsers / channels.getChannels, not username lookup).
        if isinstance(entity, _INPUT_PEER_TYPES):
            return await self._call(self.client.get_entity(entity))
        return entity

    async def get_message_media(
        self,
        *,
        chat_ref: str,
        message_id: int,
        include_album: bool,
    ) -> tuple[list[Any], ResponseMeta]:
        entity = await self._resolve_entity(chat_ref)
        chat_id = self._entity_key(chat_ref, entity)
        target = await self._fetch_message(entity, message_id)
        descriptors = await self._media_descriptors(
            entity=entity,
            chat_id=chat_id,
            anchor_message=target,
            include_album=include_album,
        )
        return [descriptor.item for descriptor in descriptors], ResponseMeta(
            include_album=include_album,
        )

    async def stream_message_media(
        self,
        *,
        chat_ref: str,
        message_id: int,
        media_id: str,
    ) -> MediaStream:
        entity = await self._resolve_entity(chat_ref)
        chat_id = self._entity_key(chat_ref, entity)
        target = await self._fetch_message(entity, message_id)
        descriptors = await self._media_descriptors(
            entity=entity,
            chat_id=chat_id,
            anchor_message=target,
            include_album=True,
        )
        descriptor = next((item for item in descriptors if item.item.media_id == media_id), None)
        if descriptor is None:
            raise ResourceNotFoundError(f"Media item {media_id} was not found.")

        # Fetch the first chunk before headers are sent, so flood waits and connection errors
        # still become proper HTTP errors. The permit is held until the response closes the stream.
        chunks = self._download_chunks(descriptor)
        try:
            first = await chunks.__anext__()
        except StopAsyncIteration:
            first = b""
        except BaseException:
            await chunks.aclose()
            raise
        return MediaStream(
            file_name=descriptor.file_name,
            content_type=descriptor.content_type,
            size_bytes=descriptor.size_bytes,
            chunks=_PrefetchedStream(first, chunks),
        )

    async def bundle_message_media(
        self,
        *,
        chat_ref: str,
        message_id: int,
        include_album: bool,
    ) -> MediaBundle:
        entity = await self._resolve_entity(chat_ref)
        chat_id = self._entity_key(chat_ref, entity)
        target = await self._fetch_message(entity, message_id)
        descriptors = await self._media_descriptors(
            entity=entity,
            chat_id=chat_id,
            anchor_message=target,
            include_album=include_album,
        )
        if not descriptors:
            raise ResourceNotFoundError(f"Message {message_id} does not contain downloadable media.")
        limit = self.settings.telegram_bundle_max_bytes
        if sum(descriptor.size_bytes or 0 for descriptor in descriptors) > limit:
            raise BundleTooLargeError(limit)

        # Names are chosen up front so the manifest records each entry's real archive path.
        used_names = {"manifest.json"}
        names = [unique_archive_name(descriptor.file_name, used_names) for descriptor in descriptors]
        manifest = [
            {**descriptor.item.model_dump(mode="json"), "archive_name": name}
            for descriptor, name in zip(descriptors, names, strict=True)
        ]
        # Media is already compressed: store entries and spool to disk instead of holding the ZIP in memory.
        spool = tempfile.SpooledTemporaryFile(max_size=_DOWNLOAD_SPOOL_BYTES)  # closed by the bundle stream
        try:
            written = 0
            with zipfile.ZipFile(spool, mode="w", compression=zipfile.ZIP_STORED) as archive:
                archive.writestr("manifest.json", json.dumps(manifest, indent=2))
                for descriptor, name in zip(descriptors, names, strict=True):
                    with archive.open(name, mode="w", force_zip64=True) as entry:
                        # aclosing releases the download permit as soon as the cap stops the stream.
                        async with aclosing(self._download_chunks(descriptor)) as chunks:
                            async for chunk in chunks:
                                written += len(chunk)
                                if written > limit:
                                    raise BundleTooLargeError(limit)
                                entry.write(chunk)
            size = spool.tell()
            if size > limit:  # The cap is on the archive, including the manifest and ZIP headers.
                raise BundleTooLargeError(limit)
        except BaseException:
            spool.close()
            raise

        bundle_name = f"telegram-message-{message_id}-media.zip"
        return MediaBundle(file_name=bundle_name, file=spool, size_bytes=size)

    async def _media_descriptors(
        self,
        *,
        entity: Any,
        chat_id: str,
        anchor_message: Any,
        include_album: bool,
    ) -> list[MediaDescriptor]:
        messages = [anchor_message]
        grouped_id = getattr(anchor_message, "grouped_id", None)
        if include_album and grouped_id:
            lower_bound = max(anchor_message.id - self.settings.telegram_album_window, 0)
            upper_bound = anchor_message.id + self.settings.telegram_album_window
            siblings = await self._history_call(
                self.client.get_messages(
                    entity,
                    limit=(self.settings.telegram_album_window * 2) + 1,
                    min_id=lower_bound,
                    max_id=upper_bound,
                    reverse=True,
                    wait_time=self.settings.telegram_history_wait_time,
                )
            )
            messages = [message for message in siblings if getattr(message, "grouped_id", None) == grouped_id]
            if not messages:
                messages = [anchor_message]

        return build_media_descriptors(
            chat_id=chat_id,
            anchor_message_id=anchor_message.id,
            messages=sorted(messages, key=lambda item: item.id),
        )

    async def _download_chunks(self, descriptor: MediaDescriptor) -> AsyncGenerator[bytes, None]:
        """Download under the shared permit, translating Telegram errors for every chunk."""
        async with self._download_limiter:
            chunks = self.client.iter_download(descriptor.download_media).__aiter__()
            try:
                while True:
                    try:
                        chunk = await self._translate_errors(chunks.__anext__())
                    except StopAsyncIteration:
                        return
                    yield chunk
            finally:
                # Telethon only returns a borrowed other-DC sender at EOF; an aborted download must close it.
                close = getattr(chunks, "close", None)
                if close is not None:
                    await close()

    async def _fetch_message(self, entity: Any, message_id: int) -> Any:
        message = await self._call(self.client.get_messages(entity, ids=message_id))
        if message is None:
            raise ResourceNotFoundError(f"Message {message_id} was not found.")
        return message

    async def _resolve_entity(
        self,
        peer_ref: str | None,
        *,
        allow_remote_lookup: bool = False,
    ) -> Any:
        if peer_ref is None:
            return None
        cache_key = str(peer_ref)
        if cache_key in self._entity_cache:
            return self._entity_cache[cache_key]

        if str(peer_ref).strip().lower() in {"me", "self"}:
            entity = await self._resolve_self()
        elif self._is_numeric_reference(peer_ref):
            entity = await self._resolve_numeric(self._lookup_candidates(peer_ref))
        else:
            name = str(peer_ref).strip()
            entity = self._session_input_entity(name)
            if entity is None:
                if not allow_remote_lookup:
                    raise ResourceNotFoundError(
                        f"Unknown chat reference '{peer_ref}'. Resolve it once and use its numeric id."
                    )
                entity = await self._resolve_remote_name(name)

        self._remember_entity(cache_key, entity)
        self._remember_entity(self._entity_key(peer_ref, entity), entity)
        return entity

    async def _resolve_self(self) -> Any:
        """The owner's concrete input peer, so ids and sender filters work like any other user."""
        if self._self_peer is None:
            peer = await self._call(self.client.get_me(input_peer=True))
            if peer is None:
                raise self._session_rejected("get-me-unauthorized")
            self._self_peer = peer
        return self._self_peer

    def _session_input_entity(self, candidate: Any) -> Any | None:
        """Look a peer up in the session database only; never touches the network.

        `TelegramClient.get_input_entity` falls back to `contacts.resolveUsername` for strings,
        the most flood-prone read method, so string lookups must not go through it.
        """
        try:
            return self.client.session.get_input_entity(candidate)
        except (TypeError, ValueError):
            return None

    async def _resolve_numeric(self, candidates: list[Any]) -> Any:
        for candidate in candidates:
            entity = self._session_input_entity(candidate)
            if entity is not None:
                return entity
        # Numeric IDs never trigger username resolution; Telethon may try users.getUsers or
        # channels.getChannels with a zero access hash, which only succeeds for known peers.
        for candidate in candidates:
            try:
                return await self._call(self.client.get_input_entity(candidate))
            except (TypeError, ValueError, ResourceNotFoundError):
                pass
        try:
            return await self._call(self.client.get_entity(candidates[0]))
        except (TypeError, ValueError) as exc:
            raise ResourceNotFoundError(f"Unknown chat reference '{candidates[0]}'.") from exc

    async def _resolve_remote_name(self, name: str) -> Any:
        """Resolve a username, phone or invite link through Telegram under a strict local budget."""
        key = name.lower()
        self._raise_if_unresolvable(key, name)
        async with self._resolve_lock:
            # A concurrent request may have resolved (and session-cached) or rejected it meanwhile.
            cached = self._session_input_entity(name)
            if cached is not None:
                return cached
            self._raise_if_unresolvable(key, name)
            retry_after = self._resolve_budget.reserve()
            if retry_after:
                logger.warning("telegram_resolve_budget_exhausted retry_after=%s", retry_after)
                raise LocalRateLimitError(
                    retry_after,
                    "Too many new usernames were resolved recently. Reuse numeric IDs or retry later.",
                )
            try:
                return await self._call(self.client.get_entity(name))
            except (TypeError, ValueError, ResourceNotFoundError) as exc:
                self._remember_unresolvable(key)
                raise ResourceNotFoundError(f"Unknown chat reference '{name}'.") from exc

    def _raise_if_unresolvable(self, key: str, name: str) -> None:
        if key in self._unresolvable:
            raise ResourceNotFoundError(f"Unknown chat reference '{name}'.")

    def _remember_unresolvable(self, key: str) -> None:
        self._unresolvable.add(key)

    @staticmethod
    def _is_numeric_reference(peer_ref: str | None) -> bool:
        return bool(peer_ref is not None and _INTEGER_REF.match(str(peer_ref)))

    def _lookup_candidates(self, peer_ref: str) -> list[Any]:
        value = str(peer_ref).strip()
        if not self._is_numeric_reference(value):
            return [value]

        numeric = int(value)
        candidates: list[Any] = []

        if numeric < 0:
            if abs(numeric) > 1_000_000_000_000:
                candidates.append(utils.get_peer(numeric))
            else:
                if abs(numeric) > _MAX_SIGNED_CHAT_ID:
                    candidates.append(types.PeerChannel(abs(numeric)))
                candidates.append(utils.get_peer(numeric))
        else:
            # A bare positive id is a user, or a channel id from an older response format.
            # PeerChat is excluded: Telethon casts it to InputPeerChat without any lookup, which
            # would turn every unknown id into a phantom basic group.
            candidates.extend([types.PeerUser(numeric), types.PeerChannel(numeric), numeric])

        deduped: list[Any] = []
        seen: set[str] = set()
        for candidate in candidates:
            marker = repr(candidate)
            if marker in seen:
                continue
            seen.add(marker)
            deduped.append(candidate)
        return deduped

    def _remember_entity(self, key: str, entity: Any) -> None:
        self._entity_cache[key] = entity
        overflow = len(self._entity_cache) - self.settings.telegram_entity_cache_limit
        if overflow > 0:
            for stale_key in list(self._entity_cache.keys())[:overflow]:
                self._entity_cache.pop(stale_key, None)

    def _entity_key(self, peer_ref: str | None, entity: Any) -> str:
        """The marked chat id (-100… for channels), the same format /resolve and chats list return."""
        if entity is None:
            return str(peer_ref)
        try:
            return str(utils.get_peer_id(entity))
        except (TypeError, ValueError):
            pass
        entity_id = (
            getattr(entity, "channel_id", None)
            or getattr(entity, "chat_id", None)
            or getattr(
                entity,
                "user_id",
                None,
            )
        )
        if entity_id is None and hasattr(entity, "id"):
            entity_id = entity.id
        return str(entity_id if entity_id is not None else peer_ref)

    def _validate_page_size(self, page_size: int) -> None:
        if page_size < 1 or page_size > self.settings.max_page_size:
            raise BadRequestError(f"page_size must be between 1 and {self.settings.max_page_size}")

    @staticmethod
    def _validate_page(page: int) -> None:
        if page < 1:
            raise BadRequestError("page must be greater than or equal to 1")

    async def _history_call(self, awaitable: Any) -> Any:
        async with self._history_limiter:
            return await self._call(awaitable)

    async def _call(self, awaitable: Any) -> Any:
        """Run one Telethon RPC through the pacer and error mapping; every request-path RPC must go through here.

        Never pass an awaitable that itself calls _call or _history_call: with one free slot that deadlocks.
        """
        async with self._pacer.slot():
            return await self._translate_errors(awaitable)

    async def _translate_errors(self, awaitable: Any) -> Any:
        try:
            return await awaitable
        except (FrozenMethodInvalidError, FrozenParticipantMissingError) as exc:
            logger.error("telegram_account_frozen error=%s", type(exc).__name__)
            raise TelegramAccountFrozenError(
                "Telegram reports this account as frozen; the method is unavailable. Check the Telegram app."
            ) from exc
        except FloodError as exc:
            # FLOOD_WAIT, FLOOD_PREMIUM_WAIT, SLOWMODE_WAIT and similar all carry `seconds`.
            seconds = getattr(exc, "seconds", None)
            if seconds is None:
                raise TelegramProxyError(
                    title="Telegram flood error",
                    detail=str(exc),
                    status_code=429,
                    type="https://telegram-proxy/errors/flood-wait",
                ) from exc
            logger.warning("telegram_flood_wait error=%s seconds=%s", type(exc).__name__, seconds)
            raise TelegramFloodWaitError(max(1, math.ceil(seconds))) from exc
        except AuthKeyDuplicatedError as exc:
            raise self._session_rejected(
                type(exc).__name__,
                "Telegram rejected this session because it was used elsewhere at the same time. "
                "Run telegram-proxy-auth and restart the service.",
            ) from exc
        except (tg_errors.UnauthorizedError, tg_errors.AuthKeyError, tg_errors.AuthKeyNotFound) as exc:
            # Revoked, expired or deactivated sessions and lost auth keys: terminal until re-authentication.
            raise self._session_rejected(type(exc).__name__) from exc
        except (
            UsernameInvalidError,
            UsernameNotOccupiedError,
            InviteHashInvalidError,
            InviteHashExpiredError,
            PeerIdInvalidError,
            ChatIdInvalidError,
            UserIdInvalidError,
            ChannelInvalidError,
        ) as exc:
            raise ResourceNotFoundError(str(exc)) from exc
        except RPCError as exc:
            raise TelegramProxyError(
                title="Telegram RPC error",
                detail=str(exc),
                status_code=502,
                type="https://telegram-proxy/errors/telegram-rpc",
            ) from exc
        except (ConnectionError, TimeoutError) as exc:
            logger.warning("telegram_connection_failed error=%s", type(exc).__name__)
            raise TelegramConnectionError() from exc


@dataclass(slots=True)
class GatewayResult[T]:
    data: T
    meta: ResponseMeta


class _ObservedBotStream(AsyncIterator[bytes]):
    """Preserve response ownership and report failures after headers were sent."""

    def __init__(self, stream: BotFileStream, record_error: Callable[[BotApiError], None]) -> None:
        self._stream = stream
        self._record_error = record_error

    def __aiter__(self) -> _ObservedBotStream:
        return self

    async def __anext__(self) -> bytes:
        try:
            return await self._stream.__anext__()
        except BotApiError as exc:
            self._record_error(exc)
            raise

    async def aclose(self) -> None:
        await self._stream.aclose()


# Bot failures that describe the provider itself; request-scoped errors (not-found, bad-request,
# file-too-large) stay with the request that caused them.
_PROVIDER_WIDE_BOT_ERRORS = frozenset({"auth-required", "rate-limited", "unavailable", "invalid-response", "conflict"})


class TelegramGateway:
    """Capability router. Provider provenance belongs to each result, never global state."""

    def __init__(
        self,
        settings: Settings,
        *,
        telethon: TelethonGateway | None = None,
        bot: BotApiClient | None = None,
        store: BotUpdateStore | None = None,
    ) -> None:
        self.settings = settings
        self.telethon = telethon or TelethonGateway(settings)
        self.bot = bot
        self.store = store
        self._telethon_started = False
        self._bot_initialized = False
        self._store_initialized = False
        self._started = False
        self._cache_ready = False
        self._verified_connection_id: str | None = None
        self._identity_error = False
        self._bot_error: BotApiError | None = None
        self._last_error: str | None = None
        self._last_update_at: datetime | None = None
        self._retry_until = 0.0
        self._poll_task: asyncio.Task[None] | None = None
        self._supervisor_task: asyncio.Task[None] | None = None
        self._lifecycle_lock = asyncio.Lock()

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if self._started:
                return
            if self.settings.telegram_bot_mode == "off":
                # Without the Bot provider a broken session at boot is fatal: fail fast and visibly.
                await self.telethon.start()
                self._telethon_started = self._started = True
                self._start_supervisor()
                return
            self.bot = self.bot or BotApiClient(
                self.settings.telegram_bot_token.get_secret_value(),
                base_url=self.settings.telegram_bot_api_base_url,
                request_timeout=self.settings.telegram_bot_request_timeout,
            )
            assert self.settings.telegram_bot_owner_user_id is not None
            self.store = self.store or BotUpdateStore(
                self.settings.telegram_bot_store_path,
                self.settings.telegram_bot_store_key.get_secret_value(),
                self.settings.telegram_bot_owner_user_id,
                self.settings.telegram_bot_retention_days,
            )
            try:
                self.store.initialize()
                self.store.prepare_startup()
                self._store_initialized = True
            except Exception:
                self._last_error = "store-unavailable"
                logger.error("bot_startup_failed reason=store-unavailable")
            try:
                await self._start_telethon()
            except Exception as exc:
                # The supervisor keeps retrying; Bot-only reads stay available meanwhile.
                logger.warning("telethon_startup_failed error=%s detail=%s", type(exc).__name__, exc)
            if self._store_initialized and not self._identity_error:
                try:
                    await self._initialize_bot()
                    await self._drain()
                    logger.info("bot_startup_succeeded")
                except BotApiError as exc:
                    self._record_error(exc)
                except Exception:
                    self._record_error(BotApiError("unavailable"))
                if self._last_error != "webhook-configured" and not (
                    self._bot_error and self._bot_error.reason == "auth-required"
                ):
                    self._poll_task = asyncio.create_task(self._poll_loop(), name="telegram-bot-poller")
            self._started = True
            self._start_supervisor()

    async def _start_telethon(self) -> None:
        """Start Telethon and, with the Bot provider enabled, verify both name the same owner."""
        await self.telethon.start()
        if self.settings.telegram_bot_mode != "off":
            try:
                me = await self.telethon.get_me()
            except BaseException:
                await self.telethon.stop()
                raise
            self._identity_error = me.id != str(self.settings.telegram_bot_owner_user_id)
            if self._identity_error:
                self._last_error = "owner-mismatch"
                if self._store_initialized and self.store is not None:
                    self.store.clear_messages()
        self._telethon_started = True

    def _start_supervisor(self) -> None:
        if self.settings.telegram_reconnect_interval > 0:
            self._supervisor_task = asyncio.create_task(self._supervise_telethon(), name="telethon-supervisor")

    async def _supervise_telethon(self) -> None:
        """Restore Telethon after its bounded auto-reconnect gives up or a hybrid-mode start failed.

        A rejected session is terminal (it needs telegram-proxy-auth), so the supervisor stops then.
        Open update streams are closed on disconnect so clients re-sync with chats_latest.
        """
        base = self.settings.telegram_reconnect_interval
        delay = base
        while True:
            await asyncio.sleep(delay)
            if self.telethon.auth_failed:
                logger.error("telethon_supervisor_stopped reason=session-rejected")
                return
            if self._telethon_started and self.telethon.is_connected():
                delay = base
                continue
            try:
                if not self._telethon_started:
                    await self._start_telethon()
                else:
                    logger.warning("telethon_disconnected action=reconnect")
                    self.telethon.updates.close_all("telegram-disconnected")
                    await self.telethon.reconnect()
                logger.info("telethon_connection_restored")
                delay = base
            except AuthenticationRequiredError as exc:
                logger.error("telethon_supervisor_stopped reason=auth-required detail=%s", exc.detail)
                return
            except Exception as exc:
                delay = min(delay * 2, 60.0)
                logger.warning("telethon_reconnect_failed error=%s retry_in=%s", type(exc).__name__, delay)

    async def _initialize_bot(self) -> None:
        assert self.bot is not None
        await self.bot.start()
        webhook = await self.bot.get_webhook_info()
        if webhook.get("url"):
            self._last_error = "webhook-configured"
            logger.error("bot_startup_failed reason=webhook-configured remove-webhook-manually")
            raise BotApiError("bad-request")
        self._bot_initialized = True

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            self._cache_ready = False
            self._verified_connection_id = None
            for task in (self._supervisor_task, self._poll_task):
                if task is not None:
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
            self._poll_task = self._supervisor_task = None
            try:
                if self.bot is not None:
                    await self.bot.close()
            finally:
                try:
                    await self.telethon.stop()
                finally:
                    if self.store is not None:
                        self.store.close()
                    self._started = self._telethon_started = self._bot_initialized = False
                    self._store_initialized = False

    async def _verify_connection(self) -> None:
        assert self.store is not None and self.bot is not None
        self._verified_connection_id = None
        connection = self.store.get_active_connection()
        if connection is None:
            return
        current = await self.bot.get_business_connection(str(connection["id"]))
        if current["user"]["id"] != self.settings.telegram_bot_owner_user_id:
            self.store.clear_messages()
            self._identity_error = True
            self._last_error = "owner-mismatch"
            return
        if self.store.revalidate_connection(current):
            self._verified_connection_id = str(current["id"])

    async def _poll_once(self, timeout: int) -> bool:
        assert self.bot is not None and self.store is not None
        if self.store.prepare_poll(timeout):
            self._cache_ready = False
            self._verified_connection_id = None
            timeout = 0
        # Telegram keeps undelivered updates for about a day. After a longer gap since the last successful
        # poll was sent (a suspended host, a long outage), deletions may be lost, so the cache is cleared and
        # must be drained and reverified. Success is recorded as the send time: only updates before it are
        # certainly delivered, however long the poll then took.
        started_at = self.store.now()
        if self.store.clear_if_poll_gap():
            self._cache_ready = False
            self._verified_connection_id = None
            logger.warning("bot_cache_cleared reason=poll-gap")
        updates = await self.bot.get_updates(self.store.next_update_offset(), timeout)
        # Cache lookups cannot interleave with this synchronous SQLite transaction.
        self.store.ingest_updates(updates)
        self.store.record_poll_success(started_at)
        self._last_update_at = datetime.now(UTC)
        if updates:
            self._cache_ready = False
            logger.debug("bot_cache_batch count=%d offset=%s", len(updates), self.store.next_update_offset())
        return bool(updates)

    async def _drain(self) -> None:
        self._cache_ready = False
        assert self.store is not None
        self.store.prepare_startup()
        while await self._poll_once(0):
            pass
        await self._verify_connection()
        if self._bot_error is not None and (
            self._bot_error.reason == "auth-required"
            or (self._bot_error.reason == "rate-limited" and self._retry_until > asyncio.get_running_loop().time())
        ):
            return
        self._cache_ready = not self._identity_error
        if not self._identity_error:
            self._bot_error = None
            self._last_error = None

    def _record_error(self, error: BotApiError) -> None:
        self._cache_ready = False
        # Auth failures remain terminal until restart; another concurrent request
        # must not replace them with an otherwise recoverable error.
        if self._bot_error is not None and self._bot_error.reason == "auth-required":
            return
        if (
            self._bot_error is not None
            and self._bot_error.reason == "rate-limited"
            and error.reason not in {"auth-required", "rate-limited"}
            and self._retry_until > asyncio.get_running_loop().time()
        ):
            return
        self._bot_error = error
        if self._last_error != "webhook-configured":
            self._last_error = error.reason
        if error.reason == "rate-limited":
            self._retry_until = max(self._retry_until, asyncio.get_running_loop().time() + (error.retry_after or 0))
        logger.warning("bot_provider_failed reason=%s", error.reason)

    async def _poll_loop(self) -> None:
        delay = 1
        while True:
            if self._identity_error:
                return
            if self._bot_error is not None and self._bot_error.reason == "auth-required":
                return
            remaining = self._retry_until - asyncio.get_running_loop().time()
            if remaining > 0:
                await asyncio.sleep(remaining)
            try:
                if not self._bot_initialized:
                    await self._initialize_bot()
                if not self._cache_ready:
                    await self._drain()
                else:
                    changed = await self._poll_once(self.settings.telegram_bot_poll_timeout)
                    if changed:
                        await self._drain()
                delay = 1
                # Also yields for deterministic fake transports and empty polls.
                await asyncio.sleep(0)
            except BotApiError as exc:
                self._record_error(exc)
                if exc.reason == "auth-required" or self._last_error == "webhook-configured":
                    return
                pause = exc.retry_after if exc.reason == "rate-limited" else delay
                logger.warning("bot_poller_retry reason=%s delay=%s", exc.reason, pause)
                await asyncio.sleep(pause or 0)
                delay = min(delay * 2, 30)
            except Exception:
                self._record_error(BotApiError("unavailable"))
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

    def _telethon(self) -> TelethonGateway:
        if self.telethon.auth_failed:
            raise AuthenticationRequiredError(_SESSION_REJECTED_DETAIL)
        if not self._telethon_started or not self.telethon.is_connected():
            raise TelegramProxyError(
                title="Telegram capability unavailable",
                detail="This operation requires a healthy Telethon session.",
                status_code=503,
                type="https://telegram-proxy/errors/telegram-capability-unavailable",
            )
        return self.telethon

    def _bot_available(self) -> bool:
        if self.settings.telegram_bot_mode != "primary":
            return False
        if self._last_error == "webhook-configured":
            raise TelegramProxyError(
                title="Telegram bot configuration required",
                detail="Remove the configured bot webhook manually before using the polling service.",
                status_code=503,
                type="https://telegram-proxy/errors/telegram-bot-configuration",
            )
        if self._identity_error:
            raise TelegramProxyError(
                title="Telegram owner mismatch",
                detail="Bot and Telethon owner identities do not match.",
                status_code=503,
                type="https://telegram-proxy/errors/telegram-bot-owner-mismatch",
            )
        if self._bot_error is not None:
            if self._bot_error.reason == "auth-required":
                raise self._bot_error
            if self._bot_error.reason == "rate-limited":
                remaining = self._retry_until - asyncio.get_running_loop().time()
                if remaining > 0:
                    raise BotApiError("rate-limited", retry_after=math.ceil(remaining))
            if not self._bot_error.fallback_allowed and self._bot_error.reason != "rate-limited":
                raise self._bot_error
        return self._bot_initialized and self._cache_ready and self._verified_connection_id is not None

    @staticmethod
    def _result[T](
        data: T,
        *,
        provider: Literal["bot_api", "telethon"] = "telethon",
        fallback: bool = False,
        meta: ResponseMeta | None = None,
    ) -> GatewayResult[T]:
        return GatewayResult(
            data, (meta or ResponseMeta()).model_copy(update={"provider": provider, "fallback_used": fallback})
        )

    def _telethon_ready(self) -> bool:
        return self._telethon_started and self.telethon.healthy()

    @staticmethod
    def _bot_chat_ref(reference: str) -> bool:
        return bool(re.fullmatch(r"-\d+|@[A-Za-z0-9_]+", reference))

    @staticmethod
    def _private_ref(reference: str) -> bool:
        return bool(re.fullmatch(r"[1-9]\d*", reference))

    @staticmethod
    def _fallback(method: str, reason: str) -> None:
        logger.info("telegram_provider_fallback method=%s reason=%s", method, reason)

    def _request_error(self, exc: BotApiError) -> None:
        """Record only provider-wide failures; a bad or inaccessible chat must not block other requests."""
        if exc.reason in _PROVIDER_WIDE_BOT_ERRORS:
            self._record_error(exc)

    def health_status(self) -> HealthStatus:
        telethon_healthy = self._telethon_started and self.telethon.healthy()
        enabled = self.settings.telegram_bot_mode != "off"
        bot_healthy = (
            enabled
            and self._bot_initialized
            and self._cache_ready
            and self._verified_connection_id is not None
            and self._bot_error is None
            and not self._identity_error
        )
        return HealthStatus(
            status="ok" if telethon_healthy and (not enabled or bot_healthy) else "degraded",
            telegram_connected=telethon_healthy,
            session_file=str(self.settings.session_file_path),
            primary_provider="bot_api" if self.settings.telegram_bot_mode == "primary" else "telethon",
            bot_api=BotHealth(
                mode=self.settings.telegram_bot_mode,
                healthy=bot_healthy,
                poller_running=self._poll_task is not None and not self._poll_task.done(),
                secretary_connection_verified=self._verified_connection_id is not None and not self._identity_error,
                last_update_at=self._last_update_at,
                last_error=self._last_error,
            ),
            telethon=TelethonHealth(healthy=telethon_healthy),
        )

    async def get_me(self) -> GatewayResult[ContactSummary]:
        return self._result(await self._telethon().get_me())

    async def list_contacts(self, *, page: int, page_size: int) -> GatewayResult[list[ContactSummary]]:
        data, meta = await self._telethon().list_contacts(page=page, page_size=page_size)
        return self._result(data, meta=meta)

    async def list_chats(self, *, page: int, page_size: int) -> GatewayResult[list[ChatSummary]]:
        data, meta = await self._telethon().list_chats(page=page, page_size=page_size)
        return self._result(data, meta=meta)

    async def list_topics(self, *, chat_ref: str, page: int, page_size: int) -> GatewayResult[list[ForumTopic]]:
        data, meta = await self._telethon().list_topics(chat_ref=chat_ref, page=page, page_size=page_size)
        return self._result(data, meta=meta)

    async def list_common_chats(self, *, user_ref: str, page: int, page_size: int) -> GatewayResult[list[ChatSummary]]:
        data, meta = await self._telethon().list_common_chats(user_ref=user_ref, page=page, page_size=page_size)
        return self._result(data, meta=meta)

    async def join_chat(self, chat_ref: str) -> GatewayResult[ChatJoinResult]:
        return self._result(await self._telethon().join_chat(chat_ref))

    async def latest_messages(self, chat_ids: list[str]) -> GatewayResult[list[ChatLatest]]:
        return self._result(await self._telethon().latest_messages(chat_ids))

    def updates_hub(self) -> UpdateHub:
        return self._telethon().updates_hub()

    async def get_chat(self, chat_ref: str) -> GatewayResult[ChatDetail]:
        eligible = self.settings.telegram_bot_mode == "primary" and self._bot_chat_ref(chat_ref)
        if eligible and self._bot_available():
            assert self.bot is not None
            try:
                chat = serialize_bot_chat(await self.bot.get_chat(chat_ref))
                if self._bot_available() and chat.type != "user":
                    return self._result(chat, provider="bot_api")
            except BotApiError as exc:
                self._request_error(exc)
                if not exc.fallback_allowed:
                    raise
        if eligible:
            self._bot_available()  # A concurrent terminal error must also block this request's fallback.
            self._fallback("get_chat", self._last_error or "not-ready")
        return self._result(await self._telethon().get_chat(chat_ref), fallback=eligible)

    async def resolve(self, peer_ref: str) -> GatewayResult[ResolveResult]:
        # An explicit resolve should leave the peer usable for history and join, which only the
        # personal session can do. Bot metadata answers only when Telethon already knows the peer
        # or cannot be used at all.
        eligible = (
            self.settings.telegram_bot_mode == "primary"
            and self._bot_chat_ref(peer_ref)
            and (not self._telethon_ready() or self.telethon.knows_peer(peer_ref))
        )
        if eligible and self._bot_available():
            assert self.bot is not None
            try:
                chat = serialize_bot_chat(await self.bot.get_chat(peer_ref))
                # getChat for a private username is the bot's own visibility,
                # not proof of the personal account's private peer identity.
                if self._bot_available() and chat.type != "user":
                    return self._result(
                        ResolveResult(
                            input=peer_ref,
                            peer=PeerRef(id=chat.id, display_name=chat.title, username=chat.username, type=chat.type),
                        ),
                        provider="bot_api",
                    )
            except BotApiError as exc:
                self._request_error(exc)
                if not exc.fallback_allowed:
                    raise
        if eligible:
            self._bot_available()
            self._fallback("resolve", self._last_error or "not-ready")
        return self._result(await self._telethon().resolve(peer_ref), fallback=eligible)

    async def list_messages(
        self,
        *,
        chat_ref: str,
        page: int,
        page_size: int,
        filters: MessageFilter = MessageFilter(),
        include_raw: bool = True,
    ) -> GatewayResult[list[MessageSummary]]:
        data, meta = await self._telethon().list_messages(
            chat_ref=chat_ref, page=page, page_size=page_size, filters=filters, include_raw=include_raw
        )
        return self._result(data, meta=meta)

    def _cached_message(self, chat_ref: str, message_id: int) -> dict[str, Any] | None:
        if message_id <= 0:
            raise BadRequestError("message_id must be positive")
        if not self._bot_available():
            return None
        assert self.store is not None and self._verified_connection_id is not None
        try:
            if self.store.clear_if_poll_gap():
                self._cache_ready = False
                self._verified_connection_id = None
                logger.warning("bot_cache_cleared reason=poll-gap")
                return None
            return self.store.get_message(self._verified_connection_id, int(chat_ref), message_id)
        except Exception:
            self._record_error(BotApiError("invalid-response"))
            return None

    async def get_message(self, *, chat_ref: str, message_id: int) -> GatewayResult[MessageDetail]:
        eligible = self.settings.telegram_bot_mode == "primary" and self._private_ref(chat_ref)
        if eligible:
            raw = self._cached_message(chat_ref, message_id)
            if raw is not None:
                try:
                    return self._result(serialize_bot_message(raw), provider="bot_api")
                except BotApiError as exc:
                    self._record_error(exc)
                    if not exc.fallback_allowed:
                        raise
            self._fallback("get_message", self._last_error or "cache-miss")
        return self._result(
            await self._telethon().get_message(chat_ref=chat_ref, message_id=message_id), fallback=eligible
        )

    async def get_message_context(
        self, *, chat_ref: str, message_id: int, context_size: int
    ) -> GatewayResult[MessageContext]:
        data = await self._telethon().get_message_context(
            chat_ref=chat_ref, message_id=message_id, context_size=context_size
        )
        return self._result(data, meta=ResponseMeta(context_size=context_size))

    async def search_messages(
        self,
        *,
        query: str | None,
        chat_ref: str | None,
        page: int,
        page_size: int,
        filters: MessageFilter = MessageFilter(),
        include_raw: bool = True,
    ) -> GatewayResult[list[MessageSummary]]:
        data, meta = await self._telethon().search_messages(
            query=query,
            chat_ref=chat_ref,
            page=page,
            page_size=page_size,
            filters=filters,
            include_raw=include_raw,
        )
        return self._result(data, meta=meta)

    async def get_message_media(
        self, *, chat_ref: str, message_id: int, include_album: bool
    ) -> GatewayResult[list[MediaItem]]:
        eligible = self.settings.telegram_bot_mode == "primary" and self._private_ref(chat_ref) and not include_album
        if eligible:
            result = await self.get_message(chat_ref=chat_ref, message_id=message_id)
            return self._result(
                result.data.media,
                provider=result.meta.provider or "telethon",
                fallback=bool(result.meta.fallback_used),
                meta=ResponseMeta(include_album=False),
            )
        data, meta = await self._telethon().get_message_media(
            chat_ref=chat_ref, message_id=message_id, include_album=include_album
        )
        return self._result(data, meta=meta)

    async def stream_message_media(self, *, chat_ref: str, message_id: int, media_id: str) -> MediaStream:
        eligible = (
            self.settings.telegram_bot_mode == "primary"
            and self._private_ref(chat_ref)
            and media_id == f"{message_id}:0"
        )
        if eligible:
            raw = self._cached_message(chat_ref, message_id)
            if raw is not None:
                assert self.bot is not None
                try:
                    message = serialize_bot_message(raw)
                    media = bot_media_object(raw)
                    if media is not None and message.media:
                        item = message.media[0]
                        hosted = self.settings.telegram_bot_api_base_url.rstrip("/") == "https://api.telegram.org"
                        if not hosted or item.size_bytes is None or item.size_bytes <= 20 * 1024 * 1024:
                            file = await self.bot.get_file(str(media["file_id"]))
                            # Recheck after every await: a concurrent revoke, edit, deletion, 401 or 429 can
                            # invalidate the selected message before the stream is handed out.
                            if self._cached_message(chat_ref, message_id) == raw:
                                chunks = await self.bot.open_file(str(file["file_path"]))
                                accepted = False
                                try:
                                    if self._cached_message(chat_ref, message_id) == raw:
                                        accepted = True
                                        return MediaStream(
                                            file_name=item.file_name or f"telegram-{message_id}",
                                            content_type=item.mime_type or "application/octet-stream",
                                            size_bytes=item.size_bytes,
                                            chunks=_ObservedBotStream(chunks, self._record_error),
                                            provider="bot_api",
                                        )
                                finally:
                                    if not accepted:
                                        await chunks.aclose()
                except BotApiError as exc:
                    self._request_error(exc)
                    if not exc.fallback_allowed:
                        raise
            self._bot_available()
            self._fallback("stream_message_media", self._last_error or "cache-miss-or-file-limit")
        stream = await self._telethon().stream_message_media(
            chat_ref=chat_ref, message_id=message_id, media_id=media_id
        )
        stream.fallback_used = eligible
        return stream

    async def bundle_message_media(self, *, chat_ref: str, message_id: int, include_album: bool) -> MediaBundle:
        return await self._telethon().bundle_message_media(
            chat_ref=chat_ref, message_id=message_id, include_album=include_album
        )

    async def download_chat_photo(self, chat_ref: str) -> ChatPhoto:
        # Profile photos are a Telethon capability; the Bot cache holds no chat photos.
        return await self._telethon().download_chat_photo(chat_ref)
