"""Runtime read-only guard: Telethon requests are checked against an exact allowlist at TelegramClient._call."""

from __future__ import annotations

import asyncio
import importlib
import inspect
import pkgutil
from typing import Any

import pytest
from telethon import TelegramClient, functions, types
from telethon.errors import FloodWaitError
from telethon.sessions import MemorySession
from telethon.tl.tlobject import TLRequest

from telegram_proxy_api import rpc_policy
from telegram_proxy_api.rpc_policy import ReadOnlyTelegramClient, ReadOnlyViolationError, check_request, join_scope

PEER = types.InputPeerChannel(1, 2)
CHANNEL = types.InputChannel(1, 2)
USER = types.InputUser(3, 4)
# Requests the gateway and Telethon's read helpers send: history, search, dialogs, entities, downloads, updates.
READS = [
    functions.messages.GetHistoryRequest(PEER, 0, None, 0, 10, 0, 0, 0),
    functions.messages.GetForumTopicsRequest(PEER, None, 0, 0, 10),
    functions.messages.SearchRequest(PEER, "q", types.InputMessagesFilterEmpty(), None, None, 0, 0, 0, 10, 0, 0, 0),
    functions.messages.SearchGlobalRequest("q", types.InputMessagesFilterEmpty(), None, None, 0, PEER, 0, 10),
    functions.messages.GetDialogsRequest(None, 0, types.InputPeerEmpty(), 100, 0),
    functions.messages.GetPeerDialogsRequest([types.InputDialogPeer(PEER)]),
    functions.messages.CheckChatInviteRequest("hash"),
    functions.contacts.ResolveUsernameRequest("name"),
    functions.channels.GetChannelsRequest([CHANNEL]),
    functions.upload.GetFileRequest(types.InputDocumentFileLocation(1, 2, b"", ""), 0, 1024),
    functions.upload.ReuploadCdnFileRequest(b"token", b"request"),
    functions.auth.ExportAuthorizationRequest(2),
    functions.updates.GetDifferenceRequest(1, None, 1, 1),
    # Telethon's update loop and cross-DC download setup send these on their own.
    functions.updates.GetStateRequest(),
    functions.updates.GetChannelDifferenceRequest(CHANNEL, types.ChannelMessagesFilterEmpty(), 1, 100),
    functions.help.GetCdnConfigRequest(),
    functions.help.GetConfigRequest(),
    functions.InvokeWithoutUpdatesRequest(functions.help.GetConfigRequest()),
]
# Get*-named requests that change state: the reason reads are allowed by exact name, not by prefix.
STATE_CHANGING_GETS = [
    functions.messages.GetMessagesViewsRequest(PEER, [1], True),  # increments view counters
    functions.messages.GetBotCallbackAnswerRequest(PEER, 1),  # presses an inline button
    functions.ephemeral.GetCallbackAnswerRequest(PEER, 1),  # presses a button
    functions.messages.GetInlineBotResultsRequest(USER, PEER, "q", ""),  # sends a query to a third-party bot
    functions.phone.GetGroupCallStreamRtmpUrlRequest(PEER, True),  # revokes a stream key
    functions.contacts.GetLocatedRequest(types.InputGeoPointEmpty(), self_expires=60),  # publishes the location
]
WRITES = [
    functions.messages.SendMessageRequest(PEER, "hi"),
    functions.messages.DeleteMessagesRequest([1]),
    functions.messages.ReadHistoryRequest(PEER, 0),
    functions.channels.LeaveChannelRequest(CHANNEL),
    functions.account.UpdateStatusRequest(offline=False),
    functions.InvokeWithLayerRequest(1, functions.messages.SendMessageRequest(PEER, "hi")),
    # Only Invoke* wrappers are unwrapped: InitConnection carries a read but is sent by Telethon's connect, not _call.
    functions.InitConnectionRequest(1, "d", "s", "a", "en", "en", "en", functions.help.GetConfigRequest()),
    functions.DestroySessionRequest(1),  # a root-level request without a namespace
]
JOIN_STEPS = [
    functions.channels.JoinChannelRequest(CHANNEL),
    functions.account.UpdateNotifySettingsRequest(types.InputNotifyPeer(PEER), types.InputPeerNotifySettings()),
    functions.folders.EditPeerFoldersRequest([types.InputFolderPeer(PEER, 1)]),
]


def name(request: TLRequest) -> str:
    return rpc_policy.request_name(request)


@pytest.mark.parametrize("request_", READS, ids=name)
def test_reads_pass(request_: TLRequest) -> None:
    check_request(request_)


@pytest.mark.parametrize("request_", [*WRITES, *STATE_CHANGING_GETS, *JOIN_STEPS], ids=name)
def test_writes_and_unscoped_join_steps_are_refused(request_: TLRequest, caplog: pytest.LogCaptureFixture) -> None:
    with pytest.raises(ReadOnlyViolationError, match="read-only except chats_join"):
        check_request(request_)
    # The maintainer guide tells you to read this field to find a wrongly refused read; wrappers log the inner request.
    inner = request_.query if name(request_).startswith("Invoke") else request_
    assert f"telethon_request_refused request={name(inner)} " in caplog.text


def test_non_requests_are_left_to_telethon() -> None:
    check_request("not a request")  # Telethon raises its own TypeError for these


@pytest.mark.parametrize("request_", JOIN_STEPS, ids=name)
async def test_join_steps_pass_only_inside_the_join_scope(request_: TLRequest) -> None:
    with join_scope():
        check_request(request_)
    with pytest.raises(ReadOnlyViolationError):
        check_request(request_)


def test_join_scope_needs_a_running_task() -> None:
    with pytest.raises(RuntimeError, match="running task"), join_scope():
        pass


async def test_join_scope_does_not_leak_into_other_tasks() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def joiner() -> None:
        with join_scope():
            started.set()
            await release.wait()

    task = asyncio.create_task(joiner())
    await started.wait()
    with pytest.raises(ReadOnlyViolationError):
        check_request(JOIN_STEPS[0])  # another task, such as Telethon's update loop, stays read-only
    release.set()
    await task


async def test_join_scope_does_not_pass_to_tasks_spawned_inside_it() -> None:
    release = asyncio.Event()

    async def spawned() -> None:
        await release.wait()  # runs on after the scope that created it has closed
        check_request(JOIN_STEPS[0])

    with join_scope():
        child = asyncio.create_task(spawned())  # inherits a copy of the context, including the scope variable
    release.set()
    with pytest.raises(ReadOnlyViolationError):
        await child


def test_names_are_qualified_by_tl_namespace() -> None:
    assert name(functions.messages.SearchRequest.__new__(functions.messages.SearchRequest)) == "messages.SearchRequest"
    assert name(functions.contacts.SearchRequest.__new__(functions.contacts.SearchRequest)) == "contacts.SearchRequest"
    assert name(functions.InvokeWithLayerRequest(1, functions.help.GetConfigRequest())) == "InvokeWithLayerRequest"


def every_request_name() -> set[str]:
    root = importlib.import_module("telethon.tl.functions")
    found = {name_ for name_, cls in inspect.getmembers(root, inspect.isclass) if issubclass(cls, TLRequest)}
    for module in pkgutil.iter_modules(root.__path__):
        namespace = importlib.import_module(f"{root.__name__}.{module.name}")
        found |= {
            f"{module.name}.{name_}"
            for name_, cls in inspect.getmembers(namespace, inspect.isclass)
            if issubclass(cls, TLRequest) and cls.__module__ == namespace.__name__
        }
    return found


def test_policy_names_exist_in_the_installed_telethon_schema() -> None:
    # A Telethon upgrade that renames a request must fail here, not silently refuse a read or allow a write.
    assert (rpc_policy.JOIN_REQUESTS | rpc_policy.READ_REQUESTS) - every_request_name() == set()
    assert {name(request) for request in READS if not name(request).startswith("Invoke")} <= rpc_policy.READ_REQUESTS


class Sender:
    def __init__(self) -> None:
        self.sent: list[Any] = []

    def send(self, request: Any, ordered: bool = False) -> asyncio.Future[Any]:
        self.sent.append(request)
        self.ordered = ordered
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        future.set_result("ok")
        return future


async def test_client_checks_every_request_before_the_sender() -> None:
    client = ReadOnlyTelegramClient(MemorySession(), 1, "hash")
    assert isinstance(client, TelegramClient)
    sender = Sender()

    assert await client._call(sender, READS[0], ordered=True) == "ok"
    assert sender.ordered is True  # Telethon's own arguments pass through unchanged
    with pytest.raises(ReadOnlyViolationError):
        await client._call(sender, WRITES[0])
    with pytest.raises(ReadOnlyViolationError):
        await client._call(sender, [READS[0], WRITES[0]])  # a batch is refused whole, before anything is sent
    with join_scope():
        assert await client._call(sender, JOIN_STEPS[0]) == "ok"

    assert [rpc_policy.request_name(request) for request in sender.sent] == [
        "messages.GetHistoryRequest",
        "channels.JoinChannelRequest",
    ]


def file_request(location: Any) -> TLRequest:
    return functions.upload.GetFileRequest(location, 0, 1024)


DOCUMENT = types.InputDocumentFileLocation(1, 2, b"", "")
PHOTO = types.InputPhotoFileLocation(1, 2, b"", "x")
CHAT_PHOTO = types.InputPeerPhotoFileLocation(PEER, 1)


class FloodingSender(Sender):
    """Answers the first request with a flood wait and every later one normally."""

    def __init__(self, seconds: int) -> None:
        super().__init__()
        self.seconds = seconds

    def send(self, request: Any, ordered: bool = False) -> asyncio.Future[Any]:
        future = super().send(request, ordered)
        if len(self.sent) > 1:
            return future
        flooded: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        flooded.set_exception(FloodWaitError(request=request, capture=self.seconds))
        return flooded


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr("telethon.client.users.asyncio.sleep", sleep)
    return slept


@pytest.mark.parametrize("location", [DOCUMENT, PHOTO], ids=["document", "photo"])
async def test_message_downloads_wait_out_short_floods(location: Any, sleeps: list[float]) -> None:
    client = ReadOnlyTelegramClient(MemorySession(), 1, "hash", flood_sleep_threshold=5)
    sender = FloodingSender(30)

    assert await client._call(sender, file_request(location)) == "ok"
    assert sleeps == [30]
    assert len(sender.sent) == 2


@pytest.mark.parametrize(
    ("request_", "seconds"),
    [(file_request(DOCUMENT), 31), (file_request(CHAT_PHOTO), 6), (READS[0], 6)],
    ids=["long download flood", "chat photo", "history"],
)
async def test_other_floods_still_surface_at_once(request_: TLRequest, seconds: int, sleeps: list[float]) -> None:
    client = ReadOnlyTelegramClient(MemorySession(), 1, "hash", flood_sleep_threshold=5)
    sender = FloodingSender(seconds)

    with pytest.raises(FloodWaitError):
        await client._call(sender, request_)
    assert sleeps == []
    assert len(sender.sent) == 1


async def test_downloads_keep_a_higher_configured_threshold(sleeps: list[float]) -> None:
    client = ReadOnlyTelegramClient(MemorySession(), 1, "hash", flood_sleep_threshold=60)

    assert await client._call(FloodingSender(45), file_request(DOCUMENT)) == "ok"
    assert sleeps == [45]


async def test_a_waiting_download_does_not_extend_other_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    client = ReadOnlyTelegramClient(MemorySession(), 1, "hash", flood_sleep_threshold=5)
    waiting = asyncio.Event()
    release = asyncio.Event()

    async def sleep(_seconds: float) -> None:
        waiting.set()
        await release.wait()

    monkeypatch.setattr("telethon.client.users.asyncio.sleep", sleep)
    download = asyncio.create_task(client._call(FloodingSender(8), file_request(DOCUMENT)))
    await waiting.wait()

    assert client.flood_sleep_threshold == 5
    with pytest.raises(FloodWaitError):
        await client._call(FloodingSender(8), READS[0])
    with pytest.raises(FloodWaitError):  # the remembered file flood must not make a chat photo wait either
        await client._call(Sender(), file_request(CHAT_PHOTO))
    second = asyncio.create_task(client._call(Sender(), file_request(PHOTO)))  # a parallel download waits as well
    await asyncio.wait([second], timeout=0.05)
    assert not second.done()

    release.set()
    assert [await download, await second] == ["ok", "ok"]
    assert client.flood_sleep_threshold == 5
