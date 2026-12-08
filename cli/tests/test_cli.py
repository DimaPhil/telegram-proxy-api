from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from telegram_proxy_cli.catalog import COMMANDS, Operation, operations, validate_parameters
from telegram_proxy_cli.client import ApiClient
from telegram_proxy_cli.config import (
    Credentials,
    config_path,
    load_credentials,
    normalize_url,
    resolve_credentials,
    save_credentials,
)
from telegram_proxy_cli.errors import CliError
from telegram_proxy_cli.main import build_parser, main
from telegram_proxy_cli.skill import install_skill


@pytest.fixture(autouse=True)
def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("TG_API_TOKEN", raising=False)
    monkeypatch.delenv("TG_API_URL", raising=False)


def operation(identifier: str) -> Operation:
    return next(item for item in operations() if item.id == identifier)


def test_contract_and_every_friendly_command() -> None:
    catalog = operations()
    assert {(item.method, item.path) for item in catalog} == set(COMMANDS)
    parser = build_parser(catalog)
    for item in catalog:
        arguments = list(COMMANDS[item.method, item.path])
        for parameter in item.parameters:
            if parameter.get("required"):
                arguments.extend(["--" + str(parameter["name"]).replace("_", "-"), "1"])
        parsed = parser.parse_args(arguments)
        assert parsed.operation_id == item.id


def test_http_request_preserves_identity_and_envelope() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer test-secret"
        assert request.url.path == "/proxy/chats/-100123/messages/42"
        return httpx.Response(200, json={"data": {"id": "42"}, "meta": {"provider": "bot_cache"}})

    with ApiClient(
        Credentials("https://api.example/proxy", "test-secret"), transport=httpx.MockTransport(handle)
    ) as client:
        result = client.call(operation("messages_get"), {"chat_id": "-100123", "message_id": 42})
    assert result == {"data": {"id": "42"}, "meta": {"provider": "bot_cache"}}


def test_query_boolean_and_path_encoding() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert "include_album=false" in str(request.url)
        assert b"a%2Fb" in request.url.raw_path
        return httpx.Response(200, json={"data": []})

    with ApiClient(Credentials("https://api.example", ""), transport=httpx.MockTransport(handle)) as client:
        client.call(operation("media_list"), {"chat_id": "a/b", "message_id": 1, "include_album": False})


@pytest.mark.parametrize("status", [302, 401, 429, 503])
def test_errors_do_not_follow_redirects_or_retry_or_reveal_token(status: int) -> None:
    calls = 0

    def handle(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            status,
            headers={"Location": "https://evil.example", "Retry-After": "17"},
            json={"detail": "failure test-secret"},
        )

    with ApiClient(Credentials("https://api.example", "test-secret"), transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(CliError) as caught:
            client.call(operation("me"), {})
    assert calls == 1
    assert caught.value.status == status
    assert "test-secret" not in str(caught.value)
    if status != 302:
        assert caught.value.retry_after == "17"


def test_validation_error_list_is_summarized_without_input() -> None:
    items = [
        {
            "type": "value_error",
            "loc": ["query", "chat_ids"],
            "msg": "Invalid chat id '@x'; use numeric marked ids.",
            "input": "secret-input-value",
        },
        {"type": "int_parsing", "loc": ["path", "message_id"], "msg": "Input should be a valid integer", "input": "z"},
        {"msg": "x" * 1000},
        "not-an-object",
        *({"loc": ["query", f"p{index}"], "msg": "bad"} for index in range(5)),
    ]
    response = httpx.Response(422, json={"detail": items})
    with ApiClient(
        Credentials("https://api.example", "test-secret"), transport=httpx.MockTransport(lambda _: response)
    ) as client:
        with pytest.raises(CliError) as caught:
            client.call(operation("me"), {})
    message = str(caught.value)
    assert message.startswith(
        "query.chat_ids: Invalid chat id '@x'; use numeric marked ids. "
        "path.message_id: Input should be a valid integer. "
    )
    assert "secret-input-value" not in message
    assert "p0" in message and "p1" not in message
    assert message.endswith("(4 more validation errors.)")
    assert len(message) < 1000
    assert caught.value.status == 422
    assert "type" not in caught.value.payload()


def test_token_is_redacted_before_detail_truncation() -> None:
    token = "boundary-secret-token"
    response = httpx.Response(500, json={"detail": "x" * 1990 + token})
    with ApiClient(
        Credentials("https://api.example", token), transport=httpx.MockTransport(lambda _: response)
    ) as client:
        with pytest.raises(CliError) as caught:
            client.call(operation("me"), {})
    assert "boundary" not in str(caught.value)
    assert len(str(caught.value)) == 2000


def test_unusable_validation_list_keeps_generic_message() -> None:
    response = httpx.Response(422, json={"detail": [{"loc": ["query"]}, 3]})
    with ApiClient(Credentials("https://api.example", ""), transport=httpx.MockTransport(lambda _: response)) as client:
        with pytest.raises(CliError, match=r"HTTP 422"):
            client.call(operation("me"), {})


@pytest.mark.parametrize(
    ("problem", "expected"),
    [
        ("https://telegram-proxy/errors/local-rate-limit", "local-rate-limit"),
        ("https://telegram-proxy/errors/bundle-too-large/", "bundle-too-large"),
        ("about:blank", None),
        (None, None),
        (7, None),
        ("https://telegram-proxy/errors/Not Valid", None),
        ("http://[broken", None),
    ],
)
def test_problem_type_is_exposed_as_last_segment(problem: object, expected: str | None) -> None:
    body: dict[str, object] = {"title": "Too Many Requests", "status": 429, "detail": "Local budget exhausted."}
    if problem is not None:
        body["type"] = problem
    response = httpx.Response(429, headers={"Retry-After": "5"}, json=body)
    with ApiClient(Credentials("https://api.example", ""), transport=httpx.MockTransport(lambda _: response)) as client:
        with pytest.raises(CliError) as caught:
            client.call(operation("me"), {})
    payload = caught.value.payload()
    assert payload["error"] == "Local budget exhausted."
    assert payload.get("type") == expected
    assert payload["retry_after"] == "5"


def test_problem_type_reaches_stderr(capsys: pytest.CaptureFixture[str]) -> None:
    save_credentials(Credentials("https://api.example", ""))
    error = CliError("Telegram session needs re-authentication.", status=503, problem_type="telegram-auth-required")
    with patch.object(ApiClient, "call", side_effect=error):
        assert main(["me"]) == 1
    assert json.loads(capsys.readouterr().err) == {
        "error": "Telegram session needs re-authentication.",
        "status": 503,
        "type": "telegram-auth-required",
    }


def test_transport_error_is_sanitized() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("secret-transport-details", request=request)

    with ApiClient(Credentials("https://api.example", ""), transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(CliError, match="transport failed") as caught:
            client.call(operation("me"), {})
    assert "secret-transport-details" not in str(caught.value)


def test_download_is_atomic_and_no_clobber(tmp_path: Path) -> None:
    output = tmp_path / "media.bin"
    with ApiClient(
        Credentials("https://api.example", ""),
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"media")),
    ) as client:
        params = {"chat_id": "1", "message_id": 2, "media_id": "photo"}
        with pytest.raises(CliError, match="requires --output"):
            client.call(operation("media_download"), params)
        client.call(operation("media_download"), params, output=output)
        assert output.read_bytes() == b"media"
        with pytest.raises(CliError, match="Output exists"):
            client.call(operation("media_download"), params, output=output)
        client.call(operation("media_download"), params, output=output, overwrite=True)
    assert list(tmp_path.iterdir()) == [output]


def test_interrupted_download_leaves_existing_file(tmp_path: Path) -> None:
    class BrokenStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b"partial"
            raise httpx.ReadError("broken")

    output = tmp_path / "media.bin"
    output.write_bytes(b"original")
    with ApiClient(
        Credentials("https://api.example", ""),
        transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=BrokenStream())),
    ) as client:
        with pytest.raises(CliError):
            client.call(operation("media_bundle"), {"chat_id": "1", "message_id": 2}, output=output, overwrite=True)
    assert output.read_bytes() == b"original"
    assert list(tmp_path.iterdir()) == [output]


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com",
        "https://token@example.com",
        "https://example.com/?x=1",
        "https://example.com/#x",
        "https://example.com:bad",
        "file:///tmp/api",
        "https://example.com/a\nb",
        "https://exa mple.com",
    ],
)
def test_unsafe_urls_rejected(url: str) -> None:
    with pytest.raises(CliError):
        normalize_url(url)


def test_url_surrounding_whitespace_is_stripped_before_validation() -> None:
    assert normalize_url("  https://Example.com/api/\n") == "https://example.com/api"


@pytest.mark.parametrize("token", ["tök", "has space", "line\nbreak", "tab\t", "\x7f"])
def test_invalid_tokens_are_rejected_without_echo(
    token: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(CliError, match="invalid characters") as caught:
        Credentials("https://api.example", token)
    assert token not in str(caught.value)
    # Environment override, as resolved for every API command.
    monkeypatch.setenv("TG_API_TOKEN", f"x{token}y")
    assert main(["me"]) == 1
    error = json.loads(capsys.readouterr().err)
    assert error == {"error": "API bearer token contains invalid characters."}
    # Login reads the same environment variable and must fail before contacting the API.
    with patch.object(ApiClient, "check_login") as check:
        assert main(["login", "--url", "https://api.example"]) == 1
    check.assert_not_called()
    assert "invalid characters" in json.loads(capsys.readouterr().err)["error"]
    assert not config_path().exists()


def test_saved_credentials_with_invalid_token_fail_specifically() -> None:
    path = config_path()
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"base_url": "https://api.example", "token": "bad\u00e9token"}))
    path.chmod(0o600)
    with pytest.raises(CliError) as caught:
        load_credentials()
    assert str(caught.value) == "API bearer token contains invalid characters."


def test_saved_credentials_are_private_and_origin_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    assert config_path() == Path.home() / ".lilfeel" / "tg" / "credentials.json"
    credentials = Credentials("https://api.example", "test-secret")
    save_credentials(credentials)
    assert config_path().stat().st_mode & 0o777 == 0o600
    assert load_credentials() == credentials
    assert resolve_credentials() == credentials
    with pytest.raises(CliError, match="differs"):
        resolve_credentials("https://other.example")
    monkeypatch.setenv("TG_API_TOKEN", "other-token")
    assert resolve_credentials("https://other.example").token == "other-token"
    config_path().chmod(0o644)
    with pytest.raises(CliError, match="private"):
        load_credentials()


def test_login_validates_before_saving_and_never_prints_token(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TG_API_TOKEN", "test-secret")
    with patch.object(ApiClient, "check_login", side_effect=CliError("not accepted")):
        assert main(["login", "--url", "https://api.example"]) == 1
    assert not config_path().exists()
    with patch.object(ApiClient, "check_login"):
        assert main(["login", "--url", "https://api.example"]) == 0
    assert load_credentials() == Credentials("https://api.example", "test-secret")
    assert main(["auth-status"]) == 0
    captured = capsys.readouterr()
    assert "test-secret" not in captured.out + captured.err
    assert main(["logout"]) == 0
    assert not config_path().exists()


def test_parameter_validation_and_json_errors(capsys: pytest.CaptureFixture[str]) -> None:
    item = operation("messages_get")
    for values in (
        {"chat_id": "1"},
        {"chat_id": "1", "message_id": "42"},
        {"chat_id": "1", "message_id": 42, "extra": True},
    ):
        with pytest.raises(CliError):
            validate_parameters(item, values)
    assert main(["operations", "call", "messages_get", "--params", "bad"]) == 1
    assert "error" in json.loads(capsys.readouterr().err)
    assert main(["messages", "get"]) == 1
    assert "error" in json.loads(capsys.readouterr().err)


def test_optional_union_bounds_are_enforced_locally(capsys: pytest.CaptureFixture[str]) -> None:
    item = operation("messages_list")
    before_id = next(parameter for parameter in item.parameters if parameter["name"] == "before_id")
    assert "anyOf" in before_id["schema"]
    with pytest.raises(CliError, match="minimum 1"):
        validate_parameters(item, {"chat_id": "1", "before_id": 0})
    validate_parameters(item, {"chat_id": "1", "before_id": 1})
    assert main(["messages", "list", "--chat-id", "1", "--before-id", "0"]) == 1
    assert "minimum" in json.loads(capsys.readouterr().err)["error"]
    union = Operation(
        "future",
        "GET",
        "/future",
        {},
        (
            {
                "name": "mode",
                "in": "query",
                "schema": {"anyOf": [{"type": "string", "enum": ["a", "b"]}, {"type": "null"}]},
            },
            {"name": "size", "in": "query", "schema": {"anyOf": [{"type": "integer", "maximum": 3}, {"type": "null"}]}},
        ),
    )
    validate_parameters(union, {"mode": "a", "size": 3})
    with pytest.raises(CliError, match="Invalid value for mode"):
        validate_parameters(union, {"mode": "c"})
    with pytest.raises(CliError, match="maximum 3"):
        validate_parameters(union, {"size": 4})


def test_operations_discovery_is_offline(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["operations", "list"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == len(COMMANDS)
    assert main(["operations", "describe", "messages_get"]) == 0
    assert json.loads(capsys.readouterr().out)["path"].endswith("/{message_id}")


def test_skill_install_update_and_conflict(tmp_path: Path) -> None:
    result = install_skill(home=tmp_path)
    target = Path(result["skill"])
    adapter = Path(result["claude_adapter"])
    assert adapter.is_symlink()
    assert os.readlink(adapter) == "../../.agents/skills/tg"
    assert (target / "SKILL.md").is_file()
    (target / "SKILL.md").write_text("old version")
    install_skill(home=tmp_path)
    assert "old version" not in (target / "SKILL.md").read_text()
    (target / "source.json").unlink()
    with pytest.raises(CliError, match="Unmanaged skill"):
        install_skill(home=tmp_path)


def test_skill_adapter_conflict_preserves_both(tmp_path: Path) -> None:
    adapter = tmp_path / ".claude" / "skills" / "tg"
    adapter.parent.mkdir(parents=True)
    adapter.write_text("unrelated")
    with pytest.raises(CliError, match="Unmanaged Claude"):
        install_skill(home=tmp_path)
    assert adapter.read_text() == "unrelated"
    assert not (tmp_path / ".agents" / "skills" / "tg").exists()


def test_skill_documented_examples_parse() -> None:
    import shlex
    from importlib.resources import files

    skill = files("telegram_proxy_cli").joinpath("skills", "tg", "SKILL.md").read_text()
    parser = build_parser(operations())
    examples = [line for line in skill.splitlines() if line.startswith("tg ")]
    assert len(examples) >= 8
    for example in examples:
        parser.parse_args(shlex.split(example)[1:])


# Friendly commands the bundled skill deliberately leaves to `tg operations list` and `--help`.
SKILL_UNDOCUMENTED = {("health",), ("contacts", "list")}


def test_every_friendly_command_is_in_the_skill_or_exempt() -> None:
    from importlib.resources import files

    skill = files("telegram_proxy_cli").joinpath("skills", "tg", "SKILL.md").read_text()
    missing = {
        command
        for command in COMMANDS.values()
        if command not in SKILL_UNDOCUMENTED and not re.search(rf"\btg {' '.join(command)}\b", skill)
    }

    assert missing == set(), (
        "Add a runnable `tg ...` example to skills/tg/SKILL.md; agents outside this repo learn commands only from it. "
        "SKILL_UNDOCUMENTED is for commands the owner chose to leave out."
    )
    assert all(command in COMMANDS.values() for command in SKILL_UNDOCUMENTED)


def test_new_download_is_detected_from_schema() -> None:
    item = Operation("future_download", "GET", "/exports/{id}", operation("media_download").document, ())
    assert item.binary
    assert not operation("me").binary


@pytest.mark.parametrize("location,kind", [("header", "string"), ("query", "array"), ("cookie", "integer")])
def test_unsupported_parameter_changes_fail_contract(location: str, kind: str) -> None:
    schema = {
        "paths": {
            "/future": {
                "get": {
                    "operationId": "future",
                    "parameters": [{"name": "value", "in": location, "schema": {"type": kind}}],
                }
            }
        }
    }
    with pytest.raises(CliError, match="Unsupported parameter"):
        operations(schema)


def test_duplicate_operation_ids_fail_contract() -> None:
    with pytest.raises(CliError, match="unique"):
        operations({"paths": {"/one": {"get": {"operationId": "same"}}, "/two": {"get": {"operationId": "same"}}}})


def test_new_json_body_has_friendly_and_generic_support() -> None:
    item = operation("me")
    document = dict(item.document)
    document["requestBody"] = {"required": True, "content": {"application/json": {"schema": {"type": "object"}}}}
    changed = Operation(item.id, item.method, item.path, document, item.parameters)
    parsed = build_parser([changed]).parse_args(["me", "--body", '{"value":1}'])
    assert parsed.body == '{"value":1}'
    with ApiClient(
        Credentials("https://api.example", ""),
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=json.loads(request.content))),
    ) as client:
        with pytest.raises(CliError, match="requires --body"):
            client.call(changed, {})
        assert client.call(changed, {}, body={"value": 1}) == {"value": 1}


def test_non_json_request_body_fails_contract() -> None:
    with pytest.raises(CliError, match="Only JSON"):
        operations(
            {
                "paths": {
                    "/upload": {
                        "post": {"operationId": "upload", "requestBody": {"content": {"multipart/form-data": {}}}}
                    }
                }
            }
        )


def test_event_stream_yields_json_events_and_skips_pings() -> None:
    body = (
        b"event: ready\ndata: {}\n\n"
        b": ping\n\n"
        b'event: message\ndata: {"chat_id": "-1001", "message_id": 5}\n\n'
        b'data: {"plain": true}\n\n'
    )

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/updates/stream"
        assert request.url.params["chat_ids"] == "-1001,-1002"
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=body)

    item = operation("updates_stream")
    assert item.event_stream and not item.binary
    events: list[object] = []
    with ApiClient(Credentials("https://api.example", ""), transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(CliError, match="ended without a close event"):
            events.extend(client.stream_events(item, {"chat_ids": "-1001,-1002"}))
        with pytest.raises(CliError, match="event stream"):
            client.call(item, {"chat_ids": "-1001"})
    assert events == [
        {"event": "ready", "data": {}},
        {"event": "message", "data": {"chat_id": "-1001", "message_id": 5}},
        {"event": "message", "data": {"plain": True}},
    ]


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(429, headers={"Retry-After": "9"}, json={"detail": "slow down"}), "slow down"),
        (httpx.Response(200, content=b"data: {broken\n\n"), "invalid JSON"),
    ],
)
def test_event_stream_errors_are_structured(response: httpx.Response, message: str) -> None:
    with ApiClient(Credentials("https://api.example", ""), transport=httpx.MockTransport(lambda _: response)) as client:
        with pytest.raises(CliError, match=message):
            list(client.stream_events(operation("updates_stream"), {"chat_ids": "-1001"}))


def test_event_stream_transport_error_is_sanitized() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("secret-details", request=request)

    with ApiClient(Credentials("https://api.example", ""), transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(CliError, match="event stream failed") as caught:
            list(client.stream_events(operation("updates_stream"), {"chat_ids": "-1001"}))
    assert "secret-details" not in str(caught.value)


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (b'{"reason": "overflow"}', "overflow"),
        (b'{"reason": "telegram-disconnected"}', "telegram-disconnected"),
        (b'{"reason": "Shut down\\n now"}', "unknown"),
        (b"[]", "unknown"),
    ],
)
def test_event_stream_closed_by_server_yields_then_fails(data: bytes, reason: str) -> None:
    body = b"event: ready\ndata: {}\n\nevent: closed\ndata: " + data + b'\n\nevent: message\ndata: {"late": 1}\n\n'
    response = httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=body)
    events: list[object] = []
    with ApiClient(Credentials("https://api.example", ""), transport=httpx.MockTransport(lambda _: response)) as client:
        with pytest.raises(CliError) as caught:
            events.extend(client.stream_events(operation("updates_stream"), {"chat_ids": "-1001"}))
    assert [event["event"] for event in events] == ["ready", "closed"]  # type: ignore[index]
    assert str(caught.value) == (f"Event stream closed by server: {reason}. Re-sync with chats latest and reconnect.")


def test_updates_stream_command_reports_server_close(capsys: pytest.CaptureFixture[str]) -> None:
    save_credentials(Credentials("https://api.example", ""))
    body = b'event: ready\ndata: {}\n\nevent: closed\ndata: {"reason": "shutdown"}\n\n'
    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=body))
    original = ApiClient.__init__

    def with_transport(self: ApiClient, credentials: Credentials, **kwargs: object) -> None:
        original(self, credentials, transport=transport)

    with patch.object(ApiClient, "__init__", with_transport):
        assert main(["updates", "stream", "--chat-ids=-1001"]) == 1
    captured = capsys.readouterr()
    assert [json.loads(line) for line in captured.out.splitlines()] == [
        {"event": "ready", "data": {}},
        {"event": "closed", "data": {"reason": "shutdown"}},
    ]
    assert json.loads(captured.err) == {
        "error": "Event stream closed by server: shutdown. Re-sync with chats latest and reconnect."
    }


def test_updates_stream_interrupt_exits_130(capsys: pytest.CaptureFixture[str]) -> None:
    save_credentials(Credentials("https://api.example", ""))

    def interrupted() -> Iterator[dict[str, object]]:
        yield {"event": "ready", "data": {}}
        raise KeyboardInterrupt

    with patch.object(ApiClient, "stream_events", return_value=interrupted()):
        assert main(["updates", "stream", "--chat-ids=-1001"]) == 130
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"event": "ready", "data": {}}
    assert json.loads(captured.err) == {"error": "Interrupted."}


def test_updates_stream_command_prints_json_lines(capsys: pytest.CaptureFixture[str]) -> None:
    save_credentials(Credentials("https://api.example", "test-secret"))
    events = [{"event": "ready", "data": {}}, {"event": "message", "data": {"message_id": 1}}]
    with patch.object(ApiClient, "stream_events", return_value=iter(events)) as stream:
        assert main(["updates", "stream", "--chat-ids=-1001,-1002"]) == 0
    assert stream.call_args.args[1] == {"chat_ids": "-1001,-1002"}
    assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == events
    assert main(["updates", "stream", "--chat-ids", "-1001", "--output", "events.txt"]) == 1
    assert "Event streams" in json.loads(capsys.readouterr().err)["error"]


def test_join_and_latest_commands_use_their_methods() -> None:
    seen: list[tuple[str, str]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        return httpx.Response(200, json={"data": {}})

    with ApiClient(Credentials("https://api.example", ""), transport=httpx.MockTransport(handle)) as client:
        client.call(operation("chats_join"), {"chat_id": "-1001"})
        client.call(operation("chats_latest"), {"chat_ids": "-1001"})
    assert seen == [("POST", "/chats/-1001/join"), ("GET", "/chats/latest")]


def timeouts_seen(
    arguments: list[str], monkeypatch: pytest.MonkeyPatch, environment: str | None = None
) -> dict[str, float]:
    if environment is None:
        monkeypatch.delenv("TG_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("TG_TIMEOUT", environment)
    seen: dict[str, float] = {}

    def handle(request: httpx.Request) -> httpx.Response:
        seen.update(request.extensions["timeout"])
        return httpx.Response(200, json={"data": {}}, content=None if "media" not in request.url.path else b"x")

    transport = httpx.MockTransport(handle)
    original = ApiClient.__init__

    def with_transport(self: ApiClient, credentials: Credentials, **kwargs: object) -> None:
        original(self, credentials, transport=transport, timeout=kwargs.get("timeout"))  # type: ignore[arg-type]

    with patch.object(ApiClient, "__init__", with_transport):
        assert main(arguments) == 0
    return seen


def test_timeout_defaults_flag_and_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    save_credentials(Credentials("https://api.example", ""))
    download = ["media", "download", "--chat-id", "1", "--message-id", "2", "--media-id", "p"]
    assert timeouts_seen(["me"], monkeypatch)["read"] == 30
    binary = timeouts_seen([*download, "--output", str(tmp_path / "a")], monkeypatch)
    assert binary["read"] == 300 and binary["connect"] == 30
    assert set(timeouts_seen(["me"], monkeypatch, "12.5").values()) == {12.5}
    assert set(timeouts_seen([*download, "--output", str(tmp_path / "b")], monkeypatch, "7").values()) == {7}
    assert set(timeouts_seen(["--timeout", "3", "me"], monkeypatch, "7").values()) == {3}
    assert set(
        timeouts_seen(["--timeout", "600", *download, "--output", str(tmp_path / "c")], monkeypatch).values()
    ) == {600}


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "soon"])
def test_invalid_timeouts_are_rejected(
    value: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    save_credentials(Credentials("https://api.example", ""))
    assert main(["--timeout", value, "me"]) == 1
    assert "positive number of seconds" in json.loads(capsys.readouterr().err)["error"]
    monkeypatch.setenv("TG_TIMEOUT", value)
    assert main(["me"]) == 1
    assert json.loads(capsys.readouterr().err) == {"error": "TG_TIMEOUT must be a positive number of seconds."}


def test_event_stream_keeps_its_read_timeout_with_configured_connect_timeout() -> None:
    seen: dict[str, float] = {}

    def handle(request: httpx.Request) -> httpx.Response:
        seen.update(request.extensions["timeout"])
        return httpx.Response(200, content=b'event: closed\ndata: {"reason": "overflow"}\n\n')

    with ApiClient(Credentials("https://api.example", ""), transport=httpx.MockTransport(handle), timeout=5) as client:
        with pytest.raises(CliError, match="overflow"):
            list(client.stream_events(operation("updates_stream"), {"chat_ids": "-1001"}))
    assert seen == {"connect": 5, "read": 60, "write": 5, "pool": 5}
