"""The unit-test environment is hermetic: no outbound network and a fixed non-UTC local zone."""

from __future__ import annotations

import socket
import time

import pytest


def test_outbound_connections_and_dns_are_refused() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client, pytest.raises(RuntimeError, match="network"):
        client.connect(("149.154.167.50", 443))  # a Telegram data centre
    with pytest.raises(RuntimeError, match="network"):
        socket.getaddrinfo("api.telegram.org", 443)


def test_loopback_stays_available() -> None:
    with socket.socket() as server, socket.socket() as client:
        server.bind(("127.0.0.1", 0))
        server.listen()
        client.connect(server.getsockname())


def test_local_time_is_not_utc() -> None:
    assert time.localtime().tm_gmtoff == 5 * 3600 + 45 * 60
