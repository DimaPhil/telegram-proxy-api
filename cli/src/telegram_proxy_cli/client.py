from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import cast
from urllib.parse import quote, urlsplit

import httpx

from .catalog import Json, JsonObject, Operation, validate_parameters
from .config import Credentials
from .errors import CliError

DEFAULT_TIMEOUT = 30.0
# The server builds bundles and fetches Telegram media before sending the first byte.
DEFAULT_BINARY_READ_TIMEOUT = 300.0
# The server pings at most every 45 s, so a longer read timeout only trips on a dead connection.
EVENT_STREAM_READ_TIMEOUT = 60.0
MAX_DETAIL_LENGTH = 2000
MAX_VALIDATION_ITEMS = 5
MAX_VALIDATION_MESSAGE_LENGTH = 300
_PROBLEM_TYPE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_CLOSE_REASON = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")


def _validation_detail(items: list[object]) -> str | None:
    """Summarize FastAPI validation errors by location and message; the rejected `input` is never shown."""
    parts: list[str] = []
    for item in items[:MAX_VALIDATION_ITEMS]:
        if not isinstance(item, dict) or not isinstance(item.get("msg"), str):
            continue
        message = " ".join(str(item["msg"]).split())[:MAX_VALIDATION_MESSAGE_LENGTH]
        if message and not message.endswith((".", "!", "?")):
            message += "."
        location = item.get("loc")
        path = (
            ".".join(str(part) for part in location if isinstance(part, (str, int)) and not isinstance(part, bool))
            if isinstance(location, list)
            else ""
        )
        parts.append(f"{path}: {message}" if path else message)
    if not parts:
        return None
    if len(items) > MAX_VALIDATION_ITEMS:
        parts.append(f"({len(items) - MAX_VALIDATION_ITEMS} more validation errors.)")
    return " ".join(parts)


def _problem_type(value: object) -> str | None:
    """Return the last path segment of an RFC 7807 type URI, e.g. local-rate-limit."""
    if not isinstance(value, str) or value == "about:blank":
        return None
    try:
        segment = urlsplit(value).path.rstrip("/").rsplit("/", 1)[-1]
    except ValueError:
        return None
    return segment if _PROBLEM_TYPE.fullmatch(segment) else None


class ApiClient:
    def __init__(
        self,
        credentials: Credentials,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout: float | None = None,
    ) -> None:
        """`timeout` is the user's explicit choice; None selects per-operation defaults."""
        self.credentials = credentials
        self.timeout = timeout
        self.http = httpx.Client(
            timeout=timeout if timeout is not None else DEFAULT_TIMEOUT,
            follow_redirects=False,
            transport=transport,
            headers={"Authorization": f"Bearer {credentials.token}"} if credentials.token else {},
        )

    def __enter__(self) -> ApiClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.http.close()

    def _check_response(self, response: httpx.Response) -> None:
        if response.is_success:
            return
        if response.is_redirect:
            raise CliError(
                "API redirected the request; redirects are disabled to protect credentials.",
                status=response.status_code,
            )
        detail = f"API request failed (HTTP {response.status_code})."
        problem_type = None
        try:
            body = response.json()
            if isinstance(body, dict):
                problem_type = _problem_type(body.get("type"))
                if isinstance(body.get("detail"), str):
                    detail = body["detail"]
                elif isinstance(body.get("detail"), list):
                    detail = _validation_detail(body["detail"]) or detail
        except (ValueError, httpx.ResponseNotRead):
            pass
        # Redact before truncating so a token cut at the boundary cannot leak a prefix.
        if self.credentials.token:
            detail = detail.replace(self.credentials.token, "[redacted]")
        detail = detail[:MAX_DETAIL_LENGTH]
        raise CliError(
            detail,
            status=response.status_code,
            retry_after=response.headers.get("Retry-After"),
            problem_type=problem_type,
        )

    def check_login(self) -> None:
        try:
            response = self.http.get(f"{self.credentials.base_url}/healthz")
            self._check_response(response)
            body = response.json()
            if not isinstance(body, dict) or not isinstance(body.get("data"), dict) or "status" not in body["data"]:
                raise CliError("The URL did not return Telegram Proxy API health data.")
        except httpx.HTTPError:
            raise CliError("Cannot connect to API. Check the URL, TLS, and network.") from None
        except ValueError:
            raise CliError("The API returned invalid JSON.") from None

    def _url_and_query(self, operation: Operation, parameters: JsonObject) -> tuple[str, dict[str, str]]:
        validate_parameters(operation, parameters)
        path = operation.path
        query: dict[str, str] = {}
        for parameter in operation.parameters:
            name = str(parameter["name"])
            if name not in parameters:
                continue
            value = parameters[name]
            text = str(value).lower() if isinstance(value, bool) else str(value)
            if parameter.get("in") == "path":
                # Dot segments can be normalized by HTTP clients even when URI encoded.
                if text in {".", ".."}:
                    raise CliError(f"Invalid path parameter: {name}.")
                path = path.replace("{" + name + "}", quote(text, safe=""))
            elif parameter.get("in") == "query":
                query[name] = text
            else:
                raise CliError(f"Unsupported parameter location for {name}; update the CLI contract.")
        return self.credentials.base_url + path, query

    def call(
        self,
        operation: Operation,
        parameters: JsonObject,
        *,
        body: Json = None,
        output: Path | None = None,
        overwrite: bool = False,
    ) -> Json:
        if operation.event_stream:
            raise CliError("This operation is an event stream; use stream_events.")
        url, query = self._url_and_query(operation, parameters)
        if output is None and operation.binary:
            raise CliError("A binary operation requires --output FILE.")
        if body is not None and "requestBody" not in operation.document:
            raise CliError("This operation does not accept a JSON body.")
        request_body = operation.document.get("requestBody")
        if isinstance(request_body, dict) and request_body.get("required") and body is None:
            raise CliError("This operation requires --body JSON.")
        timeout = self.http.timeout
        if operation.binary and self.timeout is None:
            timeout = httpx.Timeout(DEFAULT_TIMEOUT, read=DEFAULT_BINARY_READ_TIMEOUT)
        try:
            with self.http.stream(operation.method, url, params=query, json=body, timeout=timeout) as response:
                if not response.is_success:
                    response.read()
                    self._check_response(response)
                if output is not None:
                    self._download(response, output, overwrite=overwrite)
                    return {"output": str(output), "provider": response.headers.get("X-Telegram-Provider")}
                response.read()
                return cast(Json, response.json())
        except httpx.HTTPError:
            raise CliError("API transport failed. No automatic retry was performed.") from None
        except json.JSONDecodeError:
            raise CliError("API returned invalid JSON.") from None

    def stream_events(self, operation: Operation, parameters: JsonObject) -> Iterator[JsonObject]:
        """Yield server-sent events as {"event", "data"} objects; comments (pings) are skipped.

        The stream never ends successfully: after yielding a server `closed` event, or when the
        connection ends without one, this raises CliError so callers exit nonzero and re-sync.
        """
        url, query = self._url_and_query(operation, parameters)
        connect = self.timeout if self.timeout is not None else DEFAULT_TIMEOUT
        timeout = httpx.Timeout(connect, read=EVENT_STREAM_READ_TIMEOUT, write=connect, pool=connect)
        try:
            with self.http.stream(operation.method, url, params=query, timeout=timeout) as response:
                if not response.is_success:
                    response.read()
                    self._check_response(response)
                event = "message"
                data: list[str] = []
                for line in response.iter_lines():
                    if not line:
                        if data:
                            payload = cast(Json, json.loads("\n".join(data)))
                            yield {"event": event, "data": payload}
                            if event == "closed":
                                reason = payload.get("reason") if isinstance(payload, dict) else None
                                if not isinstance(reason, str) or not _CLOSE_REASON.fullmatch(reason):
                                    reason = "unknown"
                                raise CliError(
                                    f"Event stream closed by server: {reason}. Re-sync with chats latest and reconnect."
                                )
                        event, data = "message", []
                    elif line.startswith(":"):
                        continue
                    else:
                        field, _, value = line.partition(":")
                        value = value.removeprefix(" ")
                        if field == "event":
                            event = value
                        elif field == "data":
                            data.append(value)
        except httpx.HTTPError:
            raise CliError("API event stream failed. No automatic retry was performed.") from None
        except json.JSONDecodeError:
            raise CliError("API event stream returned invalid JSON.") from None
        raise CliError(
            "Event stream ended without a close event (connection dropped). Re-sync with chats latest and reconnect."
        )

    @staticmethod
    def _download(response: httpx.Response, output: Path, *, overwrite: bool) -> None:
        if not overwrite and (output.exists() or output.is_symlink()):
            raise CliError("Output exists; choose another path or use --overwrite.")
        fd, temporary_name = tempfile.mkstemp(prefix=".tg-download-", dir=output.parent)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(fd, "wb") as destination:
                for chunk in response.iter_bytes():
                    destination.write(chunk)
                destination.flush()
                os.fsync(destination.fileno())
            if overwrite:
                os.replace(temporary, output)
            else:
                # Atomic no-clobber publication even if a file appears during download.
                os.link(temporary, output)
        except FileExistsError:
            raise CliError("Output appeared during download; it was not overwritten.") from None
        finally:
            temporary.unlink(missing_ok=True)
