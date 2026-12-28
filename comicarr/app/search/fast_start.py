#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Let a backlog start fast without asking an indexer much more in a day.

At the default search delay each indexer has an allowance of ``ALLOWANCE``
searches that are ``GAP_SECONDS`` apart. It refills by one per search delay, so
24 hours hold at most that many searches above the steady pace.

An indexer that answers with an error keeps the steady pace for a day, and a
rate limit slows all of them down. The search queue also waits for that limit,
but only until about the moment the steady pace would have got this far. So a
limit that a slower start would not have met costs no search, and a backlog
does not take longer than at the steady pace.
"""

import math
import threading
import time
from dataclasses import dataclass

from comicarr.app.config.registry import REGISTRY
from comicarr.app.core import logger

ALLOWANCE = 300
STEADY_SECONDS = REGISTRY["SEARCH_DELAY"].default
GAP_SECONDS = REGISTRY["SEARCH_DELAY"].minimum
STEADY_SECONDS_AFTER_LIMIT = 86400
# The steady pace is a little slower than one search per search delay, so an
# indexer that allows 60 an hour needs the wait to last slightly longer.
HOLD_MARGIN_SECONDS = 600

HOLD_REASON = "waiting for a search provider's rate limit"


@dataclass
class _Pace:
    # When the steady pace would send the next search. All times are monotonic.
    due: float
    steady_until: float = 0
    limited_at: float = -math.inf
    hold_deadline: float = 0
    held_at: float = -math.inf
    hold_until: float = 0


_paces = {}
_lock = threading.Lock()


def next_pause(key, pause, last_search):
    """Count one search of an indexer; return the seconds it keeps from the one before."""
    if pause != STEADY_SECONDS:
        return pause
    now = time.monotonic()
    with _lock:
        pace = _paces.get(key)
        if pace is None:
            # A restart forgets the allowance, so count it as used at the last search before it.
            full = ALLOWANCE * STEADY_SECONDS
            refilled = time.time() - last_search if last_search else full
            pace = _paces[key] = _Pace(due=now + full - min(full, max(0, refilled)))
        ahead = max(0, pace.due - now)
        fast = now >= pace.steady_until and ahead <= (ALLOWANCE - 1) * STEADY_SECONDS
        pace.due = now + ahead + STEADY_SECONDS
    return GAP_SECONDS if fast else pause


def can_hold(key):
    """Whether the queue would wait if this indexer answers with a rate limit now."""
    now = time.monotonic()
    with _lock:
        pace = _paces.get(key)
        return pace is not None and (now < pace.hold_deadline or now >= pace.limited_at + STEADY_SECONDS_AFTER_LIMIT)


def limited(key, provider, retry_after):
    """Keep the steady pace everywhere for a day after a rate limit, and hold the queue while a wait can help."""
    now = time.monotonic()
    with _lock:
        pace = _paces.get(key)
        if pace is None:
            return
        if now >= pace.limited_at + STEADY_SECONDS_AFTER_LIMIT:
            pace.limited_at = now
            pace.hold_deadline = max(now, pace.due) + HOLD_MARGIN_SECONDS
        # All indexers slow down. If the others raced on, the backlog would be
        # over before this one may answer again.
        for each in _paces.values():
            each.steady_until = now + STEADY_SECONDS_AFTER_LIMIT
        if now + retry_after > pace.hold_deadline:
            return
        # Waits double, because a daily limit often comes without a time to wait.
        wait = max(retry_after, STEADY_SECONDS, now - pace.limited_at)
        pace.held_at = now
        pace.hold_until = min(pace.hold_deadline, now + wait)
        wait = pace.hold_until - now
    logger.info("[SEARCH-QUEUE] Waiting %.0f seconds for the rate limit of %s." % (wait, provider))


def keep_steady(key):
    """Keep the steady pace for a day after an error, which may be how an indexer objects to the pace."""
    with _lock:
        if key in _paces:
            _paces[key].steady_until = time.monotonic() + STEADY_SECONDS_AFTER_LIMIT


def holding():
    """Whether the search queue should wait before it asks any indexer."""
    now = time.monotonic()
    with _lock:
        return any(pace.hold_until > now for pace in _paces.values())


def held_since(started):
    """Whether a rate limit began a wait after *started*, even if the wait is already over."""
    with _lock:
        return any(pace.held_at >= started for pace in _paces.values())
