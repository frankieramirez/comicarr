#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
ComicVine API Rate Limiter

This module implements a token bucket algorithm for rate limiting ComicVine API requests.
It provides intelligent rate limiting that only sleeps when necessary, allowing burst
requests when tokens are available while maintaining the configured rate limit over time.
"""

import contextlib
import contextvars
import threading
import time
from collections import deque

from comicarr.app.core import pacing

_STANDS_BACK = contextvars.ContextVar("comicvine_requests_stand_back", default=False)
# So many other requests may go before one that stands back.
_MAX_AHEAD = 2
# Seconds. Lets a request that waits for the same moment go first.
_AFTER_OTHERS = 0.05
# What ComicVine allows.
_REQUESTS_AN_HOUR = 200


@contextlib.contextmanager
def standing_back():
    """Let other ComicVine requests, such as a search, go before those made in this block."""
    token = _STANDS_BACK.set(True)
    try:
        yield
    finally:
        _STANDS_BACK.reset(token)


class ComicVineRateLimiter:
    """
    Token bucket rate limiter for ComicVine API.

    This implementation allows requests to proceed immediately when tokens are available,
    and only sleeps when the rate limit would be exceeded. This is more efficient than
    sleeping for a fixed duration before every request.

    Thread-safe for use across parallel requests.
    """

    def __init__(self, calls_per_second=0.5):
        """
        Initialize the rate limiter.

        Args:
            calls_per_second (float): Maximum calls per second (default 0.5 = 1 call per 2 seconds)
        """
        self.rate = calls_per_second
        self.tokens = 1.0
        self.last_update = time.time()
        self.lock = threading.Lock()
        self.background_line = threading.Lock()
        self.granted = deque(maxlen=_REQUESTS_AN_HOUR)

    def used_in_last_hour(self):
        """How many requests went to ComicVine in the last hour, since Comicarr started."""
        hour_ago = time.monotonic() - 60 * 60
        return sum(granted > hour_ago for granted in tuple(self.granted))

    def acquire(self, timeout=None):
        """
        Acquire a token to make an API request. Work under ``standing_back`` lets others go first.
        """
        if timeout is not None or not _STANDS_BACK.get():
            return self._take_turn(timeout)
        # One at a time, so that no more than one of these can be in front of a person.
        with self.background_line:
            self._stand_back()
            self._take_turn()

    def _stand_back(self):
        """Wait for a free token without the lock, which whoever comes meanwhile can take."""
        interval = 1.0 / self.rate
        for _ in range(_MAX_AHEAD):
            wait = min(interval, self.last_update + (1.0 - self.tokens) * interval - time.time())
            if wait <= 0 or pacing.stopped_within(wait + _AFTER_OTHERS):
                return

    def _take_turn(self, timeout=None):
        """
        Acquire a token to make an API request.

        This method will sleep only if necessary to maintain the rate limit.
        If tokens are available, the request proceeds immediately.

        Thread-safe: Multiple threads can call this concurrently.
        """
        started = time.monotonic()
        acquired = self.lock.acquire() if timeout is None else self.lock.acquire(timeout=max(0, timeout))
        if not acquired:
            raise TimeoutError("ComicVine rate limiter is busy; retry the import")
        try:
            now = time.time()
            # A clock that was set back must not hold the next request for just as long.
            elapsed = max(0, now - self.last_update)

            self.tokens = min(1.0, self.tokens + elapsed * self.rate)
            self.last_update = now

            if self.tokens >= 1.0:
                self.tokens -= 1.0
                self.granted.append(time.monotonic())
                return
            else:
                wait_time = (1.0 - self.tokens) / self.rate
                if timeout is not None and wait_time > timeout - (time.monotonic() - started):
                    raise TimeoutError("ComicVine rate limit exceeds the metadata request deadline")
                self.tokens = 0
                time.sleep(wait_time)
                # The wait earned the token this call uses. Counted from before it, the next call would get one too.
                self.last_update = time.time()
                self.granted.append(time.monotonic())
        finally:
            self.lock.release()
