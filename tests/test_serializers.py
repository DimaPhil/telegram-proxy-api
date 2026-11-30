from __future__ import annotations

from types import SimpleNamespace

import pytest
from telethon.tl import types

from telegram_proxy_api.serializers import (
    build_media_descriptors,
    safe_file_name,
    safe_telegram_dict,
    serialize_chat_summary,
    serialize_contact,
    serialize_media_descriptor,
    serialize_message_detail,
    serialize_message_summary,
    serialize_peer_ref,
    unique_archive_name,
)
from tests.conftest import (
    make_chat,
    make_dialog,
    make_forward_header,
    make_media,
    make_message,
    make_user,
)


def test_serialize_chat_summary():
    message = make_message(9)
    chat = make_chat(200, title="Engineering")
    dialog = make_dialog(chat, unread_count=7, archived=True, message=message)

    result = serialize_chat_summary(dialog)

    assert result.id == "200"
    assert result.title == "Engineering"
    assert result.unread_count == 7
    assert result.archived is True


def test_serialize_contact():
    user = make_user(99, first_name="Ada", last_name="Lovelace", phone="+123")

    result = serialize_contact(user)

    assert result.id == "99"
    assert result.display_name == "Ada Lovelace"
    assert result.phone == "+123"


def test_serialize_message_detail_includes_media():
    media, file = make_media(payload=b"image-data", file_name="photo.jpg", duration=31.6)
    message = make_message(11, media=media, file=file)
    descriptors = build_media_descriptors(chat_id="200", anchor_message_id=11, messages=[message])

    result = serialize_message_detail(message, chat_id="200", media_descriptors=descriptors)

    assert result.id == "11"
    assert result.has_media is True
    assert result.media_count == 1
    assert result.media[0].file_name == "photo.jpg"
    assert result.media[0].duration_seconds == 31.6
    assert result.media[0].access_path.endswith("/media/11:0")


def test_serialize_message_summary_uses_sender():
    sender = make_user(55, first_name="Grace", last_name="Hopper")
    message = make_message(5, sender=sender)

    result = serialize_message_summary(message, chat_id="200")

    assert result.sender is not None
    assert result.sender.id == "55"
    assert result.sender.display_name == "Grace Hopper"


def test_unique_archive_name_deduplicates():
    used = {"photo.jpg"}

    assert unique_archive_name("photo.jpg", used) == "photo-1.jpg"
    assert unique_archive_name("photo.jpg", used) == "photo-2.jpg"


def test_safe_telegram_dict_sanitizes_bytes_and_nested_values():
    class RawValue:
        def to_dict(self):
            return {
                "file_reference": b"\xff\x00abc",
                "nested": {"items": [b"\x01\x02", 7]},
            }

    result = safe_telegram_dict(RawValue())

    assert result["file_reference"]["__type__"] == "bytes"
    assert result["file_reference"]["base64"] == "/wBhYmM="
    assert result["nested"]["items"][0]["base64"] == "AQI="


def test_serialize_forwarded_message_summary_exposes_forward_origin():
    forward_header = make_forward_header(
        from_peer=types.PeerChannel(777),
        channel_post=55,
        post_author="Channel Admin",
    )
    message = make_message(12, fwd_from=forward_header)

    result = serialize_message_summary(message, chat_id="200")

    assert result.is_forwarded is True
    assert result.forward_info is not None
    assert result.forward_info.from_peer is not None
    assert result.forward_info.from_peer.id == "-1000000000777"
    assert result.forward_info.from_peer.type == "channel"
    assert result.forward_info.channel_post == "55"
    assert result.forward_info.post_author == "Channel Admin"


@pytest.mark.parametrize(
    ("peer", "expected_type"),
    [
        (types.InputPeerUser(user_id=5, access_hash=1), "user"),
        (types.InputPeerSelf(), "user"),
        (types.InputPeerChat(chat_id=6), "chat"),
        (types.InputPeerChannel(channel_id=7, access_hash=1), "channel"),
    ],
)
def test_id_only_input_peer_keeps_its_kind_and_reports_no_name(peer, expected_type):
    result = serialize_peer_ref(peer)

    assert result is not None
    assert (result.type, result.display_name, result.username) == (expected_type, None, None)


def test_user_without_names_is_still_a_user():
    assert serialize_peer_ref(types.User(id=5, deleted=True)).type == "user"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("../../.ssh/authorized_keys", "authorized_keys"),
        ("C:\\Users\\x\\evil.exe", "evil.exe"),
        ("line\nbreak.txt", "line_break.txt"),
        ("..", "fallback"),
        (None, "fallback"),
        ("report.pdf", "report.pdf"),
    ],
)
def test_safe_file_name_keeps_only_a_base_name(name, expected):
    assert safe_file_name(name, "fallback") == expected


def test_photo_size_matches_the_size_that_is_downloaded():
    from datetime import UTC, datetime

    from telethon.tl import types
    from telethon.tl.custom.file import File

    photo = types.Photo(
        id=1,
        access_hash=2,
        file_reference=b"r",
        date=datetime(2024, 1, 1, tzinfo=UTC),
        sizes=[types.PhotoSize(type="y", w=100, h=100, size=900), types.PhotoSize(type="x", w=50, h=50, size=400)],
        dc_id=2,
    )
    message = SimpleNamespace(id=5, grouped_id=None, media=types.MessageMediaPhoto(photo=photo), file=File(photo))
    message.photo = photo

    descriptor = serialize_media_descriptor(chat_id="1", anchor_message_id=5, message=message)

    # Telethon reports the heaviest size (900) but downloads sizes[-1] (400).
    assert descriptor.size_bytes == 400
