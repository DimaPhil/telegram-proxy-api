from __future__ import annotations

import io
from contextlib import contextmanager
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect

from telegram_proxy_api.app import build_content_disposition, create_app
from telegram_proxy_api.config import Settings
from telegram_proxy_api.errors import CapabilityUnavailableError, ResourceNotFoundError
from telegram_proxy_api.gateway import ChatPhoto, GatewayResult, MediaBundle, MediaStream, MessageFilter
from telegram_proxy_api.models import (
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
    UpdateMessageEvent,
)
from telegram_proxy_api.responses import ClosingStreamingResponse
from telegram_proxy_api.updates import UpdateHub


async def _stream_bytes(payload: bytes):
    yield payload


class FakeTelethon:
    def __init__(self):
        self.calls: dict[str, dict[str, object]] = {}

    def health_status(self):
        return HealthStatus(status="ok", telegram_connected=True, session_file="/tmp/test.session")

    async def get_me(self):
        return ContactSummary(
            id="1",
            display_name="Owner",
            username="owner",
            phone=None,
            mutual_contact=True,
            bot=False,
            telegram_raw={
                "file_reference": {
                    "__type__": "bytes",
                    "base64": "/wBhYmM=",
                }
            },
        )

    async def list_contacts(self, *, page: int, page_size: int):
        return [await self.get_me()], ResponseMeta(page=page, page_size=page_size, total=1)

    async def resolve(self, value: str):
        return ResolveResult(
            input=value, peer=PeerRef(id="42", display_name="Resolved", username="resolved", type="user")
        )

    async def list_chats(self, *, page: int, page_size: int):
        return [
            ChatSummary(
                id="100",
                title="Engineering",
                username=None,
                type="supergroup",
                unread_count=0,
                archived=False,
                last_message_at=None,
                telegram_raw={},
            )
        ], ResponseMeta(page=page, page_size=page_size, total=1)

    async def get_chat(self, chat_id: str):
        return ChatDetail(
            id=chat_id,
            title="Engineering",
            username=None,
            type="supergroup",
            unread_count=0,
            archived=False,
            last_message_at=None,
            participant_count=3,
            about="About",
            telegram_raw={},
        )

    async def download_chat_photo(self, chat_id: str):
        if chat_id == "nophoto":
            raise ResourceNotFoundError(f"Chat {chat_id} has no profile photo.")
        return ChatPhoto(file_name=f"chat-{chat_id}-photo.jpg", content_type="image/jpeg", content=b"abc")

    async def list_topics(self, *, chat_ref: str, page: int, page_size: int):
        self.calls["list_topics"] = chat_ref
        return [ForumTopic(id="1", title="General", icon_color=42, closed=True, hidden=False)], ResponseMeta(
            page=page, page_size=page_size, total=3
        )

    async def list_common_chats(self, *, user_ref: str, page: int, page_size: int):
        self.calls["list_common_chats"] = {"user_ref": user_ref}
        chats, _ = await self.list_chats(page=page, page_size=page_size)
        return chats, ResponseMeta(page=page, page_size=page_size, total=len(chats))

    async def list_messages(
        self,
        *,
        chat_ref: str,
        page: int,
        page_size: int,
        filters: MessageFilter = MessageFilter(),
        include_raw: bool = True,
    ):
        self.calls["list_messages"] = {"filters": filters, "include_raw": include_raw}
        message = await self.get_message(chat_ref=chat_ref, message_id=10)
        return [MessageSummary(**message.model_dump(exclude={"media"}))], ResponseMeta(page=page, page_size=page_size)

    async def get_message(self, *, chat_ref: str, message_id: int):
        media = MediaItem(
            media_id=f"{message_id}:0",
            message_id=str(message_id),
            grouped_id=None,
            kind="photo",
            mime_type="image/jpeg",
            file_name="photo.jpg",
            extension=".jpg",
            size_bytes=3,
            width=10,
            height=10,
            duration_seconds=None,
            access_path=f"/chats/{chat_ref}/messages/{message_id}/media/{message_id}:0",
            telegram_raw={},
        )
        return MessageDetail(
            id=str(message_id),
            chat_id=chat_ref,
            date=None,
            edit_date=None,
            text="hello",
            sender=PeerRef(id="1", display_name="Owner", username="owner", type="user"),
            is_forwarded=True,
            forward_info={
                "date": None,
                "imported": False,
                "saved_out": False,
                "from_peer": {
                    "id": "-1000000000777",
                    "display_name": None,
                    "username": None,
                    "type": "channel",
                },
                "from_name": None,
                "channel_post": "55",
                "post_author": "Channel Admin",
                "saved_from_peer": None,
                "saved_from_message_id": None,
                "saved_from_name": None,
                "saved_date": None,
                "psa_type": None,
                "telegram_raw": {},
            },
            reply_to_message_id=None,
            grouped_id=None,
            views=1,
            forwards=0,
            has_media=True,
            media_count=1,
            media=[media],
            telegram_raw={},
        )

    async def get_message_context(self, *, chat_ref: str, message_id: int, context_size: int):
        message = await self.get_message(chat_ref=chat_ref, message_id=message_id)
        summary = MessageSummary(**message.model_dump(exclude={"media"}))
        return MessageContext(before=[summary], message=message, after=[summary])

    async def search_messages(
        self,
        *,
        query: str | None,
        chat_ref: str | None,
        page: int,
        page_size: int,
        filters: MessageFilter = MessageFilter(),
        include_raw: bool = True,
    ):
        self.calls["search_messages"] = {"query": query, "filters": filters, "include_raw": include_raw}
        message = await self.get_message(chat_ref=chat_ref or "global", message_id=10)
        return [MessageSummary(**message.model_dump(exclude={"media"}))], ResponseMeta(page=page, page_size=page_size)

    async def get_message_media(self, *, chat_ref: str, message_id: int, include_album: bool):
        message = await self.get_message(chat_ref=chat_ref, message_id=message_id)
        return message.media, ResponseMeta(include_album=include_album)

    async def stream_message_media(self, *, chat_ref: str, message_id: int, media_id: str):
        return MediaStream(file_name="фото.jpg", content_type="image/jpeg", size_bytes=3, chunks=_stream_bytes(b"abc"))

    async def bundle_message_media(self, *, chat_ref: str, message_id: int, include_album: bool):
        return MediaBundle(file_name="архив.zip", file=io.BytesIO(b"zip"), size_bytes=3)

    async def join_chat(self, chat_ref: str):
        self.calls["join_chat"] = {"chat_ref": chat_ref}
        return ChatJoinResult(chat_id=chat_ref, already_member=False, muted=True, archived=True)

    async def latest_messages(self, chat_ids: list[str]):
        self.calls["latest_messages"] = {"chat_ids": chat_ids}
        return [ChatLatest(chat_id=chat_id, member=True, status="member", top_message_id=10) for chat_id in chat_ids]


class FiniteHub(UpdateHub):
    """Replays fixed events and then ends the stream, so buffered test clients terminate."""

    def __init__(self, events: list[UpdateMessageEvent]):
        super().__init__(queue_limit=100)
        self.events = events

    @contextmanager
    def subscribe(self, chat_ids):
        with super().subscribe(chat_ids) as subscription:
            for event in self.events:
                self.publish(event)
            subscription.close("done")
            yield subscription


def update_event(chat_id: str, message_id: int) -> UpdateMessageEvent:
    return UpdateMessageEvent(chat_id=chat_id, message_id=message_id, date=datetime(2026, 1, 1, tzinfo=UTC))


class FakeGateway:
    """Adapt the fixture's raw Telethon values to the facade contract."""

    def __init__(self, hub: UpdateHub | None = None):
        self.telethon = FakeTelethon()
        self.hub = hub or FiniteHub([update_event("100", 1), update_event("200", 2)])

    def health_status(self):
        return self.telethon.health_status()

    def updates_hub(self):
        if self.hub is None:
            raise CapabilityUnavailableError("Passive updates are disabled.")
        return self.hub

    def __getattr__(self, name):
        async def call(*args, **kwargs):
            result = await getattr(self.telethon, name)(*args, **kwargs)
            if isinstance(result, (MediaStream, MediaBundle, ChatPhoto)):
                return result
            data, meta = result if isinstance(result, tuple) else (result, ResponseMeta())
            if name == "get_message_context":
                meta.context_size = kwargs["context_size"]
            meta.provider = "telethon"
            meta.fallback_used = False
            return GatewayResult(data=data, meta=meta)

        return call


def make_settings(*, auth_enabled: bool = False, bearer_token: str | None = None, **values) -> Settings:
    return Settings(
        TELEGRAM_API_ID=1,
        TELEGRAM_API_HASH="hash",
        API_AUTH_ENABLED=auth_enabled,
        API_BEARER_TOKEN=bearer_token,
        **values,
    )


def create_test_client(
    *, auth_enabled: bool = False, bearer_token: str | None = None, gateway: FakeGateway | None = None
) -> TestClient:
    settings = make_settings(auth_enabled=auth_enabled, bearer_token=bearer_token)
    app = create_app(settings=settings, gateway=gateway or FakeGateway())
    return TestClient(app)


def test_healthz():
    with create_test_client() as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json()["data"]["status"] == "ok"


def test_requires_bearer_token_when_enabled():
    with create_test_client(auth_enabled=True, bearer_token="secret") as client:
        response = client.get("/healthz")

    assert response.status_code == 401
    assert response.json()["title"] == "Unauthorized"


def test_accepts_bearer_token_when_enabled():
    with create_test_client(auth_enabled=True, bearer_token="secret") as client:
        response = client.get("/healthz", headers={"Authorization": "Bearer secret"})

    assert response.status_code == 200


def test_message_media_stream_response():
    with create_test_client() as client:
        response = client.get("/chats/100/messages/10/media/10:0")

    assert response.status_code == 200
    assert "filename*=UTF-8''%D1%84%D0%BE%D1%82%D0%BE.jpg" in response.headers["content-disposition"]
    assert response.content == b"abc"
    assert response.headers["x-telegram-provider"] == "telethon"
    assert response.headers["x-telegram-fallback"] == "false"


def test_chat_photo_returns_image_bytes_and_binary_headers():
    with create_test_client() as client:
        response = client.get("/chats/-1001234567890/photo")
        missing = client.get("/chats/nophoto/photo")

    assert response.status_code == 200
    assert response.content == b"abc"
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["content-length"] == "3"
    assert response.headers["x-telegram-provider"] == "telethon"
    assert response.headers["x-telegram-fallback"] == "false"
    assert missing.status_code == 404
    assert missing.json() == {
        "type": "https://telegram-proxy/errors/not-found",
        "title": "Resource not found",
        "status": 404,
        "detail": "Chat nophoto has no profile photo.",
    }


def test_chat_photo_openapi_declares_binary_image_and_problem_responses():
    with create_test_client() as client:
        operation = client.get("/schema/openapi.json").json()["paths"]["/chats/{chat_id}/photo"]["get"]

    assert operation["operationId"] == "chats_photo"
    content = operation["responses"]["200"]["content"]
    assert content["image/jpeg"]["schema"] == {"type": "string", "format": "binary"}
    assert "application/json" not in content
    assert operation["responses"]["404"]["content"]["application/json"]["schema"]["$ref"].endswith("/ProblemDetail")


def test_openapi_yaml_endpoint():
    with create_test_client() as client:
        response = client.get("/schema/openapi.yaml")

    assert response.status_code == 200
    assert "openapi:" in response.text


def test_messages_endpoint():
    with create_test_client() as client:
        response = client.get("/chats/100/messages")

    assert response.status_code == 200
    assert response.json()["data"][0]["id"] == "10"


def test_message_filters_reach_gateway_with_naive_times_as_utc():
    gateway = FakeGateway()
    with create_test_client(gateway=gateway) as client:
        listed = client.get(
            "/chats/100/messages",
            params={"from_user": "@author", "since": "2026-05-04T00:00:00", "before_id": 7, "include_raw": False},
        )
        searched = client.get("/messages/search", params={"chat_id": "100", "from_user": "42"})

    assert listed.status_code == 200
    assert gateway.telethon.calls["list_messages"] == {
        "filters": MessageFilter(from_user="@author", since=datetime(2026, 5, 4, tzinfo=UTC), before_id=7),
        "include_raw": False,
    }
    assert searched.status_code == 200
    assert gateway.telethon.calls["search_messages"]["query"] is None


def test_message_filters_reject_inverted_range_and_non_positive_cursor():
    with create_test_client() as client:
        inverted = client.get(
            "/chats/100/messages", params={"since": "2026-05-04T00:00:00Z", "until": "2026-05-01T00:00:00Z"}
        )
        cursor = client.get("/chats/100/messages", params={"before_id": 0})

    assert inverted.status_code == 400
    assert inverted.json()["detail"] == "since must be earlier than until"
    assert cursor.status_code == 422


def test_topics_endpoint():
    gateway = FakeGateway()
    with create_test_client(gateway=gateway) as client:
        assert client.get("/chats/100").json()["data"]["forum"] is False
        response = client.get("/chats/100/topics?page=2&page_size=1")
    assert gateway.telethon.calls["list_topics"] == "100"
    assert response.json()["data"] == [
        {"id": "1", "title": "General", "icon_color": 42, "closed": True, "hidden": False}
    ]
    meta = response.json()["meta"]
    assert (meta["page"], meta["page_size"], meta["total"], meta["provider"]) == (2, 1, 3, "telethon")


def test_common_chats_endpoint():
    gateway = FakeGateway()
    with create_test_client(gateway=gateway) as client:
        response = client.get("/users/@author/common-chats")

    assert response.status_code == 200
    assert response.json()["data"][0]["id"] == "100"
    assert gateway.telethon.calls["list_common_chats"] == {"user_ref": "@author"}


def test_additional_json_endpoints():
    with create_test_client() as client:
        me = client.get("/me")
        contacts = client.get("/contacts")
        resolve = client.get("/resolve", params={"value": "@resolved"})
        chats = client.get("/chats")
        chat = client.get("/chats/100")
        message = client.get("/chats/100/messages/10")
        context = client.get("/chats/100/messages/10/context", params={"context_size": 1})
        search = client.get("/messages/search", params={"query": "hello"})
        media_manifest = client.get("/chats/100/messages/10/media", params={"include_album": True})
        bundle = client.get("/chats/100/messages/10/media/bundle")
        openapi_json = client.get("/schema/openapi.json")

    assert me.status_code == 200
    assert me.json()["meta"]["provider"] == "telethon"
    assert me.json()["meta"]["fallback_used"] is False
    assert contacts.json()["meta"]["total"] == 1
    assert resolve.json()["data"]["peer"]["id"] == "42"
    assert chats.json()["data"][0]["id"] == "100"
    assert chat.json()["data"]["participant_count"] == 3
    assert message.json()["data"]["media"][0]["file_name"] == "photo.jpg"
    assert message.json()["data"]["is_forwarded"] is True
    assert message.json()["data"]["forward_info"]["from_peer"]["type"] == "channel"
    assert context.json()["meta"]["context_size"] == 1
    assert search.json()["data"][0]["id"] == "10"
    assert media_manifest.json()["meta"]["include_album"] is True
    assert bundle.content == b"zip"
    assert "filename*=UTF-8''%D0%B0%D1%80%D1%85%D0%B8%D0%B2.zip" in bundle.headers["content-disposition"]
    assert "paths" in openapi_json.json()


def test_me_endpoint_serializes_binary_telegram_raw():
    with create_test_client() as client:
        response = client.get("/me")

    assert response.status_code == 200
    assert response.json()["data"]["telegram_raw"]["file_reference"]["base64"] == "/wBhYmM="


def test_content_disposition_builds_ascii_fallback_and_utf8_filename():
    header = build_content_disposition('файл "1".jpg')

    assert 'attachment; filename="' in header
    assert "filename*=UTF-8''%D1%84%D0%B0%D0%B9%D0%BB%20%221%22.jpg" in header


@pytest.mark.asyncio
async def test_stream_closes_upstream_when_response_start_fails():
    class Stream:
        closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise AssertionError("No body should be requested")

        async def aclose(self):
            self.closed = True

    stream = Stream()

    async def send(_):
        raise OSError("client disconnected before headers")

    async def receive():
        return {"type": "http.disconnect"}

    response = ClosingStreamingResponse(stream)
    with pytest.raises(ClientDisconnect):
        await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
    assert stream.closed


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_builtin_docs_are_disabled_when_auth_is_enabled(path):
    with create_test_client(auth_enabled=True, bearer_token="secret") as client:
        assert client.get(path).status_code == 404
        schema = client.get("/schema/openapi.json", headers={"Authorization": "Bearer secret"})
    assert schema.status_code == 200
    assert "429" in schema.json()["paths"]["/chats/{chat_id}/messages"]["get"]["responses"]
    with create_test_client() as client:
        assert client.get(path).status_code == 200
