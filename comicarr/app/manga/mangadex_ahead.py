#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""MangaDex answers that a library import reads before the adds that need them.

An add asks MangaDex for the details of its series, for the chapter list and for
the highest chapter, one after the other. ``ImportReads`` asks for the details of
up to 100 waiting series in one request, and has the other two read for the next
series while one is being added. It sends the add's own requests, at the pace all
MangaDex requests share, and the add takes the answers in place of asking.

What is missing, failed or in doubt is not kept, so the add asks for it as it
does without this module. That includes a series that is the only one waiting.
"""

import threading
import time

from comicarr.app.common import series_kind
from comicarr.app.core import logger, pacing, runtime
from comicarr.app.manga import mangadex
from comicarr.app.manga.duplicates import find_existing_manga_series

# MangaDex takes no more IDs in one request.
_SERIES_PER_REQUEST = 100
# Series read while another is being added, and the pages of 100 chapters held for each.
_SERIES_AHEAD = 2
_MOST_PAGES = 5
# This many series in a row with a failed request end the reading ahead.
_MOST_FAILURES = 2
# MangaDex may have refused a request for coming too soon. The add asks again after this.
_REST_SECONDS = 2
_MOST_AGE = 900


def add_ended():
    """The add that ``ImportReads.prepare`` made ready is over, or did not begin."""
    mangadex.use_answers(None)
    runtime.current().series_add_resumes = False


def _waiting_series():
    """The IDs of the MangaDex series that library imports still have to add, in order."""
    from comicarr.app.acquisition.runs import RunLedger

    items = RunLedger().list_recoverable_items("add")
    waiting = [item["entity_id"] for item in items if item["state"] == "accepted"]
    return [i for i in dict.fromkeys(waiting) if series_kind.provider_of(i) is series_kind.SeriesProvider.MANGADEX]


def _usable(manga):
    """Whether a series in a shared answer holds what the answer for it alone would."""
    attributes, relationships = manga.get("attributes"), manga.get("relationships")
    if manga.get("type") != "manga" or not isinstance(attributes, dict) or not isinstance(relationships, list):
        return False
    expanded = [r for r in relationships if r.get("type") in ("cover_art", "author", "artist")]
    # The add names the first author, and nothing documents the order of several.
    authors = [r for r in expanded if r["type"] == "author"]
    return bool(attributes.get("title")) and len(authors) < 2 and all(r.get("attributes") for r in expanded)


def _shared_details(manga_ids):
    """``{ID: details}`` of the series MangaDex answered for; empty when the answer is in doubt."""
    answer = mangadex._make_request(
        "/manga",
        {
            "ids[]": manga_ids,
            "limit": _SERIES_PER_REQUEST,
            "includes[]": ["cover_art", "author", "artist"],
            # Without this MangaDex leaves some series out.
            "contentRating[]": list(mangadex.CONTENT_RATING_MAP),
        },
    )
    if not answer or answer.get("result") != "ok":
        return {}
    rows = answer["data"]
    found = {manga["id"]: manga for manga in rows}
    if not answer["total"] == len(rows) == len(found) or not found.keys() <= set(manga_ids):
        logger.warn("[MANGADEX] Reading the series of the import one by one: other series than the ones asked for")
        return {}
    return {manga_id: manga for manga_id, manga in found.items() if _usable(manga)}


class _Reading:
    """One piece of work on a thread that a stop of Comicarr does not wait for."""

    def __init__(self, work):
        self.result = None
        self._work = work
        self._done = threading.Event()
        try:
            runtime.current().background_workers.start(self._run, name="MANGADEX-AHEAD", daemon=True, drain=False)
        except RuntimeError as e:
            logger.warn("[MANGADEX] Could not read ahead: %s" % e)
            self._done.set()

    def _run(self):
        try:
            self.result = self._work()
        finally:
            self._done.set()

    def wait(self):
        """False when Comicarr stops first."""
        while not self._done.wait(0.1):
            if runtime.current().stopping.is_set():
                return False
        return True


class _Series:
    """The answers read for one waiting series."""

    def __init__(self, manga_id, details):
        self._id = manga_id
        self._wanted = True
        self._mal_id = str(mangadex._links(details["attributes"]).get("mal") or "")
        self.answers = {mangadex.request_key(*mangadex.details_request(manga_id)): {"result": "ok", "data": details}}
        self.reading = None

    def start(self):
        comicid = series_kind.add_prefix(self._id, series_kind.SeriesProvider.MANGADEX)
        # The add refuses a series that is in the library already, and then asks for nothing more.
        if self.reading is None and not find_existing_manga_series(
            comic_id=comicid, mal_id=self._mal_id, mangadex_id=self._id
        ):
            self.reading = _Reading(self._read)

    def drop(self):
        self._wanted = False

    def _ask(self, request):
        if not self._wanted or runtime.current().stopping.is_set():
            return None
        answer = mangadex._make_request(*request)
        if not answer or answer.get("result") != "ok":
            return None
        self.answers[mangadex.request_key(*request)] = answer
        return answer

    def _read(self):
        """Whether every request was answered."""
        include_unavailable = mangadex.include_unavailable_metadata()
        for offset in range(0, _MOST_PAGES * 100, 100):
            page = self._ask(
                mangadex.chapters_request(self._id, offset=offset, include_unavailable_metadata=include_unavailable)
            )
            if page is None:
                return False
            if offset + 100 >= page.get("total", 0) or not page.get("data"):
                break
        return self._ask(mangadex.aggregate_request(self._id)) is not None


class ImportReads:
    """What the import worker has read ahead. Only that worker calls it."""

    def __init__(self):
        self._batch = {}  # ID: its _Series, or None when its add asks for everything itself
        self._read_at = 0
        self._failures = 0

    def forget(self):
        for series in self._batch.values():
            if series:
                series.drop()
        self._batch = {}

    def prepare(self, comicid):
        """Give this thread the answers for the add of ``comicid``, and have the next series read.

        False when Comicarr is stopping, or MangaDex wants a pause. The add must not begin
        then, and the worker comes back to it after the single adds that wait.
        """
        ctx = runtime.current()
        mangadex.use_answers(None)
        if ctx.stopping.is_set():
            return False
        if series_kind.provider_of(comicid) is not series_kind.SeriesProvider.MANGADEX:
            return True
        if self._must_pause():
            return False
        if comicid not in self._batch or time.monotonic() - self._read_at > _MOST_AGE:
            if not self._read_batch(comicid):
                return False
        while next(iter(self._batch)) != comicid:
            series = self._batch.pop(next(iter(self._batch)))
            if series:
                series.drop()
        series = self._batch[comicid]
        if series and self._failures < _MOST_FAILURES:
            for following in list(self._batch.values())[: 1 + _SERIES_AHEAD]:
                if following:
                    following.start()
        if series:
            if series.reading:
                if not series.reading.wait():
                    return False
                if series.reading.result:
                    self._failures = 0
                elif self._must_pause():
                    return False
                else:
                    self._failures += 1
                    if pacing.stopped_within(_REST_SECONDS):
                        return False
            mangadex.use_answers(series.answers)
        # The import is in the run ledger, so the next start repeats an add that a stop cuts off.
        ctx.series_add_resumes = True
        return True

    def _read_batch(self, comicid):
        self.forget()
        self._failures = 0
        waiting = _waiting_series()
        first = waiting.index(comicid) if comicid in waiting else len(waiting)
        ids = waiting[first : first + _SERIES_PER_REQUEST] or [comicid]
        self._read_at = time.monotonic()
        self._batch = dict.fromkeys(ids)
        if len(ids) > 1:
            manga_ids = {series_kind.strip_prefix(i): i for i in ids}
            reading = _Reading(lambda: _shared_details(list(manga_ids)))
            if not reading.wait():
                self._batch = {}
                return False
            for manga_id, details in (reading.result or {}).items():
                self._batch[manga_ids[manga_id]] = _Series(manga_id, details)
            if not reading.result and (self._must_pause() or pacing.stopped_within(_REST_SECONDS)):
                return False
        return True

    @staticmethod
    def _must_pause():
        """Whether MangaDex wants no requests now. Waits a moment of that time, as the worker calls again."""
        pause = mangadex.import_pause()
        if pause:
            pacing.stopped_within(min(pause, 1))
        return pause > 0


import_reads = ImportReads()
