from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ProblemDetail(BaseModel):
    model_config = ConfigDict(extra="ignore")

    type: str = "about:blank"
    title: str
    status: int
    detail: str


class ResponseMeta(BaseModel):
    model_config = ConfigDict(extra="ignore")

    page: int | None = None
    page_size: int | None = None
    total: int | None = None
    next_before_id: int | None = None
    context_size: int | None = None
    include_album: bool | None = None
    provider: Literal["bot_api", "telethon"] | None = None
    fallback_used: bool | None = None


class ApiResponse[T](BaseModel):
    data: T
    meta: ResponseMeta = Field(default_factory=ResponseMeta)


class PeerRef(BaseModel):
    id: str
    display_name: str | None = None
    username: str | None = None
    type: str | None = None


class ForwardInfo(BaseModel):
    date: datetime | None = None
    imported: bool = False
    saved_out: bool = False
    from_peer: PeerRef | None = None
    from_name: str | None = None
    channel_post: str | None = None
    post_author: str | None = None
    saved_from_peer: PeerRef | None = None
    saved_from_message_id: str | None = None
    saved_from_name: str | None = None
    saved_date: datetime | None = None
    psa_type: str | None = None
    telegram_raw: dict[str, Any] = Field(default_factory=dict)


class ChatSummary(BaseModel):
    id: str
    title: str
    username: str | None = None
    type: str
    unread_count: int = 0
    archived: bool = False
    last_message_at: datetime | None = None
    telegram_raw: dict[str, Any] = Field(default_factory=dict)


class ChatDetail(ChatSummary):
    # Entity metadata only; dialog state is unknown here, so these are null instead of invented.
    unread_count: int | None = None  # type: ignore[assignment]
    archived: bool | None = None  # type: ignore[assignment]
    forum: bool = False
    participant_count: int | None = None
    about: str | None = None


class ForumTopic(BaseModel):
    id: str
    title: str
    icon_color: int
    closed: bool
    hidden: bool


class ContactSummary(BaseModel):
    id: str
    display_name: str
    username: str | None = None
    phone: str | None = None
    mutual_contact: bool | None = None
    bot: bool = False
    telegram_raw: dict[str, Any] = Field(default_factory=dict)


class MediaItem(BaseModel):
    media_id: str
    message_id: str
    grouped_id: str | None = None
    kind: str
    mime_type: str | None = None
    file_name: str | None = None
    extension: str | None = None
    size_bytes: int | None = None
    width: int | None = None
    height: int | None = None
    duration_seconds: float | None = None
    access_path: str
    telegram_raw: dict[str, Any] = Field(default_factory=dict)


class MessageSummary(BaseModel):
    id: str
    chat_id: str
    date: datetime | None = None
    edit_date: datetime | None = None
    text: str | None = None
    sender: PeerRef | None = None
    is_forwarded: bool = False
    forward_info: ForwardInfo | None = None
    reply_to_message_id: str | None = None
    grouped_id: str | None = None
    views: int | None = None
    forwards: int | None = None
    has_media: bool = False
    media_count: int = 0
    telegram_raw: dict[str, Any] = Field(default_factory=dict)


class MessageDetail(MessageSummary):
    media: list[MediaItem] = Field(default_factory=list)


class MessageContext(BaseModel):
    before: list[MessageSummary]
    message: MessageDetail
    after: list[MessageSummary]


class ResolveResult(BaseModel):
    input: str
    peer: PeerRef


class BotHealth(BaseModel):
    mode: Literal["off", "shadow", "primary"] = "off"
    healthy: bool = False
    poller_running: bool = False
    secretary_connection_verified: bool = False
    last_update_at: datetime | None = None
    last_error: str | None = None


class TelethonHealth(BaseModel):
    healthy: bool = False


class HealthStatus(BaseModel):
    status: str
    telegram_connected: bool = Field(description="True when the Telethon session is connected and authorized.")
    session_file: str
    primary_provider: Literal["bot_api", "telethon"] = "telethon"
    bot_api: BotHealth = Field(default_factory=BotHealth)
    telethon: TelethonHealth = Field(default_factory=TelethonHealth)


class ChatJoinResult(BaseModel):
    chat_id: str
    already_member: bool
    muted: bool
    archived: bool


class ChatLatest(BaseModel):
    chat_id: str
    member: bool = Field(description="True only when status is member.")
    status: Literal["member", "not_member", "unknown", "skipped"] = Field(
        description=(
            "member: newest id known; not_member: left, kicked or not joined; unknown: id not in the session "
            "or not a valid marked id; skipped: Telegram recently rejected this peer, retried after a cooldown."
        )
    )
    top_message_id: int | None = None

    @model_validator(mode="after")
    def member_fields_agree(self) -> Self:
        # Contract: the three membership fields describe one fact, so no response can contradict itself.
        if not self.member == (self.status == "member") == (self.top_message_id is not None):
            raise ValueError("member, status and top_message_id must agree")
        return self


class UpdateMessageEvent(BaseModel):
    """Payload of a `message` server-sent event."""

    chat_id: str
    message_id: int
    grouped_id: str | None = None
    date: datetime
