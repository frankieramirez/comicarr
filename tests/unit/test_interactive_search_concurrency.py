#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""An Interactive Search (review) pass runs beside a background search."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from comicarr.app.core import runtime
from comicarr.app.core.locks import ThreadSafeLock
from comicarr.app.search import engine as search
from comicarr.app.search.evaluation import EvaluationSession

ISSUE = {
    "ComicID": "comic-1",
    "ComicName": "Example Series",
    "IssueID": "issue-1",
    "Issue_Number": "1",
    "IssueDate": "2026-01-01",
    "ReleaseDate": "2026-01-01",
    "DigitalDate": "2026-01-01",
}
SERIES = {
    "ComicID": "comic-1",
    "ComicName": "Example Series",
    "ComicName_Filesafe": "Example_Series",
    "ComicYear": "2026",
    "ComicPublisher": "Example",
    "AlternateSearch": None,
    "UseFuzzy": None,
    "ComicVersion": None,
    "TorrentID_32P": None,
    "Type": "Print",
    "Corrected_Type": None,
    "IgnoreType": 0,
    "AllowPacks": 0,
    "ContentType": "comic",
    "ContentKindSetBy": None,
}


@pytest.fixture
def background_search(monkeypatch):
    """A real search lock, held the way the background queue holds it."""

    monkeypatch.setattr(
        runtime.current(),
        "config",
        SimpleNamespace(
            EXTRA_NEWZNABS=[],
            EXTRA_TORZNABS=[],
            ENABLE_DDL=True,
            ENABLE_GETCOMICS=True,
            ENABLE_EXTERNAL_SERVER=False,
            NEWZNAB=False,
            ENABLE_TORRENT_SEARCH=False,
            ENABLE_TORRENTS=False,
        ),
    )
    lock = ThreadSafeLock()
    lock.acquire()
    real_acquire, real_release = lock.acquire, lock.release

    def acquire(*args, **kwargs):
        # Fail instead of hanging if a search blocks on the held lock.
        assert not lock.locked(), "search lock taken while already held"
        return real_acquire(*args, **kwargs)

    monkeypatch.setattr(lock, "acquire", MagicMock(side_effect=acquire))
    monkeypatch.setattr(lock, "release", MagicMock(side_effect=real_release))
    monkeypatch.setattr(runtime.current(), "search_lock", lock)
    monkeypatch.setattr(search, "_search_source_for_issue", MagicMock(return_value=(ISSUE, "want", False)))
    monkeypatch.setattr(search.db, "select_one", MagicMock(return_value=SERIES))
    search_init = MagicMock(return_value=({"status": False}, None))
    monkeypatch.setattr(search, "search_init", search_init)
    return lock, search_init


def test_review_search_runs_while_a_background_search_holds_the_lock(background_search):
    lock, search_init = background_search

    search.searchforissue("issue-1", manual=True, evaluator=EvaluationSession(review=True))

    search_init.assert_called_once()
    lock.acquire.assert_not_called()
    lock.release.assert_not_called()
    assert lock.locked()


def test_review_search_leaves_the_background_lock_held_on_every_exit(background_search, monkeypatch):
    lock, search_init = background_search

    monkeypatch.setattr(search.configured, "log_that_exception", MagicMock())
    search_init.side_effect = RuntimeError("provider exploded")
    search.searchforissue("issue-1", manual=True, evaluator=EvaluationSession(review=True))
    search_init.assert_called_once()

    missing = MagicMock(return_value=(None, None, None))
    monkeypatch.setattr(search, "_search_source_for_issue", missing)
    search.searchforissue("issue-1", manual=True, evaluator=EvaluationSession(review=True))
    missing.assert_called_once()

    lock.acquire.assert_not_called()
    lock.release.assert_not_called()
    assert lock.locked()


def test_other_searches_still_report_in_progress_while_the_lock_is_held(background_search):
    lock, search_init = background_search

    assert search.searchforissue("issue-1", manual=True) == {"status": "IN PROGRESS"}
    search_init.assert_not_called()
    lock.acquire.assert_not_called()
    lock.release.assert_not_called()


def test_other_searches_take_the_lock_and_release_it_once(background_search):
    lock, search_init = background_search
    lock.release()
    lock.release.reset_mock()
    held = []
    search_init.side_effect = lambda *args, **kwargs: held.append(lock.locked()) or ({"status": False}, None)

    search.searchforissue("issue-1", manual=True)

    assert held == [True]
    lock.acquire.assert_called_once()
    lock.release.assert_called_once()
    assert not lock.locked()
