"""Property-based, model-based and differential tests: invariants checked over generated inputs and operation runs."""

from __future__ import annotations

import asyncio
import base64
import json
import math
import tempfile
from collections import deque
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest
from fastapi.exceptions import RequestValidationError
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from pydantic import ValidationError
from telethon import utils
from telethon.sessions import SQLiteSession
from telethon.tl import types

from telegram_proxy_api.app import build_content_disposition, chat_id_list
from telegram_proxy_api.bot_store import BotUpdateStore
from telegram_proxy_api.config import session_file_for
from telegram_proxy_api.models import ChatLatest, UpdateMessageEvent
from telegram_proxy_api.pacing import ExpiringKeys, SlidingWindowBudget
from telegram_proxy_api.serializers import (
    safe_file_name,
    safe_telegram_dict,
    serialize_message_summary,
    unique_archive_name,
)
from telegram_proxy_api.updates import Subscription, UpdateHub, message_event

# Fixed derandomized profile: the suite stays reproducible and fast; raise max_examples locally to search harder.
settings.register_profile("repo", max_examples=150, derandomize=True, deadline=None)
settings.load_profile("repo")


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


# --- Local safety budgets -------------------------------------------------------------------------------------------


@example(limit=1, window=1, steps=[0, 0])
@given(
    limit=st.integers(1, 5),
    window=st.integers(1, 30),
    # Mostly small steps so budgets fill up, with occasional jumps past the window.
    steps=st.lists(st.one_of(st.integers(0, 2), st.integers(0, 40)), max_size=60),
)
def test_sliding_window_never_exceeds_its_budget_and_names_a_sufficient_wait(
    limit: int, window: int, steps: list[int]
) -> None:
    clock = Clock()
    budget = SlidingWindowBudget(limit, window, clock=clock)
    granted: list[float] = []
    for advance in steps:
        clock.now += advance
        wait = budget.reserve()
        in_window = [moment for moment in granted if clock.now - moment < window]
        if wait == 0:
            granted.append(clock.now)
            assert len(in_window) + 1 <= limit
        else:
            # Refused only when full, and the named wait is enough for the oldest event to leave the window.
            assert len(in_window) == limit
            assert 1 <= wait <= math.ceil(window)
            assert clock.now + wait - min(in_window) >= window
            assert wait == 1 or clock.now + wait - 1 - min(in_window) < window, (
                "the wait is the shortest sufficient one"
            )


@example(ttl=0, limit=1, operations=[("add", "a")])
@example(ttl=5, limit=2, operations=[("add", "a"), ("add", "b"), ("add", "a"), ("add", "c")])
@example(ttl=2, limit=1, operations=[("add", "a"), ("tick", 2), ("add", "b")])
@settings(max_examples=300)
@given(
    ttl=st.integers(0, 20),
    limit=st.integers(1, 4),
    operations=st.lists(
        st.one_of(
            st.tuples(st.just("add"), st.sampled_from("abcde")),
            st.tuples(st.just("discard"), st.sampled_from("abcde")),
            st.tuples(st.just("tick"), st.integers(0, 12)),
        ),
        max_size=60,
    ),
)
def test_expiring_keys_match_a_bounded_lru_with_expiry(ttl: int, limit: int, operations: list[tuple[str, Any]]) -> None:
    clock = Clock()
    keys = ExpiringKeys(ttl, limit, clock=clock)
    live: dict[str, float] = {}  # key -> expiry, oldest add first
    for operation, value in operations:
        if operation == "tick":
            clock.now += value
        elif operation == "discard":
            keys.discard(value)
            live.pop(value, None)
        elif ttl > 0:  # a zero TTL disables the cache
            keys.add(value)
            live.pop(value, None)
            if len(live) >= limit:  # make room: drop expired keys first, then the oldest live ones
                live = {key: expiry for key, expiry in live.items() if expiry > clock.now}
                while len(live) >= limit:
                    live.pop(next(iter(live)))
            live[value] = clock.now + ttl
        else:
            keys.add(value)
        assert len(keys) <= limit
        assert ttl > 0 or len(keys) == 0
        for key in "abcde":
            assert (key in keys) is (key in live and live[key] > clock.now), key
            if key in live and live[key] <= clock.now:
                del live[key]  # a lookup forgets an expired key, as the implementation does
    assert 42 not in keys


# --- Update fan-out -------------------------------------------------------------------------------------------------


def event(chat_id: str, message_id: int) -> UpdateMessageEvent:
    return UpdateMessageEvent(chat_id=chat_id, message_id=message_id, date=datetime(2026, 1, 1, tzinfo=UTC))


@given(
    limit=st.integers(1, 4),
    operations=st.lists(st.sampled_from(["offer", "next", "close"]), max_size=30),
)
def test_subscription_is_fifo_bounded_and_ends_after_overflow_or_close(limit: int, operations: list[str]) -> None:
    async def run() -> None:
        subscription = Subscription(frozenset({"1"}), limit)
        model: deque[int] = deque()
        closed = False
        sequence = 0
        for operation in operations:
            if operation == "offer":
                sequence += 1
                subscription.offer(event("1", sequence))
                if not closed:
                    if len(model) >= limit:
                        model.clear()
                        closed = True
                    else:
                        model.append(sequence)
            elif operation == "close":
                subscription.close("test")
                closed = True
            elif model:
                item = await subscription.next(0.001)
                assert item is not None and item.message_id == model.popleft()
            elif closed:
                with pytest.raises(StopAsyncIteration):
                    await subscription.next(0.001)
            else:
                async with asyncio.timeout(1):  # an idle wait must end at its own timeout, never hang
                    assert await subscription.next(0.001) is None
            assert subscription.pending == len(model) <= limit
            assert subscription.closed is closed

    asyncio.run(run())


@given(
    subscribers=st.lists(st.frozensets(st.sampled_from(["1", "2", "3"]), min_size=1), min_size=1, max_size=4),
    published=st.lists(st.sampled_from(["1", "2", "3", "4"]), max_size=12),
)
def test_hub_delivers_each_event_only_to_subscribers_of_its_chat(
    subscribers: list[frozenset[str]], published: list[str]
) -> None:
    hub = UpdateHub(queue_limit=100)
    with ExitStack() as stack:
        subscriptions = [stack.enter_context(hub.subscribe(chats)) for chats in subscribers]
        for number, chat_id in enumerate(published):
            hub.publish(event(chat_id, number))
        for subscription in subscriptions:
            expected = [number for number, chat_id in enumerate(published) if chat_id in subscription.chat_ids]
            delivered = [subscription._items[index].message_id for index in range(subscription.pending)]
            assert delivered == expected
    assert hub.subscriber_count == 0
    assert all(subscription.closed_reason == "disconnected" for subscription in subscriptions)


# --- Encrypted Bot cache against a reference model ------------------------------------------------------------------

OWNER = 4242
OTHER = 777
KEY = base64.urlsafe_b64encode(b"k" * 32).decode()
DAY = 86400
GROUP_CHAT = 3  # chats 1 and 2 are private; only private chats may be cached


@dataclass
class CacheModel:
    """The cache contract in plain dictionaries: what must be served, and every documented reason to drop it."""

    offset: int | None = None
    last_nonempty: float | None = None
    last_success: float | None = None
    active: str | None = None
    enabled: bool = False
    connections: dict[str, dict[str, Any]] = field(default_factory=dict)
    messages: dict[tuple[str, int, int], tuple[dict[str, Any], int, float]] = field(default_factory=dict)

    def connection_changed(self, connection: dict[str, Any]) -> None:
        # Telegram does not enumerate selected chats, so any new connection state drops every cached message.
        self.messages.clear()
        self.active, self.enabled = connection["id"], connection["is_enabled"]
        self.connections[connection["id"]] = connection

    def serves(self, key: tuple[str, int, int], now: float) -> dict[str, Any] | None:
        cached = self.messages.get(key)
        if cached is None or key[0] != self.active or not self.enabled or int(now) >= cached[2]:
            return None
        return cached[0]


update_spec = st.fixed_dictionaries(
    {
        "kind": st.sampled_from(["connection", "message", "edited", "deleted", "malformed"]),
        "connection": st.sampled_from(["A", "B"]),
        "owner": st.sampled_from([OWNER, OWNER, OTHER]),
        "enabled": st.sampled_from([True, True, False]),
        "chat": st.sampled_from([1, 2, GROUP_CHAT]),
        "message": st.sampled_from([1, 2]),
        "text": st.text(max_size=3),
        "step": st.integers(-2, 3),
    }
)
cache_operation = st.one_of(
    st.tuples(st.just("batch"), st.lists(update_spec, min_size=1, max_size=3)),
    st.tuples(st.just("revalidate"), update_spec),
    st.tuples(st.just("tick"), st.sampled_from([0, 60, DAY // 2, DAY, 8 * DAY])),
    st.tuples(st.just("prepare_poll"), st.sampled_from([0, 30])),
    st.tuples(st.just("poll_success"), st.none()),
    st.tuples(st.just("gap_check"), st.none()),
)


def connection_of(spec: dict[str, Any]) -> dict[str, Any]:
    return {"id": spec["connection"], "user": {"id": spec["owner"]}, "is_enabled": spec["enabled"]}


def build_update(spec: dict[str, Any], update_id: int) -> dict[str, Any]:
    if spec["kind"] == "connection":
        return {"update_id": update_id, "business_connection": connection_of(spec)}
    if spec["kind"] == "malformed":
        return {"update_id": update_id, "business_message": "not-an-object"}
    chat = {"id": spec["chat"], "type": "group" if spec["chat"] == GROUP_CHAT else "private"}
    payload: dict[str, Any] = {"business_connection_id": spec["connection"], "chat": chat}
    if spec["kind"] == "deleted":
        return {"update_id": update_id, "deleted_business_messages": {**payload, "message_ids": [spec["message"]]}}
    field_name = "business_message" if spec["kind"] == "message" else "edited_business_message"
    return {"update_id": update_id, field_name: {**payload, "message_id": spec["message"], "text": spec["text"]}}


def apply_update(model: CacheModel, spec: dict[str, Any], update: dict[str, Any], now: float) -> None:
    update_id = update["update_id"]
    if model.offset is not None and update_id < model.offset:
        return  # replays below the durable cursor never apply, so deleted messages cannot come back
    key = (spec["connection"], spec["chat"], spec["message"])
    kind = spec["kind"]
    usable = spec["connection"] == model.active and model.enabled and spec["chat"] != GROUP_CHAT
    if kind == "malformed":
        model.messages.clear()  # it may have been a deletion
    elif kind == "connection" and spec["owner"] == OWNER:
        model.connection_changed(connection_of(spec))
    elif kind == "deleted" and usable:
        model.messages.pop(key, None)
    elif kind in {"message", "edited"} and usable:
        payload = update["business_message" if kind == "message" else "edited_business_message"]
        model.messages[key] = (payload, update_id, int(now) + DAY)
    model.offset = update_id + 1
    model.last_nonempty = now


def revalidate(model: CacheModel, connection: dict[str, Any]) -> bool:
    if connection["user"]["id"] != OWNER:
        model.messages.clear()
        model.enabled = False
        return False
    unchanged = model.active == connection["id"] and model.connections.get(connection["id"]) == connection
    if not (unchanged and connection["is_enabled"]):
        model.messages.clear()
    model.active, model.enabled = connection["id"], connection["is_enabled"]
    model.connections[connection["id"]] = connection
    return bool(connection["is_enabled"])


@settings(max_examples=150, suppress_health_check=[HealthCheck.too_slow])
@given(operations=st.lists(cache_operation, max_size=25))
def test_bot_cache_matches_its_reference_model(operations: list[tuple[str, Any]]) -> None:
    clock = Clock()
    model = CacheModel()
    last_id = 0
    with tempfile.TemporaryDirectory() as directory:
        store = BotUpdateStore(Path(directory) / "cache.sqlite3", KEY, OWNER, retention_days=1, clock=clock)
        store.initialize()
        try:
            for operation, value in operations:
                if operation == "batch":
                    updates = []
                    for spec in value:
                        last_id = max(1, last_id + spec["step"])
                        updates.append((spec, build_update(spec, last_id)))
                    store.ingest_updates([update for _, update in updates])
                    for spec, update in sorted(updates, key=lambda pair: pair[1]["update_id"]):
                        apply_update(model, spec, update, clock.now)
                elif operation == "revalidate":
                    connection = connection_of(value)
                    assert store.revalidate_connection(connection) == revalidate(model, connection)
                elif operation == "tick":
                    clock.now += value
                elif operation == "prepare_poll":
                    stale = model.last_nonempty is None or clock.now + value - model.last_nonempty >= 7 * DAY
                    reset = model.offset is not None and stale
                    assert store.prepare_poll(value) == reset
                    if reset:
                        model.offset, model.last_nonempty = None, None
                        model.messages.clear()
                elif operation == "poll_success":
                    store.record_poll_success()
                    model.last_success = clock.now
                else:
                    gap = model.last_success is not None and clock.now - model.last_success >= DAY
                    assert store.clear_if_poll_gap() == gap
                    if gap:
                        model.messages.clear()

                assert store.next_update_offset() == model.offset
                for connection_id in ("A", "B"):
                    for chat in (1, 2, GROUP_CHAT):
                        for message in (1, 2):
                            key = (connection_id, chat, message)
                            assert store.get_message(*key) == model.serves(key, clock.now), key
        finally:
            store.close()


# --- HTTP edge helpers ----------------------------------------------------------------------------------------------


@given(st.text(max_size=80))
def test_content_disposition_is_a_safe_header_that_round_trips_the_name(name: str) -> None:
    header = build_content_disposition(name)

    header.encode("latin-1")  # Starlette encodes headers as latin-1
    assert "\r" not in header and "\n" not in header
    fallback = header.split('filename="', 1)[1].split('";', 1)[0]
    assert fallback and '"' not in fallback and "\\" not in fallback
    assert unquote(header.split("filename*=UTF-8''", 1)[1]) == name


@given(st.text(max_size=60), st.sampled_from(["download.bin", "photo.jpg"]))
def test_safe_file_name_never_escapes_the_target_directory(name: str, default: str) -> None:
    result = safe_file_name(name, default)

    assert "/" not in result and "\\" not in result
    assert all(ord(char) >= 32 and ord(char) != 127 for char in result)
    assert result == default or result.strip("._ ")


@given(st.lists(st.sampled_from(["a.jpg", "a.jpg", "a-1.jpg", "b", "b.tar.gz", ".hidden"]), max_size=12))
def test_archive_names_are_unique(preferred: list[str]) -> None:
    existing = {"manifest.json"}
    names = [unique_archive_name(name, existing) for name in preferred]

    assert len(set(names)) == len(names)
    assert "manifest.json" not in names


marked_id = st.one_of(st.integers(1, 10**12), st.integers(-(10**13), -1))


@given(
    ids=st.lists(marked_id, min_size=1, max_size=12),
    separators=st.lists(st.sampled_from([",", ", ", " ,", ",,"]), min_size=12, max_size=12),
)
def test_chat_id_lists_parse_deduplicated_in_first_seen_order(ids: list[int], separators: list[str]) -> None:
    raw = "".join(f"{value}{separator}" for value, separator in zip(ids, separators, strict=False))
    parsed = chat_id_list(100)(raw)

    assert parsed == list(dict.fromkeys(str(value) for value in ids))


@given(st.text(min_size=1, max_size=8).filter(lambda token: token.strip() and not token.strip().lstrip("-").isdigit()))
def test_chat_id_lists_reject_any_non_numeric_token(token: str) -> None:
    if "," in token:
        return  # a comma splits the token; its parts are checked by the other examples
    with pytest.raises(RequestValidationError):
        chat_id_list(100)(f"-1001,{token}")


json_leaf = st.one_of(st.none(), st.booleans(), st.integers(), st.text(max_size=5), st.binary(max_size=5))
json_tree = st.recursive(
    json_leaf,
    lambda children: st.one_of(
        st.lists(children, max_size=3), st.dictionaries(st.text(max_size=3), children, max_size=3)
    ),
    max_leaves=12,
)


@given(st.dictionaries(st.text(max_size=4), json_tree, max_size=4))
def test_raw_telegram_payloads_always_serialize_to_json(raw: dict[str, Any]) -> None:
    result = safe_telegram_dict(raw)

    json.dumps(result)

    def check(original: Any, sanitized: Any) -> None:
        if isinstance(original, bytes):
            assert base64.b64decode(sanitized["base64"]) == original
        elif isinstance(original, dict):
            for key, value in original.items():
                check(value, sanitized[str(key)])
        elif isinstance(original, list):
            for left, right in zip(original, sanitized, strict=True):
                check(left, right)

    check(raw, result)


# --- Differential tests against Telethon ----------------------------------------------------------------------------


@settings(max_examples=25)
@given(st.from_regex(r"[a-z][a-z0-9_]{0,12}(\.session)?", fullmatch=True))
def test_session_file_naming_matches_telethon(name: str) -> None:
    with tempfile.TemporaryDirectory() as directory:
        session = SQLiteSession(str(Path(directory) / name))
        try:
            assert str(session_file_for(Path(directory) / name)) == session.filename
        finally:
            session.close()


peer = st.one_of(
    st.builds(types.PeerUser, st.integers(1, 2**40)),
    st.builds(types.PeerChat, st.integers(1, 2**31 - 1)),
    st.builds(types.PeerChannel, st.integers(1, 2**40)),
)


moment = st.datetimes(min_value=datetime(2015, 1, 1), max_value=datetime(2035, 1, 1))


@given(
    peer=peer,
    message_id=st.integers(1, 2**31 - 1),
    date=st.one_of(moment, moment.map(lambda value: value.replace(tzinfo=UTC))),
    grouped_id=st.one_of(st.none(), st.integers(1, 2**63 - 1)),
)
def test_every_chat_id_path_returns_the_same_marked_id(
    peer: Any, message_id: int, date: datetime, grouped_id: int | None
) -> None:
    # The skill promises one marked chat id across messages, search hits and the update stream.
    message = types.Message(id=message_id, peer_id=peer, date=date, message="x", grouped_id=grouped_id)
    streamed = message_event(message)

    assert streamed is not None
    assert streamed.date == date.replace(tzinfo=UTC) and streamed.date.utcoffset() == UTC.utcoffset(None)
    assert streamed.grouped_id == (str(grouped_id) if grouped_id else None)
    assert serialize_message_summary(message, chat_id=None).grouped_id == streamed.grouped_id
    assert streamed.chat_id == serialize_message_summary(message, chat_id=None).chat_id == str(utils.get_peer_id(peer))
    assert utils.resolve_id(int(streamed.chat_id))[0] == utils.get_peer_id(peer, add_mark=False)


@given(
    member=st.booleans(),
    status=st.sampled_from(["member", "not_member", "unknown", "skipped"]),
    top=st.one_of(st.none(), st.integers(1, 10**9)),
)
def test_chat_latest_cannot_contradict_itself(member: bool, status: str, top: int | None) -> None:
    # A member chat has a newest message id; every other status has neither membership nor an id.
    consistent = (member, status, top is not None) in {(True, "member", True)} or (
        not member and status != "member" and top is None
    )
    try:
        ChatLatest(chat_id="-1001", member=member, status=status, top_message_id=top)
    except ValidationError:
        assert not consistent
    else:
        assert consistent
