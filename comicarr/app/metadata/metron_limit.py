#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""How many requests Metron still takes from this account.

Metron allows 20 requests a minute and 5,000 a day, and may change both. Every
answer says what is left, and a refusal says how long to wait:
https://github.com/Metron-Project/metron/blob/master/api/RATELIMIT.md
"""

import math
import threading
import time
from contextlib import contextmanager

from comicarr.app.core import logger, pacing

# Left for what a person does next: an Add takes one request, a search one for each 100 results.
RESERVE = 5

_MINUTE = 60
_DAY = 24 * 60 * 60
# Work in the background waits for the minute's limit, not for the day's.
_LONGEST_PAUSE = 2 * _MINUTE
_BACKGROUND_TRIES = 3


class MetronUnavailable(Exception):
    """Metron gave no answer. The text tells a person why and what to do."""


class MetronRefused(MetronUnavailable):
    """Metron takes no more requests for ``seconds``."""

    def __init__(self, seconds):
        self.seconds = seconds
        if seconds < 2 * _MINUTE:
            text = "Try again in %d seconds." % math.ceil(seconds)
        elif seconds < 2 * 60 * _MINUTE:
            text = "Try again in %d minutes." % math.ceil(seconds / _MINUTE)
        else:
            text = "Try again in %d hours, or turn off Metron search in Settings to use ComicVine." % math.ceil(
                seconds / 60 / _MINUTE
            )
        super().__init__("Metron takes no more requests from your account for now. " + text)


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


class _Budget:
    """What Metron said last. Requests are numbered, because answers can come in another order."""

    def __init__(self):
        self._lock = threading.Lock()
        self._thread = threading.local()
        self._sent = 0
        self._answered = 0
        self._answered_at = 0.0
        self._left = None
        self._refused_until = 0.0

    def sending(self):
        """The number of a request that goes out now."""
        number = getattr(self._thread, "spare", None)
        self._thread.spare = None
        if number is None:
            with self._lock:
                self._sent += 1
                number = self._sent
        return number

    def answered(self, number, headers, status):
        counts = [_number(headers.get("X-RateLimit-%s-Remaining" % scope)) for scope in ("Burst", "Sustained")]
        counts = [count for count in counts if count is not None]
        with self._lock:
            if counts and number > self._answered:
                self._answered, self._answered_at, self._left = number, time.monotonic(), min(counts)
        if status == 429:
            self.refused(_number(headers.get("Retry-After")))

    def refused(self, seconds):
        seconds = min(seconds, _DAY) if seconds and seconds > 0 else _MINUTE
        with self._lock:
            self._refused_until = max(self._refused_until, time.monotonic() + seconds)

    def refused_for(self):
        """Seconds until Metron takes requests again, 0 when it does."""
        return max(0.0, self._refused_until - time.monotonic())

    def _is_low(self):
        if self._left is None or time.monotonic() - self._answered_at >= _MINUTE:
            return False
        return self._left - (self._sent - self._answered) <= RESERVE

    def seconds_until_spare(self):
        with self._lock:
            pause = self._answered_at + _MINUTE - time.monotonic() if self._is_low() else 0.0
        return max(pause, self.refused_for())

    @contextmanager
    def spare(self):
        """Whether one request can go out without taking from the reserve. It is counted at once."""
        if self.refused_for():
            yield False
            return
        with self._lock:
            is_free = not self._is_low()
            if is_free:
                self._sent += 1
                self._thread.spare = self._sent
        try:
            yield is_free
        finally:
            self._thread.spare = None


_budget = _Budget()


def watch(api):
    """Read what each answer to this mokkari client says about the limit."""
    send = getattr(api, "_execute_http_request", None)
    if send is None:
        logger.fdebug("[METRON] This mokkari does not show Metron's answers, so only refusals are noticed")
        return api

    def counted(*args, **kwargs):
        number = _budget.sending()
        response = send(*args, **kwargs)
        _budget.answered(number, response.headers, response.status_code)
        return response

    api._execute_http_request = counted
    return api


def spare():
    return _budget.spare()


def ask(call):
    """``call()``, or MetronRefused. Nothing is sent before the time Metron named has passed."""
    from mokkari.exceptions import RateLimitError

    seconds = _budget.refused_for()
    if seconds:
        raise MetronRefused(seconds)
    try:
        return call()
    except Exception as e:
        if isinstance(e, RateLimitError):
            _budget.refused(e.retry_after)
        seconds = _budget.refused_for()
        if seconds:
            raise MetronRefused(seconds) from e
        raise


def ask_in_background(call):
    """``ask`` for work nobody watches: it waits, and leaves the reserve alone."""
    for tries_left in reversed(range(_BACKGROUND_TRIES)):
        while seconds := _budget.seconds_until_spare():
            if seconds > _LONGEST_PAUSE:
                raise MetronRefused(seconds)
            logger.fdebug("[METRON] Waiting %d seconds for Metron's request limit" % math.ceil(seconds))
            if pacing.stopped_within(seconds):
                raise pacing.Stopping("Comicarr is stopping")
        try:
            return ask(call)
        except MetronRefused:
            if not tries_left:
                raise
