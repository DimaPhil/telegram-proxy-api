"""Local request pacing and bounded expiry caches for the Telethon account."""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager


def _monotonic() -> float:
    return time.monotonic()  # looked up per call, so a patched time.monotonic still applies


class RequestPacer:
    """Bound concurrent Telegram operations and space out their starts."""

    def __init__(self, max_in_flight: int, min_interval: float) -> None:
        self._slots = asyncio.Semaphore(max_in_flight)
        self._min_interval = min_interval
        self._spacing = asyncio.Lock()
        self._next_start = 0.0

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        async with self._slots:
            async with self._spacing:
                delay = self._next_start - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
                self._next_start = time.monotonic() + self._min_interval
            yield


class SlidingWindowBudget:
    """Allow at most `limit` events per rolling `window` seconds."""

    def __init__(self, limit: int, window: float, *, clock: Callable[[], float] = _monotonic) -> None:
        self._limit = limit
        self._window = window
        self._clock = clock
        self._events: deque[float] = deque()

    def reserve(self) -> int:
        """Record an event and return 0, or return the seconds until one is allowed."""
        now = self._clock()
        while self._events and now - self._events[0] >= self._window:
            self._events.popleft()
        if len(self._events) >= self._limit:
            return max(1, math.ceil(self._window - (now - self._events[0])))
        self._events.append(now)
        return 0


class ExpiringKeys:
    """Keys that expire after `ttl` seconds, bounded to `limit` entries (oldest evicted first)."""

    def __init__(self, ttl: float, limit: int, *, clock: Callable[[], float] = _monotonic) -> None:
        self._ttl = ttl
        self._limit = limit
        self._clock = clock
        self._expires: dict[str, float] = {}

    def __len__(self) -> int:
        return len(self._expires)

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        expires = self._expires.get(key)
        if expires is None:
            return False
        if expires > self._clock():
            return True
        del self._expires[key]
        return False

    def add(self, key: str) -> None:
        if self._ttl <= 0:
            return
        now = self._clock()
        self._expires.pop(key, None)
        if len(self._expires) >= self._limit:
            self._expires = {item: expires for item, expires in self._expires.items() if expires > now}
            while len(self._expires) >= self._limit:
                self._expires.pop(next(iter(self._expires)))
        self._expires[key] = now + self._ttl

    def discard(self, key: str) -> None:
        self._expires.pop(key, None)
