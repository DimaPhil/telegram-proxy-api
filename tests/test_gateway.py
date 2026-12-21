from __future__ import annotations

import asyncio
import itertools
import json
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from telethon import errors as rpc_errors
from telethon import utils
from telethon.tl import types
from telethon.tl.functions.messages import GetCommonChatsRequest
from telethon.tl.tlobject import TLObject

from telegram_proxy_api import gateway as gateway_module
from telegram_proxy_api import pacing as pacing_module
from telegram_proxy_api.errors import (
    AuthenticationRequiredError,
    BadRequestError,
    BundleTooLargeError,
    LocalRateLimitError,
    ResourceNotFoundError,
    TelegramAccountFrozenError,
    TelegramConnectionError,
    TelegramFloodWaitError,
    TelegramProxyError,
)
from telegram_proxy_api.gateway import MessageFilter
from telegram_proxy_api.gateway import TelethonGateway as TelegramGateway
from tests.conftest import (
    make_chat,
    make_dialog,
    make_forward_header,
    make_media,
    make_message,
    make_user,
)


class FakeContactsResult:
    def __init__(self, users):
        self.users = users


class FakeSession:
    """Session-database lookups: synchronous and never networked, like Telethon's SQLiteSession."""

    def __init__(self, client):
        self._client = client

    def get_input_entity(self, lookup):
        self._client.session_lookups += 1
        for candidate, entity in self._client.input_entities:
            if candidate == lookup or repr(candidate) == repr(lookup):
                return entity
        raise ValueError("not cached")


class FakeClient:
    def __init__(self):
        self.session = FakeSession(self)
        self.session_lookups = 0
        self.remote_lookups: list[object] = []
        self.connected = False
        self.authorized = True
        self.input_entities: list[tuple[object, object]] = []
        self.entities: dict[object, object] = {}
        self.dialogs = []
        self.messages_by_id: dict[int, object] = {}
        self.range_messages = []
        self.search_messages = []
        self.history_messages = []
        self.contacts_result = FakeContactsResult([])
        self.get_input_entity_calls = 0
        self.full_entities: dict[int, object] = {}
        self.full_entity_lookups: list[object] = []
        self.iter_calls: list[dict[str, object]] = []
        self.yielded = 0
        self.common_chats = []
        self.common_chats_max_ids: list[int] = []
        self.profile_photos: dict[int, bytes] = {}
        self.profile_photo_calls: list[tuple[object, object, bool]] = []
        self.event_handlers: list[tuple[object, object]] = []

    def add_event_handler(self, callback, event):
        self.event_handlers.append((callback, event))

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.connected = False

    async def is_user_authorized(self):
        return self.authorized

    def is_connected(self):
        return self.connected

    async def get_me(self, input_peer=False):
        if input_peer:
            return types.InputPeerUser(user_id=1, access_hash=11)
        return make_user(1, first_name="Owner")

    async def get_input_entity(self, lookup):
        self.get_input_entity_calls += 1
        for candidate, entity in self.input_entities:
            if candidate == lookup or repr(candidate) == repr(lookup):
                return entity
        raise ValueError("not cached")

    async def get_entity(self, lookup):
        if isinstance(lookup, TLObject):
            self.full_entity_lookups.append(lookup)
            peer_id = utils.get_peer_id(lookup)
            if peer_id not in self.full_entities:
                # Telethon raises ValueError for peers it cannot find.
                raise ValueError(f"Could not find the input entity for {lookup!r}")
            return self.full_entities[peer_id]
        self.remote_lookups.append(lookup)
        await asyncio.sleep(0)
        if lookup not in self.entities:
            raise ValueError("not found")
        # Telethon stores every entity it receives in the session database.
        self.input_entities.append((lookup, self.entities[lookup]))
        return self.entities[lookup]

    async def get_dialogs(self, limit=None):
        return self.dialogs[:limit]

    async def get_messages(self, entity=None, ids=None, search=None, limit=None, add_offset=0, **kwargs):
        if ids is not None:
            return self.messages_by_id.get(ids)
        if search is not None:
            return self.search_messages[add_offset : add_offset + (limit or len(self.search_messages))]
        if kwargs.get("min_id") is not None or kwargs.get("max_id") is not None:
            return self.range_messages[: limit or len(self.range_messages)]
        return self.history_messages[add_offset : add_offset + (limit or len(self.history_messages))]

    async def iter_messages(
        self,
        entity=None,
        limit=None,
        *,
        offset_date=None,
        offset_id=0,
        add_offset=0,
        search=None,
        from_user=None,
        wait_time=None,
    ):
        self.iter_calls.append(
            {
                "limit": limit,
                "offset_date": offset_date,
                "offset_id": offset_id,
                "search": search,
                "from_user": from_user,
            }
        )
        source = self.search_messages if search is not None or entity is None else self.history_messages
        sender_id = utils.get_peer_id(from_user) if from_user is not None else None
        selected = [
            message
            for message in source
            if (not offset_id or message.id < offset_id)
            and (offset_date is None or message.date < offset_date)
            and (sender_id is None or message.sender_id == sender_id)
        ]
        # Like Telethon: SearchGlobalRequest has no add_offset, so global search ignores it.
        if entity is not None:
            selected = selected[add_offset:]
        for message in selected if limit is None else selected[:limit]:
            self.yielded += 1
            yield message

    async def __call__(self, request):
        if isinstance(request, GetCommonChatsRequest):
            self.common_chats_max_ids.append(request.max_id)
            matching = [chat for chat in self.common_chats if not request.max_id or chat.id < request.max_id]
            return SimpleNamespace(chats=matching[: request.limit])
        return self.contacts_result

    async def download_profile_photo(self, entity, file=None, *, download_big=True):
        self.profile_photo_calls.append((entity, file, download_big))
        return self.profile_photos.get(entity.id)

    async def iter_download(self, media):
        payload = getattr(media, "payload", b"")
        yield payload[: max(1, len(payload) // 2)]
        yield payload[max(1, len(payload) // 2) :]


@pytest.fixture
def fake_client():
    return FakeClient()


@pytest.fixture
def gateway(settings, fake_client):
    service = TelegramGateway(settings, client_factory=lambda *args, **kwargs: fake_client)
    service._client = fake_client
    service._started = True
    return service


@pytest.mark.asyncio
async def test_start_requires_authorized_session(settings):
    fake_client = FakeClient()
    fake_client.authorized = False
    gateway = TelegramGateway(settings, client_factory=lambda *args, **kwargs: fake_client)

    with pytest.raises(AuthenticationRequiredError):
        await gateway.start()


@pytest.mark.asyncio
async def test_list_contacts_is_paginated(gateway, fake_client):
    fake_client.contacts_result = FakeContactsResult([make_user(1), make_user(2), make_user(3)])

    contacts, meta = await gateway.list_contacts(page=1, page_size=2)

    assert [contact.id for contact in contacts] == ["1", "2"]
    assert meta.total == 3


@pytest.mark.asyncio
async def test_list_chats_returns_page(gateway, fake_client):
    fake_client.dialogs = [
        make_dialog(make_chat(10, title="One")),
        make_dialog(make_chat(11, title="Two")),
        make_dialog(make_chat(12, title="Three")),
    ]

    chats, meta = await gateway.list_chats(page=2, page_size=1)

    assert [chat.id for chat in chats] == ["11"]
    assert meta.page == 2


@pytest.mark.asyncio
async def test_health_status_and_get_me(gateway):
    healthy = gateway.healthy()
    me = await gateway.get_me()

    assert healthy is False
    assert me.display_name == "Owner User"


@pytest.mark.asyncio
async def test_get_chat(gateway, fake_client):
    entity = make_chat(200, title="Engineering")
    fake_client.input_entities.append((200, entity))

    chat = await gateway.get_chat("200")

    assert chat.id == "200"
    assert chat.title == "Engineering"


@pytest.mark.asyncio
async def test_resolve_uses_cache_after_first_lookup(gateway, fake_client):
    entity = make_chat(200, title="Engineering")
    fake_client.entities["@engineering"] = entity

    first = await gateway.resolve("@engineering")
    second = await gateway.resolve("@engineering")

    assert first.peer.id == "200"
    assert second.peer.id == "200"
    assert fake_client.remote_lookups == ["@engineering"]
    assert fake_client.get_input_entity_calls == 0
    assert fake_client.full_entity_lookups == []


@pytest.mark.asyncio
async def test_resolve_of_session_cached_user_reports_name_username_and_user_type(gateway, fake_client):
    cached = types.InputPeerUser(user_id=278851442, access_hash=7)
    fake_client.input_entities.append(("@norbusha", cached))
    fake_client.full_entities[278851442] = types.User(
        id=278851442, access_hash=7, first_name="Norbert", last_name="Fedaka", username="Norbusha"
    )

    result = await gateway.resolve("@norbusha")

    assert result.peer.model_dump() == {
        "id": "278851442",
        "display_name": "Norbert Fedaka",
        "username": "Norbusha",
        "type": "user",
    }
    assert fake_client.full_entity_lookups == [cached]


@pytest.mark.asyncio
async def test_get_chat_of_session_cached_supergroup_reports_title_and_supergroup_type(gateway, fake_client):
    cached = types.InputPeerChannel(channel_id=1625820829, access_hash=9)
    fake_client.input_entities.append((types.PeerChannel(1625820829), cached))
    fake_client.full_entities[-1001625820829] = types.Channel(
        id=1625820829,
        title="Builders",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2024, 1, 1, tzinfo=UTC),
        megagroup=True,
        access_hash=9,
        participants_count=42,
        forum=True,
    )

    chat = await gateway.get_chat("-1001625820829")
    assert chat.forum

    assert (chat.id, chat.title, chat.type, chat.participant_count) == ("-1001625820829", "Builders", "supergroup", 42)


@pytest.mark.asyncio
async def test_resolve_marked_channel_id_uses_peer_channel_candidate(gateway, fake_client):
    entity = make_chat(3158415185, title="Channelish")
    fake_client.input_entities.append((types.PeerChannel(3158415185), entity))

    resolved = await gateway.get_chat("-1003158415185")

    assert resolved.title == "Channelish"
    assert (fake_client.session_lookups, fake_client.get_input_entity_calls) == (1, 0)


@pytest.mark.asyncio
async def test_resolve_negative_raw_channel_id_falls_back_to_channel_candidate(gateway, fake_client):
    entity = make_chat(3158415185, title="Channelish")
    fake_client.input_entities.append((types.PeerChannel(3158415185), entity))

    messages, _ = await gateway.list_messages(chat_ref="-3158415185", page=1, page_size=1)

    assert messages == []
    assert (fake_client.session_lookups, fake_client.get_input_entity_calls) == (1, 0)


@pytest.mark.asyncio
async def test_list_messages_is_paginated(gateway, fake_client):
    entity = make_chat(200)
    fake_client.input_entities.append((200, entity))
    fake_client.history_messages = [make_message(1), make_message(2), make_message(3)]

    messages, meta = await gateway.list_messages(chat_ref="200", page=1, page_size=2)

    assert [message.id for message in messages] == ["1", "2"]
    assert meta.page == 1


@pytest.mark.asyncio
async def test_get_message_context_returns_before_and_after(gateway, fake_client):
    entity = make_chat(200)
    fake_client.input_entities.append((200, entity))
    target = make_message(10)
    fake_client.messages_by_id[10] = target
    fake_client.range_messages = [make_message(9), make_message(11)]

    context = await gateway.get_message_context(chat_ref="200", message_id=10, context_size=1)

    assert context.message.id == "10"
    assert len(context.before) == 1
    assert len(context.after) == 1


@pytest.mark.asyncio
async def test_search_messages_returns_results(gateway, fake_client):
    fake_client.search_messages = [make_message(7), make_message(8)]

    messages, meta = await gateway.search_messages(query="hello", chat_ref=None, page=1, page_size=1)

    assert [message.id for message in messages] == ["7"]
    assert meta.page_size == 1


AUTHOR = types.InputPeerUser(user_id=300, access_hash=1)


def dated_message(message_id: int, *, day: int, sender_id: int):
    message = make_message(message_id, sender_id=sender_id)
    message.date = datetime(2026, 5, day, tzinfo=UTC)
    return message


@pytest.mark.asyncio
async def test_group_sender_filter_runs_server_side_and_pages_by_cursor_until_since(gateway, fake_client):
    fake_client.input_entities.extend([(200, make_chat(200)), (300, AUTHOR)])
    fake_client.history_messages = [
        dated_message(9, day=9, sender_id=300),
        dated_message(8, day=8, sender_id=400),
        dated_message(7, day=7, sender_id=300),
        dated_message(6, day=6, sender_id=300),
        dated_message(5, day=1, sender_id=300),
    ]
    filters = MessageFilter(from_user="300", since=datetime(2026, 5, 5))

    first, first_meta = await gateway.list_messages(chat_ref="200", page=1, page_size=2, filters=filters)
    second, second_meta = await gateway.list_messages(
        chat_ref="200",
        page=1,
        page_size=2,
        filters=MessageFilter(from_user="300", since=datetime(2026, 5, 5), before_id=first_meta.next_before_id),
    )

    assert [message.id for message in first] == ["9", "7"]
    assert first_meta.next_before_id == 7
    assert [message.id for message in second] == ["6"]
    assert second_meta.next_before_id is None
    assert fake_client.iter_calls[0]["from_user"] is AUTHOR
    assert fake_client.iter_calls[1]["offset_id"] == 7


@pytest.mark.asyncio
async def test_private_sender_filter_stops_at_since_instead_of_scanning_older_history(gateway, fake_client):
    fake_client.input_entities.append((300, AUTHOR))
    fake_client.history_messages = [
        dated_message(5, day=20, sender_id=1),
        dated_message(4, day=19, sender_id=300),
        dated_message(3, day=2, sender_id=1),
        dated_message(2, day=1, sender_id=1),
        dated_message(1, day=1, sender_id=1),
    ]

    messages, meta = await gateway.list_messages(
        chat_ref="300",
        page=1,
        page_size=10,
        filters=MessageFilter(from_user="300", since=datetime(2026, 5, 10, tzinfo=UTC)),
    )

    assert [message.id for message in messages] == ["4"]
    assert meta.total == 1
    assert fake_client.iter_calls[0]["from_user"] is None
    assert fake_client.yielded == 3


@pytest.mark.asyncio
async def test_search_passes_query_and_until_bound_to_telegram(gateway, fake_client):
    fake_client.input_entities.append((200, make_chat(200)))
    fake_client.search_messages = [dated_message(3, day=3, sender_id=300)]
    until = datetime(2026, 5, 4, tzinfo=UTC)

    messages, _meta = await gateway.search_messages(
        query="plans", chat_ref="200", page=1, page_size=5, filters=MessageFilter(until=until)
    )

    assert [message.id for message in messages] == ["3"]
    assert fake_client.iter_calls[0]["search"] == "plans"
    assert fake_client.iter_calls[0]["offset_date"] == until


@pytest.mark.asyncio
async def test_include_raw_false_omits_message_and_forward_raw_payloads(gateway, fake_client):
    fake_client.input_entities.append((200, make_chat(200)))
    fake_client.history_messages = [make_message(1, fwd_from=make_forward_header(from_name="Origin"))]

    messages, _ = await gateway.list_messages(chat_ref="200", page=1, page_size=5, include_raw=False)

    assert messages[0].telegram_raw == {}
    assert messages[0].forward_info is not None
    assert messages[0].forward_info.telegram_raw == {}


@pytest.mark.asyncio
async def test_filtered_queries_reject_offset_pages_and_cross_chat_sender_search(gateway, fake_client):
    fake_client.input_entities.append((200, make_chat(200)))

    with pytest.raises(BadRequestError, match="page must be 1"):
        await gateway.list_messages(chat_ref="200", page=2, page_size=5, filters=MessageFilter(from_user="300"))
    with pytest.raises(BadRequestError, match="require chat_id"):
        await gateway.search_messages(query=None, chat_ref=None, page=1, page_size=5, filters=MessageFilter("300"))
    with pytest.raises(BadRequestError, match="query or from_user"):
        await gateway.search_messages(query="  ", chat_ref="200", page=1, page_size=5)
    with pytest.raises(BadRequestError, match="since must be earlier"):
        MessageFilter(since=datetime(2026, 5, 2), until=datetime(2026, 5, 1))


@pytest.mark.asyncio
async def test_common_chats_follow_max_id_batches(gateway, fake_client, monkeypatch):
    monkeypatch.setattr(gateway_module, "_COMMON_CHATS_BATCH", 2)
    fake_client.input_entities.append((300, AUTHOR))
    fake_client.common_chats = [make_chat(30, title="A"), make_chat(20, title="B"), make_chat(10, title="C")]

    chats, meta = await gateway.list_common_chats(user_ref="300", page=1, page_size=25)

    assert [chat.title for chat in chats] == ["A", "B", "C"]
    assert meta.total == 3
    assert fake_client.common_chats_max_ids == [0, 20]


@pytest.mark.asyncio
async def test_common_chats_reject_non_user_reference(gateway, fake_client):
    fake_client.input_entities.append((500, types.InputPeerChannel(channel_id=500, access_hash=1)))

    with pytest.raises(BadRequestError, match="must reference a user"):
        await gateway.list_common_chats(user_ref="500", page=1, page_size=25)


@pytest.mark.asyncio
async def test_get_message_media_handles_album(gateway, fake_client):
    entity = make_chat(200)
    fake_client.input_entities.append((200, entity))
    media1, file1 = make_media(payload=b"one", file_name="image.jpg")
    media2, file2 = make_media(payload=b"two", kind="video", file_name="clip.mp4", mime_type="video/mp4", ext=".mp4")
    anchor = make_message(10, media=media1, file=file1, grouped_id=77)
    sibling = make_message(11, media=media2, file=file2, grouped_id=77)
    fake_client.messages_by_id[10] = anchor
    fake_client.range_messages = [anchor, sibling]

    items, meta = await gateway.get_message_media(chat_ref="200", message_id=10, include_album=True)

    assert [item.message_id for item in items] == ["10", "11"]
    assert meta.include_album is True


@pytest.mark.asyncio
async def test_bundle_message_media_creates_zip(gateway, fake_client):
    import io
    import zipfile

    entity = make_chat(200)
    fake_client.input_entities.append((200, entity))
    media, file = make_media(payload=b"zip-payload", file_name="photo.jpg")
    message = make_message(10, media=media, file=file)
    fake_client.messages_by_id[10] = message

    bundle = await gateway.bundle_message_media(chat_ref="200", message_id=10, include_album=False)

    assert bundle.file_name.endswith(".zip")
    payload = b"".join([chunk async for chunk in bundle.chunks()])
    assert bundle.size_bytes == len(payload)
    archive = zipfile.ZipFile(io.BytesIO(payload))
    assert archive.namelist() == ["manifest.json", "photo.jpg"]
    assert archive.getinfo("photo.jpg").compress_type == zipfile.ZIP_STORED
    assert archive.read("photo.jpg") == b"zip-payload"
    [entry] = json.loads(archive.read("manifest.json"))
    assert entry["archive_name"] == "photo.jpg"


@pytest.mark.asyncio
async def test_stream_message_media_returns_bytes(gateway, fake_client):
    entity = make_chat(200)
    fake_client.input_entities.append((200, entity))
    media, file = make_media(payload=b"payload", file_name="photo.jpg")
    message = make_message(10, media=media, file=file)
    fake_client.messages_by_id[10] = message

    stream = await gateway.stream_message_media(chat_ref="200", message_id=10, media_id="10:0")
    payload = b""
    async for chunk in stream.chunks:
        payload += chunk

    assert stream.file_name == "photo.jpg"
    assert payload == b"payload"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["photo", "document", "both"])
async def test_webpage_media_download_and_bundle_use_embedded_file(gateway, fake_client, monkeypatch, kind):
    import io
    import zipfile

    entity = make_chat(200)
    fake_client.input_entities.append((200, entity))
    photo = types.Photo(
        id=1,
        access_hash=2,
        file_reference=b"ref",
        date=datetime(2024, 1, 1, tzinfo=UTC),
        sizes=[types.PhotoSize(type="x", w=10, h=10, size=7)],
        dc_id=2,
    )
    document = types.Document(
        id=1,
        access_hash=2,
        file_reference=b"ref",
        date=datetime(2024, 1, 1, tzinfo=UTC),
        mime_type="video/mp4",
        size=7,
        dc_id=2,
        attributes=[],
    )
    embedded = document if kind == "document" else photo
    message = types.Message(
        id=10,
        peer_id=types.PeerChannel(200),
        message="https://example.com",
        date=datetime(2024, 1, 1, tzinfo=UTC),
        media=types.MessageMediaWebPage(
            webpage=types.WebPage(
                id=1,
                url="https://example.com",
                display_url="example.com",
                hash=0,
                photo=photo if kind != "document" else None,
                document=document if kind != "photo" else None,
            )
        ),
    )
    fake_client.messages_by_id[10] = message

    async def download(media):
        assert media is embedded
        # Exercise Telethon's real cast, which rejects the enclosing MessageMediaWebPage.
        assert utils._get_file_info(media).location
        yield b"preview"

    monkeypatch.setattr(fake_client, "iter_download", download)
    items, _ = await gateway.get_message_media(chat_ref="200", message_id=10, include_album=False)
    assert len(items) == 1
    stream = await gateway.stream_message_media(chat_ref="200", message_id=10, media_id=items[0].media_id)
    assert b"".join([chunk async for chunk in stream.chunks]) == b"preview"
    bundle = await gateway.bundle_message_media(chat_ref="200", message_id=10, include_album=False)
    payload = b"".join([chunk async for chunk in bundle.chunks()])
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        assert archive.read(stream.file_name) == b"preview"


@pytest.mark.asyncio
async def test_forwarded_message_with_media_streams_normally(gateway, fake_client):
    entity = make_chat(200)
    fake_client.input_entities.append((200, entity))
    media, file = make_media(payload=b"forwarded-payload", file_name="forwarded.jpg")
    forward_header = make_forward_header(from_peer=types.PeerChannel(777), channel_post=11)
    message = make_message(10, media=media, file=file, fwd_from=forward_header)
    fake_client.messages_by_id[10] = message

    detail = await gateway.get_message(chat_ref="200", message_id=10)
    stream = await gateway.stream_message_media(chat_ref="200", message_id=10, media_id="10:0")
    payload = b""
    async for chunk in stream.chunks:
        payload += chunk

    assert detail.is_forwarded is True
    assert detail.forward_info is not None
    assert detail.forward_info.from_peer is not None
    assert detail.forward_info.from_peer.type == "channel"
    assert payload == b"forwarded-payload"


@pytest.mark.asyncio
async def test_get_message_raises_when_missing(gateway, fake_client):
    entity = make_chat(200)
    fake_client.input_entities.append((200, entity))

    with pytest.raises(ResourceNotFoundError):
        await gateway.get_message(chat_ref="200", message_id=999)


@pytest.mark.asyncio
async def test_invalid_page_size_raises(gateway):
    with pytest.raises(BadRequestError):
        await gateway.list_contacts(page=1, page_size=0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        rpc_errors.FloodWaitError(request=None, capture=9),
        rpc_errors.FloodPremiumWaitError(request=None, capture=9),
        rpc_errors.SlowModeWaitError(request=None, capture=9),
    ],
)
async def test_call_translates_every_timed_flood_error_to_retry_after(gateway, error):
    async def broken():
        raise error

    with pytest.raises(TelegramFloodWaitError) as raised:
        await gateway._call(broken())

    assert raised.value.status_code == 429
    assert raised.value.headers == {"Retry-After": "9"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [rpc_errors.FrozenMethodInvalidError(request=None), rpc_errors.FrozenParticipantMissingError(request=None)],
)
async def test_call_reports_frozen_account_distinctly(gateway, error):
    async def broken():
        raise error

    with pytest.raises(TelegramAccountFrozenError) as raised:
        await gateway._call(broken())

    assert raised.value.status_code == 403


@pytest.mark.asyncio
async def test_unknown_username_without_remote_permission_never_reaches_telegram(gateway, fake_client):
    with pytest.raises(ResourceNotFoundError):
        await gateway.list_messages(chat_ref="@stranger", page=1, page_size=5)

    assert fake_client.remote_lookups == []
    assert fake_client.get_input_entity_calls == 0


@pytest.mark.asyncio
async def test_missing_username_is_resolved_once_then_negatively_cached(gateway, fake_client):
    for _ in range(3):
        with pytest.raises(ResourceNotFoundError):
            await gateway.resolve("@ghost")

    assert fake_client.remote_lookups == ["@ghost"]
    assert fake_client.get_input_entity_calls == 0


@pytest.mark.asyncio
async def test_negative_resolve_cache_expires_is_bounded_and_can_be_disabled(settings, fake_client, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(pacing_module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(gateway_module, "_UNRESOLVABLE_CACHE_LIMIT", 2)
    gateway = TelegramGateway(settings, client_factory=lambda *args, **kwargs: fake_client)
    gateway._client = fake_client
    gateway._started = True

    for name in ("@ghost", "@ghost", "@other", "@third"):
        with pytest.raises(ResourceNotFoundError):
            await gateway.resolve(name)
    assert fake_client.remote_lookups == ["@ghost", "@other", "@third"]
    assert len(gateway._unresolvable) == 2

    clock[0] += settings.telegram_resolve_negative_ttl + 1
    with pytest.raises(ResourceNotFoundError):
        await gateway.resolve("@third")
    assert fake_client.remote_lookups[-1] == "@third"

    uncached = settings.model_copy(update={"telegram_resolve_negative_ttl": 0})
    gateway = TelegramGateway(uncached, client_factory=lambda *args, **kwargs: fake_client)
    gateway._client = fake_client
    gateway._started = True
    fake_client.remote_lookups.clear()
    for _ in range(2):
        with pytest.raises(ResourceNotFoundError):
            await gateway.resolve("@ghost")
    assert fake_client.remote_lookups == ["@ghost", "@ghost"]


@pytest.mark.asyncio
async def test_concurrent_resolves_of_one_username_hit_telegram_once(gateway, fake_client):
    fake_client.entities["@busy"] = make_chat(300, title="Busy")

    results = await asyncio.gather(*(gateway.resolve("@busy") for _ in range(4)))

    assert {result.peer.id for result in results} == {"300"}
    assert fake_client.remote_lookups == ["@busy"]


@pytest.mark.asyncio
async def test_username_resolve_budget_rejects_locally_with_retry_after(settings, fake_client):
    limited = settings.model_copy(update={"telegram_resolve_limit": 2, "telegram_resolve_window": 600})
    gateway = TelegramGateway(limited, client_factory=lambda *args, **kwargs: fake_client)
    gateway._client = fake_client
    gateway._started = True
    for index in range(3):
        fake_client.entities[f"@name{index}"] = make_chat(400 + index)

    await gateway.resolve("@name0")
    await gateway.resolve("@name1")
    with pytest.raises(LocalRateLimitError) as raised:
        await gateway.resolve("@name2")

    assert raised.value.status_code == 429
    assert 1 <= int(raised.value.headers["Retry-After"]) <= 600
    assert fake_client.remote_lookups == ["@name0", "@name1"]


@pytest.mark.asyncio
async def test_unknown_numeric_reference_is_not_found(gateway):
    with pytest.raises(ResourceNotFoundError):
        await gateway.get_chat("987654")


def test_sliding_window_budget_expires_old_events(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(pacing_module.time, "monotonic", lambda: clock[0])
    budget = pacing_module.SlidingWindowBudget(limit=2, window=10)

    assert (budget.reserve(), budget.reserve()) == (0, 0)
    clock[0] = 104.0
    assert budget.reserve() == 6
    clock[0] = 110.0
    assert budget.reserve() == 0


@pytest.mark.asyncio
async def test_request_pacer_bounds_concurrency_and_spaces_starts():
    pacer = pacing_module.RequestPacer(max_in_flight=1, min_interval=0.02)
    active = 0
    peak = 0
    starts: list[float] = []

    async def operation():
        nonlocal active, peak
        async with pacer.slot():
            starts.append(time.monotonic())
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0)
            active -= 1

    await asyncio.gather(*(operation() for _ in range(3)))

    assert peak == 1
    assert all(later - earlier >= 0.015 for earlier, later in itertools.pairwise(starts))


@pytest.mark.asyncio
async def test_media_streams_share_the_download_concurrency_limit(settings, fake_client):
    limited = settings.model_copy(update={"telegram_download_concurrency": 1})
    gateway = TelegramGateway(limited, client_factory=lambda *args, **kwargs: fake_client)
    gateway._client = fake_client
    gateway._started = True
    fake_client.input_entities.append((200, make_chat(200)))
    media, file = make_media(payload=b"payload", file_name="photo.jpg")
    fake_client.messages_by_id[10] = make_message(10, media=media, file=file)

    # The permit is taken before headers are sent (the first chunk is prefetched), so a second
    # download waits for it instead of starting a response it cannot serve yet.
    first = await gateway.stream_message_media(chat_ref="200", message_id=10, media_id="10:0")
    waiting = asyncio.create_task(gateway.stream_message_media(chat_ref="200", message_id=10, media_id="10:0"))
    await asyncio.sleep(0.01)
    assert not waiting.done()
    assert await anext(first.chunks) == b"pay"

    await first.chunks.aclose()
    second = await asyncio.wait_for(waiting, timeout=1)
    assert await anext(second.chunks) == b"pay"
    await second.chunks.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "content_type", "extension"),
    [
        (b"\xff\xd8\xff\xe0jpeg", "image/jpeg", "jpg"),
        (b"\x89PNG\r\n\x1a\npng", "image/png", "png"),
        (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "image/webp", "webp"),
        (b"unknown", "application/octet-stream", "bin"),
    ],
)
async def test_download_chat_photo_returns_small_photo_bytes(gateway, fake_client, payload, content_type, extension):
    entity = make_chat(200)
    fake_client.input_entities.append((200, entity))
    fake_client.profile_photos[200] = payload

    photo = await gateway.download_chat_photo("200")

    assert photo.content == payload
    assert photo.content_type == content_type
    assert photo.file_name == f"chat-200-photo.{extension}"
    assert photo.provider == "telethon"
    assert fake_client.profile_photo_calls == [(entity, bytes, False)]


@pytest.mark.asyncio
async def test_download_chat_photo_fetches_full_entity_for_session_cached_peer(gateway, fake_client):
    channel_id = 1625820829
    input_peer = types.InputPeerChannel(channel_id=channel_id, access_hash=7)
    channel = make_chat(channel_id)
    fake_client.input_entities.append((types.PeerChannel(channel_id), input_peer))
    fake_client.full_entities[utils.get_peer_id(input_peer)] = channel
    fake_client.profile_photos[channel_id] = b"\xff\xd8\xffphoto"

    photo = await gateway.download_chat_photo(f"-100{channel_id}")

    assert fake_client.profile_photo_calls[0][0] is channel
    assert photo.file_name == f"chat--100{channel_id}-photo.jpg"  # The marked id, as /resolve returns it.


@pytest.mark.asyncio
async def test_download_chat_photo_without_photo_is_not_found(gateway, fake_client):
    fake_client.input_entities.append((200, make_chat(200)))

    with pytest.raises(ResourceNotFoundError, match="has no profile photo"):
        await gateway.download_chat_photo("200")


def channel_message(message_id: int, channel_id: int, *, sender_id: int = 100):
    message = make_message(message_id, sender_id=sender_id)
    message.peer_id = types.PeerChannel(channel_id)
    return message


@pytest.mark.asyncio
async def test_channel_messages_report_the_marked_chat_id(gateway, fake_client):
    channel = types.InputPeerChannel(channel_id=1234567890, access_hash=5)
    fake_client.input_entities.append((types.PeerChannel(1234567890), channel))
    fake_client.history_messages = [make_message(7)]

    messages, _ = await gateway.list_messages(chat_ref="-1001234567890", page=1, page_size=5)

    assert messages[0].chat_id == "-1001234567890"
    # The bare id is not cached, so a user with the same digits cannot be shadowed by the channel.
    assert "1234567890" not in gateway._entity_cache


def test_positive_ids_never_become_phantom_basic_groups(gateway):
    candidates = gateway._lookup_candidates("987654")
    assert not any(isinstance(candidate, types.PeerChat) for candidate in candidates)
    assert candidates[0] == types.PeerUser(987654)


@pytest.mark.asyncio
async def test_global_search_pages_locally_and_reports_each_hits_chat(gateway, fake_client):
    fake_client.search_messages = [channel_message(index, 1000 + index) for index in range(10, 4, -1)]

    first, first_meta = await gateway.search_messages(query="x", chat_ref=None, page=1, page_size=2)
    second, _ = await gateway.search_messages(query="x", chat_ref=None, page=2, page_size=2)

    assert [message.id for message in first] == ["10", "9"]
    assert [message.id for message in second] == ["8", "7"]
    assert [message.chat_id for message in second] == ["-1000000001008", "-1000000001007"]
    assert first_meta.next_before_id is None
    assert fake_client.iter_calls[1]["limit"] == 5
    with pytest.raises(BadRequestError, match="at most 1000"):
        await gateway.search_messages(query="x", chat_ref=None, page=11, page_size=100)


@pytest.mark.asyncio
async def test_global_search_with_dates_can_page(gateway, fake_client):
    fake_client.search_messages = [dated_message(index, day=index, sender_id=1) for index in range(9, 0, -1)]
    for message in fake_client.search_messages:
        message.peer_id = types.PeerUser(1)

    messages, _ = await gateway.search_messages(
        query="x", chat_ref=None, page=2, page_size=2, filters=MessageFilter(since=datetime(2026, 5, 4, tzinfo=UTC))
    )

    assert [message.id for message in messages] == ["7", "6"]


@pytest.mark.asyncio
async def test_until_is_exclusive_even_when_telegram_returns_the_boundary(gateway, fake_client):
    fake_client.input_entities.append((200, make_chat(200)))
    boundary = dated_message(5, day=5, sender_id=1)
    fake_client.history_messages = [boundary, dated_message(4, day=4, sender_id=1)]
    until = datetime(2026, 5, 6, tzinfo=UTC)
    boundary.date = until  # Telegram's offset_date boundary is not guaranteed to be exclusive.

    messages, _ = await gateway.list_messages(
        chat_ref="200", page=1, page_size=5, filters=MessageFilter(until=until + timedelta(seconds=1))
    )
    assert [message.id for message in messages] == ["5", "4"]
    messages, _ = await gateway.list_messages(chat_ref="200", page=1, page_size=5, filters=MessageFilter(until=until))
    assert [message.id for message in messages] == ["4"]


@pytest.mark.asyncio
async def test_private_sender_filter_scans_a_bounded_window_and_returns_a_cursor(gateway, fake_client, monkeypatch):
    monkeypatch.setattr(gateway_module, "_LOCAL_FILTER_SCAN_LIMIT", 3)
    fake_client.input_entities.append((300, AUTHOR))
    fake_client.history_messages = [dated_message(index, day=index, sender_id=1) for index in range(9, 0, -1)]
    fake_client.history_messages[-1].sender_id = 300

    messages, meta = await gateway.list_messages(
        chat_ref="300", page=1, page_size=5, filters=MessageFilter(from_user="300")
    )

    assert messages == []
    assert meta.next_before_id == 7  # The last scanned message: continue with before_id.
    assert fake_client.yielded == 3


@pytest.mark.asyncio
async def test_from_user_me_filters_a_private_chat_by_the_owner(gateway, fake_client):
    fake_client.input_entities.append((300, AUTHOR))
    fake_client.history_messages = [
        dated_message(3, day=3, sender_id=300),
        dated_message(2, day=2, sender_id=1),
    ]

    messages, _ = await gateway.list_messages(
        chat_ref="300", page=1, page_size=5, filters=MessageFilter(from_user="me")
    )

    assert [message.id for message in messages] == ["2"]


def geo_message(message_id: int):
    return types.Message(
        id=message_id,
        peer_id=types.PeerChannel(200),
        message="here",
        date=datetime(2024, 1, 1, tzinfo=UTC),
        media=types.MessageMediaGeo(geo=types.GeoPoint(long=1.0, lat=2.0, access_hash=3)),
    )


@pytest.mark.asyncio
async def test_non_file_media_is_not_advertised_or_bundled(gateway, fake_client):
    fake_client.input_entities.append((200, make_chat(200)))
    fake_client.messages_by_id[10] = geo_message(10)

    detail = await gateway.get_message(chat_ref="200", message_id=10)
    items, _ = await gateway.get_message_media(chat_ref="200", message_id=10, include_album=False)

    assert (detail.has_media, detail.media_count, items) == (False, 0, [])
    with pytest.raises(ResourceNotFoundError, match="downloadable media"):
        await gateway.bundle_message_media(chat_ref="200", message_id=10, include_album=False)


@pytest.mark.asyncio
async def test_bundle_names_are_sanitized_and_never_shadow_the_manifest(gateway, fake_client):
    import io
    import zipfile

    fake_client.input_entities.append((200, make_chat(200)))
    first, first_file = make_media(payload=b"one", file_name="../../.ssh/authorized_keys")
    second, second_file = make_media(payload=b"two", file_name="manifest.json")
    fake_client.messages_by_id[10] = make_message(10, media=first, file=first_file, grouped_id=5)
    fake_client.range_messages = [
        make_message(10, media=first, file=first_file, grouped_id=5),
        make_message(11, media=second, file=second_file, grouped_id=5),
    ]

    bundle = await gateway.bundle_message_media(chat_ref="200", message_id=10, include_album=True)
    archive = zipfile.ZipFile(io.BytesIO(b"".join([chunk async for chunk in bundle.chunks()])))

    assert archive.namelist() == ["manifest.json", "authorized_keys", "manifest-1.json"]
    manifest = json.loads(archive.read("manifest.json"))
    assert [entry["archive_name"] for entry in manifest] == ["authorized_keys", "manifest-1.json"]
    assert archive.read("manifest-1.json") == b"two"


@pytest.mark.asyncio
async def test_bundle_over_the_size_limit_is_rejected_before_downloading(settings, fake_client):
    limited = settings.model_copy(update={"telegram_bundle_max_bytes": 4})
    gateway = TelegramGateway(limited, client_factory=lambda *args, **kwargs: fake_client)
    gateway._client, gateway._started = fake_client, True
    fake_client.input_entities.append((200, make_chat(200)))
    media, file = make_media(payload=b"too-large")
    fake_client.messages_by_id[10] = make_message(10, media=media, file=file)

    with pytest.raises(BundleTooLargeError) as caught:
        await gateway.bundle_message_media(chat_ref="200", message_id=10, include_album=False)
    assert caught.value.status_code == 413


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["stream", "bundle"])
async def test_download_errors_become_http_errors_before_headers(gateway, fake_client, monkeypatch, operation):
    fake_client.input_entities.append((200, make_chat(200)))
    media, file = make_media(payload=b"payload")
    fake_client.messages_by_id[10] = make_message(10, media=media, file=file)

    async def flooded(_media):
        raise rpc_errors.FloodWaitError(request=None, capture=42)
        yield b""  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(fake_client, "iter_download", flooded)
    with pytest.raises(TelegramFloodWaitError) as caught:
        if operation == "stream":
            await gateway.stream_message_media(chat_ref="200", message_id=10, media_id="10:0")
        else:
            await gateway.bundle_message_media(chat_ref="200", message_id=10, include_album=False)
    assert caught.value.headers["Retry-After"] == "42"
    # The permit was released, so the next download is not blocked.
    assert gateway._download_limiter._value == gateway.settings.telegram_download_concurrency


@pytest.mark.asyncio
async def test_revoked_session_is_reported_as_authentication_and_remembered(gateway):
    async def revoked():
        raise rpc_errors.SessionRevokedError(request=None)

    with pytest.raises(AuthenticationRequiredError, match="revoked"):
        await gateway._call(revoked())
    assert gateway.auth_failed and not gateway.healthy()


@pytest.mark.asyncio
async def test_connection_failures_are_503_not_500(gateway):
    async def dropped():
        raise ConnectionError("reset")

    with pytest.raises(TelegramConnectionError) as caught:
        await gateway._call(dropped())
    assert caught.value.status_code == 503


@pytest.mark.asyncio
async def test_chat_detail_reads_about_and_member_count_from_the_full_channel(gateway, fake_client, monkeypatch):
    channel = types.Channel(
        id=1234567890,
        title="News",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2024, 1, 1, tzinfo=UTC),
        access_hash=5,
        broadcast=True,
    )
    fake_client.input_entities.append((types.PeerChannel(1234567890), channel))
    requests = []

    async def call(request):
        requests.append(request)
        return SimpleNamespace(full_chat=SimpleNamespace(about="Daily news", participants_count=42))

    monkeypatch.setattr(fake_client, "__call__", call, raising=False)
    monkeypatch.setattr(type(fake_client), "__call__", lambda self, request: call(request))

    chat = await gateway.get_chat("-1001234567890")

    assert (chat.about, chat.participant_count) == ("Daily news", 42)
    assert (chat.unread_count, chat.archived, chat.last_message_at) == (None, None, None)
    assert type(requests[0]).__name__ == "GetFullChannelRequest"


@pytest.mark.asyncio
async def test_chat_pages_reuse_recent_dialogs(gateway, fake_client):
    calls = []
    original = fake_client.get_dialogs

    async def counted(limit=None):
        calls.append(limit)
        return await original(limit=limit)

    fake_client.get_dialogs = counted
    fake_client.dialogs = [make_dialog(make_chat(index)) for index in range(10)]

    for page in (1, 2, 3, 1):
        await gateway.list_chats(page=page, page_size=2)

    # Fetching a whole Telegram request (100 dialogs) lets forward pages hit the cache too.
    assert calls == [100]


def test_expiring_keys_are_bounded_and_expire(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(pacing_module.time, "monotonic", lambda: clock[0])
    keys = pacing_module.ExpiringKeys(ttl=10, limit=2)
    keys.add("a")
    keys.add("b")
    keys.add("c")
    assert "a" not in keys and "b" in keys and "c" in keys and len(keys) == 2
    clock[0] = 11
    assert "b" not in keys
    disabled = pacing_module.ExpiringKeys(ttl=0, limit=2)
    disabled.add("a")
    assert "a" not in disabled


@pytest.mark.asyncio
async def test_until_boundary_messages_do_not_use_up_the_page(gateway, fake_client, monkeypatch):
    fake_client.input_entities.append((200, make_chat(200)))
    until = datetime(2026, 5, 6, tzinfo=UTC)
    boundary = [dated_message(index, day=6, sender_id=1) for index in (12, 11)]
    for message in boundary:
        message.date = until
    older = [dated_message(index, day=index, sender_id=1) for index in (5, 4, 3)]
    limits = []

    async def inclusive(entity=None, limit=None, *, offset_date=None, **kwargs):
        # Telegram can include messages dated exactly at offset_date.
        limits.append(limit)
        for message in (boundary + older)[:limit]:
            yield message

    monkeypatch.setattr(fake_client, "iter_messages", inclusive)
    messages, meta = await gateway.list_messages(
        chat_ref="200", page=1, page_size=2, filters=MessageFilter(until=until)
    )

    assert [message.id for message in messages] == ["5", "4"]
    assert meta.next_before_id == 4 and meta.total is None
    assert limits == [None]


@pytest.mark.asyncio
async def test_bundle_cap_counts_the_whole_archive(settings, fake_client):
    limited = settings.model_copy(update={"telegram_bundle_max_bytes": 64})
    gateway = TelegramGateway(limited, client_factory=lambda *args, **kwargs: fake_client)
    gateway._client, gateway._started = fake_client, True
    fake_client.input_entities.append((200, make_chat(200)))
    media, file = make_media(payload=b"x" * 10)
    fake_client.messages_by_id[10] = make_message(10, media=media, file=file)

    # The media fits, but the manifest and ZIP headers push the archive over the cap.
    with pytest.raises(BundleTooLargeError):
        await gateway.bundle_message_media(chat_ref="200", message_id=10, include_album=False)
    assert gateway._download_limiter._value == limited.telegram_download_concurrency


class ClosableDownload:
    def __init__(self, chunks):
        self._chunks = iter(chunks)
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._chunks)
        except StopIteration:
            raise StopAsyncIteration from None

    async def close(self):
        self.closed = True


@pytest.mark.asyncio
async def test_an_aborted_download_closes_telethon_iterator_and_releases_the_permit(settings, fake_client, monkeypatch):
    limited = settings.model_copy(update={"telegram_bundle_max_bytes": 1000})
    gateway = TelegramGateway(limited, client_factory=lambda *args, **kwargs: fake_client)
    gateway._client, gateway._started = fake_client, True
    fake_client.input_entities.append((200, make_chat(200)))
    media, file = make_media(payload=b"x")
    file.size = None  # Unknown size: only the streamed bytes can trip the cap.
    fake_client.messages_by_id[10] = make_message(10, media=media, file=file)
    downloads: list[ClosableDownload] = []

    def iter_download(_media):
        downloads.append(ClosableDownload([b"x" * 600, b"x" * 600, b"never"]))
        return downloads[-1]

    monkeypatch.setattr(fake_client, "iter_download", iter_download)
    with pytest.raises(BundleTooLargeError):
        await gateway.bundle_message_media(chat_ref="200", message_id=10, include_album=False)
    stream = await gateway.stream_message_media(chat_ref="200", message_id=10, media_id="10:0")
    await stream.chunks.aclose()

    assert [download.closed for download in downloads] == [True, True]
    assert gateway._download_limiter._value == limited.telegram_download_concurrency


@pytest.mark.asyncio
async def test_session_rejection_closes_update_streams_so_monitors_exit(gateway):
    async def revoked():
        raise rpc_errors.AuthKeyUnregisteredError(request=None)

    with gateway.updates.subscribe(frozenset({"1"})) as subscription:
        with pytest.raises(AuthenticationRequiredError):
            await gateway._call(revoked())
        assert subscription.closed_reason == "telegram-auth-required"
    assert gateway.auth_failed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [rpc_errors.AuthKeyDuplicatedError(request=None), rpc_errors.common.AuthKeyNotFound()]
)
async def test_lost_auth_keys_are_terminal_session_failures(gateway, error):
    async def failing():
        raise error

    with pytest.raises(AuthenticationRequiredError):
        await gateway._call(failing())
    assert gateway.auth_failed and not gateway.healthy()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["get_me", "self_peer"])
async def test_get_me_none_means_the_session_was_revoked(gateway, fake_client, monkeypatch, operation):
    async def logged_out(input_peer=False):
        return None  # Telethon swallows UnauthorizedError in get_me and returns None.

    monkeypatch.setattr(fake_client, "get_me", logged_out)
    with pytest.raises(AuthenticationRequiredError):
        if operation == "get_me":
            await gateway.get_me()
        else:
            await gateway._resolve_self()
    assert gateway.auth_failed


@pytest.mark.asyncio
async def test_unauthorized_start_is_remembered(settings):
    fake_client = FakeClient()
    fake_client.authorized = False
    gateway = TelegramGateway(settings, client_factory=lambda *args, **kwargs: fake_client)

    with pytest.raises(AuthenticationRequiredError):
        await gateway.start()
    assert gateway.auth_failed


@pytest.mark.asyncio
async def test_reconnect_fully_disconnects_and_rechecks_the_session(gateway, fake_client, monkeypatch):
    events: list[str] = []
    fake_client.connected = False

    async def disconnect():
        events.append("disconnect")

    async def connect():
        events.append("connect")

    async def call(request):
        events.append(type(request).__name__)
        raise rpc_errors.SessionRevokedError(request=None)

    monkeypatch.setattr(fake_client, "disconnect", disconnect)
    monkeypatch.setattr(fake_client, "connect", connect)
    monkeypatch.setattr(FakeClient, "__call__", lambda self, request: call(request))

    with pytest.raises(AuthenticationRequiredError):
        await gateway.reconnect()
    assert events == ["disconnect", "connect", "GetUsersRequest"]
    assert gateway.auth_failed


@pytest.mark.asyncio
@pytest.mark.parametrize("by_creation", [True, False])
async def test_topics_follow_short_batches_and_use_telegram_sort_order(gateway, fake_client, monkeypatch, by_creation):
    entity = make_chat(200, title="Engineering")
    entity.forum = True
    fake_client.input_entities.append((200, entity))
    created = datetime(2024, 1, 1, tzinfo=UTC)
    latest = created + timedelta(days=2)
    offsets = []

    async def fetch(self, request):
        offsets.append((request.offset_date, request.offset_id, request.offset_topic, request.limit))
        topic_id = len(offsets)
        topic = SimpleNamespace(
            id=topic_id,
            title=f"Topic {topic_id}",
            icon_color=42,
            closed=True,
            hidden=None,
            top_message=100 + topic_id,
            date=created,
        )
        return SimpleNamespace(
            topics=[types.ForumTopicDeleted(30), topic],
            count=3,
            order_by_create_date=by_creation,
            messages=[SimpleNamespace(id=topic.top_message, date=latest)],
        )

    monkeypatch.setattr(FakeClient, "__call__", fetch)
    topics, meta = await gateway.list_topics(chat_ref="200", page=2, page_size=2)
    assert [topic.model_dump() for topic in topics] == [
        {"id": "3", "title": "Topic 3", "icon_color": 42, "closed": True, "hidden": False}
    ]
    assert meta.total == 3
    date = created if by_creation else latest
    first, _ = await gateway.list_topics(chat_ref="200", page=1, page_size=2)
    assert [topic.id for topic in first] == ["1", "2"]
    assert offsets == [(None, 0, 0, 100), (date, 101, 1, 100), (date, 102, 2, 100)]


@pytest.mark.asyncio
async def test_topics_reject_non_forums(gateway, fake_client):
    fake_client.input_entities.append((200, make_chat(200, title="Engineering")))
    with pytest.raises(BadRequestError, match="forum"):
        await gateway.list_topics(chat_ref="200", page=1, page_size=25)


@pytest.mark.asyncio
async def test_topics_stop_on_repeated_batch_with_missing_top_message(gateway, fake_client, monkeypatch):
    entity = make_chat(200, title="Engineering")
    entity.forum = True
    fake_client.input_entities.append((200, entity))
    topic = SimpleNamespace(id=1, title="General", icon_color=42, closed=None, hidden=True, top_message=8)
    offsets = []

    async def fetch(self, request):
        offsets.append(request.offset_topic)
        assert len(offsets) <= 2
        return SimpleNamespace(
            topics=[topic], count=2, order_by_create_date=False, messages=[types.MessageEmpty(8, peer_id=None)]
        )

    monkeypatch.setattr(FakeClient, "__call__", fetch)
    with pytest.raises(TelegramProxyError, match="Incomplete topic list"):
        await gateway.list_topics(chat_ref="200", page=1, page_size=25)
    assert offsets == [0, 1]


@pytest.mark.asyncio
async def test_topics_exhausted_cursor_with_deleted_count(gateway, fake_client, monkeypatch):
    entity = make_chat(200, title="Engineering")
    entity.forum = True
    fake_client.input_entities.append((200, entity))
    topic = SimpleNamespace(id=1, title="General", icon_color=42, closed=None, hidden=False, top_message=8)
    calls = []

    async def fetch(self, request):
        calls.append(request.offset_topic)
        batch = [topic, types.ForumTopicDeleted(10)] if request.offset_topic == 0 else []
        return SimpleNamespace(topics=batch, count=2, order_by_create_date=False, messages=[])

    monkeypatch.setattr(FakeClient, "__call__", fetch)
    results = await asyncio.gather(*(gateway.list_topics(chat_ref="200", page=1, page_size=20) for _ in range(2)))
    assert calls == [0, 1]
    assert all(meta.total == 1 and data[0].title == "General" for data, meta in results)
