"""The unit-test environment is hermetic: no outbound network and a fixed non-UTC local zone."""

from __future__ import annotations

import socket
import time

import pytest


def test_outbound_connections_and_dns_are_refused() -> None:
    # TEST-NET-1 and the reserved .invalid domain: if the guard ever stops loading, this fails fast offline.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client, pytest.raises(RuntimeError, match="network"):
        client.settimeout(1)
        client.connect(("192.0.2.1", 443))
    with pytest.raises(RuntimeError, match="network"):
        socket.getaddrinfo("telegram.invalid", 443)


def test_loopback_stays_available() -> None:
    with socket.socket() as server, socket.socket() as client:
        server.bind(("127.0.0.1", 0))
        server.listen()
        client.connect(server.getsockname())


def test_local_time_is_not_utc() -> None:
    assert time.localtime().tm_gmtoff == 5 * 3600 + 45 * 60
