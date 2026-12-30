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

An indexer that reports a limit, stops answering properly or suddenly finds
nothing any more brings the steady pace back for all of them for a day. After a
limit or an error the search queue also waits, but never longer than until about
the moment the steady pace would have got this far. So a backlog misses no
search that a slower start would have made, and does not take longer than at the
steady pace. A search that a person asked for does not wait.

Some indexers may answer with nothing instead of a limit. After a suspicious run
of empty answers the last search that had releases is sent once more. When that
finds nothing either, it counts as a limit.
"""

import math
import threading
import time
from dataclasses import dataclass

from comicarr.app.config.registry import REGISTRY
from comicarr.app.core import logger
from comicarr.app.search.failures import UNREACHABLE_TTL_SECONDS

ALLOWANCE = 300
STEADY_SECONDS = REGISTRY["SEARCH_DELAY"].default
GAP_SECONDS = REGISTRY["SEARCH_DELAY"].minimum
STEADY_SECONDS_AFTER_LIMIT = 86400
# The steady pace is a little slower than one search per search delay, so an
# indexer that allows 60 an hour needs the wait to last slightly longer.
HOLD_MARGIN_SECONDS = 600
# A run of answers without a release counts as a sign of a silent ban when the
# answers before it make it this unlikely. A few made-up empty answers keep the
# first finds from setting the expectation.
UNLIKELY = 1e-7
ASSUMED_EMPTY = 10
# A fast indexer gets a search that had releases again when so many of its answers in
# a row were empty that about this many of them should have had some.
CHECK_AFTER_MISSING = 2
# Asking during a ban can make it longer, so such an indexer is left alone this long.
BAN_SECONDS = 3600

HOLD_REASON = "waiting for a search provider that refuses searches or does not answer"


@dataclass
class _Pace:
    # When the steady pace would have refilled the allowance, and when it would have
    # sent what the queue has sent so far. All times are monotonic.
    due: float
    caught_up: float
    steady_until: float = 0
    limited_at: float = -math.inf
    hold_deadline: float = 0
    held_at: float = -math.inf
    hold_until: float = 0
    # Whether its last answer was proper. An indexer that was not asked yet counts as working.
    answered: bool = True
    # Answers up to the last one with a release, those with a release, and those since.
    known: int = 0
    found: int = 0
    empty: int = 0
    # How many of those had passed at the last check.
    checked: int = 0
    # Whether its last pause was the short one, and the last search it had releases for.
    fast: bool = False
    known_search: str | None = None


_paces = {}
_steady_until = 0
_backlog_resumed = False
_lock = threading.Lock()


def backlog_resumed():
    """Remember that the queue goes on with searches from before a restart, which may have started fast."""
    global _backlog_resumed
    _backlog_resumed = True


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
            due = now + full - min(full, max(0, refilled))
            # Without a backlog from before the restart, a wait for the steady pace has nothing to catch up.
            pace = _paces[key] = _Pace(due=due, caught_up=due if _backlog_resumed else now)
        ahead = max(0, pace.due - now)
        fast = now >= max(pace.steady_until, _steady_until) and ahead <= (ALLOWANCE - 1) * STEADY_SECONDS
        pace.due = now + ahead + STEADY_SECONDS
        pace.caught_up = max(now, pace.caught_up) + STEADY_SECONDS
        pace.fast = fast
    return GAP_SECONDS if fast else pause


def can_hold(key):
    """Whether the queue would wait if this indexer answers with a rate limit now."""
    now = time.monotonic()
    with _lock:
        pace = _paces.get(key)
        return pace is not None and (now < pace.hold_deadline or now >= pace.limited_at + STEADY_SECONDS_AFTER_LIMIT)


def _slow_down(now):
    """Restore the steady pace everywhere, also for an indexer that was not asked yet.

    If the others raced on, the backlog would be over before this one answers again.
    """
    global _steady_until
    _steady_until = now + STEADY_SECONDS_AFTER_LIMIT


def limited(key, provider, retry_after):
    """Keep the steady pace everywhere for a day after a rate limit, and hold the queue while a wait can help."""
    now = time.monotonic()
    with _lock:
        pace = _paces.get(key)
        if pace is None:
            return
        if now >= pace.limited_at + STEADY_SECONDS_AFTER_LIMIT:
            pace.limited_at = now
            pace.hold_deadline = max(now, pace.caught_up) + HOLD_MARGIN_SECONDS
        _slow_down(now)
        if now + retry_after > pace.hold_deadline:
            # The indexer refuses for longer. Let the steady pace catch up, so that
            # the others are not asked for more of the backlog without it than before.
            pace.hold_until = max(pace.hold_until, pace.hold_deadline - HOLD_MARGIN_SECONDS)
        else:
            # Waits double, because a daily limit often comes without a time to wait.
            wait = max(retry_after, STEADY_SECONDS, now - pace.limited_at)
            pace.held_at = now
            pace.hold_until = min(pace.hold_deadline, now + wait)
        wait = pace.hold_until - now
    if wait > 0:
        logger.info("[SEARCH-QUEUE] Waiting %.0f seconds for %s to answer searches again." % (wait, provider))


def failed(key, provider):
    """Treat an error like a rate limit, as it may be how an indexer objects to the pace.

    One that keeps failing after the wait is just broken. Nobody waits for it
    again, and only its own pace is steady.
    """
    now = time.monotonic()
    with _lock:
        pace = _paces.get(key)
        if pace is None:
            return
        objects = pace.answered or now < pace.hold_deadline
        pace.answered = False
        pace.steady_until = now + STEADY_SECONDS_AFTER_LIMIT
    if objects:
        limited(key, provider, UNREACHABLE_TTL_SECONDS)


def search_to_repeat(key):
    """The search that shows whether an indexer hides a ban behind empty answers, or None when there is no need."""
    with _lock:
        pace = _paces.get(key)
        if pace is None or not pace.known_search or not (pace.fast or time.monotonic() < pace.hold_deadline):
            return None
        missing = (pace.empty - pace.checked) * pace.found / (pace.known + ASSUMED_EMPTY)
        if missing < CHECK_AFTER_MISSING:
            return None
        pace.checked = pace.empty
        return pace.known_search


def banned(key, provider):
    """Treat empty answers that hide a ban like a rate limit."""
    now = time.monotonic()
    with _lock:
        pace = _paces[key]
        # The next empty answer is checked at once.
        pace.checked = -pace.known - ASSUMED_EMPTY
        first = now >= pace.limited_at + STEADY_SECONDS_AFTER_LIMIT
        longest = max(now, pace.caught_up) + HOLD_MARGIN_SECONDS - now - 1
        wait = min(BAN_SECONDS, longest) if first else STEADY_SECONDS
    logger.info("[SEARCH-QUEUE] %s has no results any more for a search that had some." % provider)
    limited(key, provider, wait)


def answered(key, provider, releases, search=None):
    """Count an answer, and restore the steady pace when an indexer suddenly finds nothing any more."""
    with _lock:
        pace = _paces.get(key)
        if pace is None:
            return
        pace.answered = True
        if releases:
            pace.known += pace.empty + 1
            pace.found += 1
            pace.empty = pace.checked = 0
            pace.known_search = search
            return
        pace.empty += 1
        usual = pace.found / (pace.known + ASSUMED_EMPTY)
        if (1 - usual) ** pace.empty >= UNLIKELY:
            return
        empty = pace.empty
        pace.known = pace.found = pace.empty = pace.checked = 0
        _slow_down(time.monotonic())
    logger.info("[SEARCH-QUEUE] %s found nothing %s times in a row. Slowing down for a day." % (provider, empty))


def holding():
    """Whether the search queue should wait before it asks any indexer."""
    now = time.monotonic()
    with _lock:
        return any(pace.hold_until > now for pace in _paces.values())


def held_since(started):
    """Whether a rate limit began a wait after *started*, even if the wait is already over."""
    with _lock:
        return any(pace.held_at >= started for pace in _paces.values())
