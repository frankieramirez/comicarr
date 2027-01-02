#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Fair in-memory scheduling for durable search commands."""

from __future__ import annotations

import queue
from collections import OrderedDict, deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from itertools import chain
from typing import Any

from comicarr.app.core import pacing

INTERACTIVE = "interactive"
NEW_ISSUE = "new_issue"
ROUTINE = "routine"
RECOVERY = "recovery"
LATER = "later"
CONTROL = "control"

_SOMEONE_WAITS: ContextVar[Callable[[], bool] | None] = ContextVar("someone_waits", default=None)


class GaveWay(BaseException):
    """An automatic search stopped between two requests, for a search that a person asked for.

    It is not an ``Exception``, so nothing on the way out takes it for a failed search.
    """


@contextmanager
def giving_way(someone_waits: Callable[[], bool] | None) -> Iterator[None]:
    """Let the search inside stop in its next pause once *someone_waits* says so."""
    token = _SOMEONE_WAITS.set(someone_waits)
    try:
        yield
    finally:
        _SOMEONE_WAITS.reset(token)


def pause_before_request(seconds: float) -> None:
    """Wait as an indexer asks for, or raise ``GaveWay``. Nothing is half done here."""
    someone_waits = _SOMEONE_WAITS.get()
    if someone_waits is None:
        pacing.wait(seconds)
        return
    while seconds > 0:
        if someone_waits():
            raise GaveWay
        pacing.wait(min(1, seconds))
        seconds -= 1


class _RunTurns:
    """Searches grouped by run, one search from each run in turn.

    A one-issue search is its own run, so it waits for one search of a long
    run instead of all of them. Order inside a run is first in, first out.
    """

    def __init__(self) -> None:
        self._runs: OrderedDict[Any, deque] = OrderedDict()

    def __len__(self) -> int:
        return sum(len(items) for items in self._runs.values())

    def __bool__(self) -> bool:
        return bool(self._runs)

    def __iter__(self) -> Iterator[Any]:
        return chain.from_iterable(self._runs.values())

    def append(self, item: Any) -> None:
        self._runs.setdefault(item.get("run_id"), deque()).append(item)

    def appendleft(self, item: Any) -> None:
        run_id = item.get("run_id")
        self._runs.setdefault(run_id, deque()).appendleft(item)
        self._runs.move_to_end(run_id, last=False)

    def popleft(self) -> Any:
        run_id, items = next(iter(self._runs.items()))
        item = items.popleft()
        if items:
            self._runs.move_to_end(run_id)
        else:
            del self._runs[run_id]
        return item

    def pop_first(self, wanted: Callable[[Any], bool]) -> Any:
        """Take the item of the first run whose next item is *wanted*, or return None."""
        for run_id, items in self._runs.items():
            if wanted(items[0]):
                item = items.popleft()
                if not items:
                    del self._runs[run_id]
                return item
        return None


class FairSearchQueue(queue.Queue):
    """Favor operator work without indefinitely starving durable recovery.

    ``NEW_ISSUE`` is for issues that just came out. They do not wait behind the rest of a backlog.
    ``LATER`` is for searches that nobody waits for. They run when nothing else is left.
    """

    def __init__(self, maxsize: int = 0, *, interactive_burst: int = 3):
        self.interactive_burst = max(1, int(interactive_burst))
        super().__init__(maxsize=maxsize)

    def _init(self, _maxsize: int) -> None:
        # A restart puts every unfinished search in RECOVERY, so runs take turns there too.
        self.queue = {
            INTERACTIVE: _RunTurns(),
            NEW_ISSUE: deque(),
            ROUTINE: deque(),
            RECOVERY: _RunTurns(),
            LATER: deque(),
            CONTROL: deque(),
        }
        self._interactive_streak = 0
        self._non_recovery_streak = 0

    def _priority(self, item: Any) -> str:
        if item == "exit":
            return CONTROL
        if isinstance(item, dict):
            value = str(item.get("queue_priority") or ROUTINE).strip().lower()
            if value in {INTERACTIVE, NEW_ISSUE, ROUTINE, RECOVERY, LATER}:
                return value
        return ROUTINE

    def _qsize(self) -> int:
        return sum(len(items) for items in self.queue.values())

    def _put(self, item: Any) -> None:
        self.queue[self._priority(item)].append(item)

    def put_back(self, item: Any) -> None:
        """Queue a search that gave way ahead of the others of its kind, so it does not lose its turn."""
        with self.mutex:
            self.queue[self._priority(item)].appendleft(item)
            self.unfinished_tasks += 1
            self.not_empty.notify()

    def _get(self) -> Any:
        if self.queue[CONTROL]:
            return self.queue[CONTROL].popleft()

        has_background = bool(self.queue[NEW_ISSUE] or self.queue[ROUTINE] or self.queue[RECOVERY])
        if self.queue[RECOVERY] and self._non_recovery_streak >= self.interactive_burst:
            self._interactive_streak = 0
            self._non_recovery_streak = 0
            return self.queue[RECOVERY].popleft()
        if self.queue[INTERACTIVE] and (self._interactive_streak < self.interactive_burst or not has_background):
            self._interactive_streak += 1
            self._non_recovery_streak += 1
            return self.queue[INTERACTIVE].popleft()
        for priority in (NEW_ISSUE, ROUTINE, RECOVERY, INTERACTIVE, LATER):
            if self.queue[priority]:
                self._interactive_streak = 0
                if priority == RECOVERY:
                    self._non_recovery_streak = 0
                else:
                    self._non_recovery_streak += 1
                return self.queue[priority].popleft()
        raise queue.Empty

    def get_during_hold(self) -> Any:
        """Take ``exit`` or a search that does not wait for a provider's rate limit, or return None."""
        with self.mutex:
            if self.queue[CONTROL]:
                return self.queue[CONTROL].popleft()
            return self.queue[INTERACTIVE].pop_first(lambda item: item.get("skips_hold"))

    def someone_waits(self, besides: str | None = None) -> bool:
        """Whether a search that a person started for one issue is in the queue. One for *besides* does not count."""
        with self.mutex:
            return any(item.get("skips_hold") and item["issueid"] != besides for item in self.queue[INTERACTIVE])

    def waiting(self) -> set:
        """``(run_id, entity_type, issue id)`` of every search no worker has taken yet."""
        with self.mutex:
            items = [item for lane in self.queue.values() for item in lane if isinstance(item, dict)]
        return {(item.get("run_id"), item.get("entity_type"), item.get("issueid")) for item in items}

    def unfinished_runs(self) -> set:
        """The run of every waiting search that goes before ``LATER``."""
        with self.mutex:
            lanes = [lane for priority, lane in self.queue.items() if priority != LATER]
            return {item.get("run_id") for lane in lanes for item in lane if isinstance(item, dict)}
