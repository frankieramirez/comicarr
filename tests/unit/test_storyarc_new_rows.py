#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The buttons of a story arc that was just added, whose rows have no status yet."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import insert, select

from comicarr.app.core import runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import annuals, comics, issues, metadata, storyarcs
from comicarr.app.series import service as series_service
from comicarr.app.storyarcs import queries, service

# What the library says about each issue of the arc. 7 is an annual, 8 and 9 are of a series it lacks.
LIBRARY = {1: "Downloaded", 2: "Archived", 3: "Skipped", 4: "Wanted", 5: "Snatched", 6: "Skipped", 7: "Downloaded"}


@pytest.fixture(autouse=True)
def _arc(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(CACHE_DIR=str(tmp_path)))
    shutdown_engine()
    monkeypatch.delenv("DATABASE_URL", raising=False)
    metadata.create_all(get_engine())
    with get_engine().begin() as conn:
        conn.execute(insert(comics), [{"ComicID": "C1", "ComicName": "Harbor", "Status": "Active"}])
        rows = [
            {
                "IssueID": "I%d" % n,
                "ComicID": "C1",
                "Status": status,
                "Issue_Number": str(n),
                "ReleaseDate": "2024-01-01",
            }
            for n, status in LIBRARY.items()
        ]
        conn.execute(insert(annuals), [rows.pop()])
        conn.execute(insert(issues), rows)
        conn.execute(insert(storyarcs), [_arc_row(n) for n in range(1, 10)])
    yield
    shutdown_engine()


def _arc_row(n, **values):
    row = {
        "StoryArcID": "ARC",
        "StoryArc": "Harbor War",
        "ComicName": "Harbor",
        "IssueNumber": str(n),
        "IssueID": "I%d" % n,
        "ComicID": {7: "C7", 8: "C8", 9: "C8"}.get(n, "C1"),
        "IssueArcID": "ARC_I%d" % n,
        "ReadingOrder": n,
        "ReleaseDate": "2024-01-01",
    }
    return row | values


def _stored():
    with get_engine().connect() as conn:
        return dict(conn.execute(select(storyarcs.c.IssueArcID, storyarcs.c.Status)).all())


def _library(n):
    with get_engine().connect() as conn:
        return conn.execute(select(issues.c.Status).where(issues.c.IssueID == "I%d" % n)).scalar()


def _shown():
    return [row["Status"] for row in service.get_arc_detail("ARC")["issues"]]


@pytest.fixture
def queued():
    """The searches that were queued, as (entity type, id)."""
    with (
        patch("comicarr.app.search.commands.waiting_searches", return_value=set()),
        patch("comicarr.app.search.commands.enqueue_search_commands", return_value=[]) as enqueue,
        patch("comicarr.app.search.commands.enqueue_search_command") as enqueue_one,
        patch.object(service, "start_background_thread", side_effect=lambda work, args, name: work(*args)),
    ):
        yield (
            lambda: (
                [(c.entity_type, c.issueid) for call in enqueue.call_args_list for c in call.args[0]]
                + [("issue", call.args[0]["issueid"]) for call in enqueue_one.call_args_list]
            )
        )


def test_the_page_shows_what_the_library_has():
    detail = service.get_arc_detail("ARC")

    assert (detail["arc"]["Have"], detail["arc"]["Total"]) == (3, 9)
    assert _shown() == list(LIBRARY.values()) + ["Skipped", "Skipped"]
    assert [(group["comic_id"], group["issue_count"]) for group in detail["missing"]] == [("C8", 2)]


def test_want_all_searches_what_is_not_there_and_nothing_else(queued):
    result = service.want_all_issues("ARC", "frankie")

    assert result["data"] == {"queued": 5, "skipped": 0}
    assert queued() == [
        ("issue", "I3"),
        ("issue", "I4"),
        ("issue", "I6"),
        ("story_arc", "ARC_I8"),
        ("story_arc", "ARC_I9"),
    ]
    assert [_library(n) for n in (1, 2, 3, 5)] == ["Downloaded", "Archived", "Wanted", "Snatched"]
    assert "Wanted" not in [_stored()["ARC_I%d" % n] for n in (1, 2, 5, 7)]


def test_marking_one_row_as_wanted_searches_it(queued):
    for n in (3, 8):
        assert service.set_issue_status("ARC_I%d" % n, "Wanted", "frankie") == {"success": True}

    assert queued() == [("issue", "I3"), ("story_arc", "ARC_I8")]
    assert _library(3) == "Wanted"


def test_marking_an_owned_row_as_wanted_leaves_it_owned(queued):
    for n in (1, 7):
        service.set_issue_status("ARC_I%d" % n, "Wanted", "frankie")

    assert queued() == []
    assert _library(1) == "Downloaded"
    assert (_shown()[0], _shown()[6]) == ("Downloaded", "Downloaded")


def test_a_skipped_row_stays_skipped():
    service.set_issue_status("ARC_I1", "Skipped")

    assert _shown()[0] == "Skipped"
    assert queries.get_arc_stats("ARC")["Have"] == 2


def test_adding_what_is_missing_wants_the_issues_of_the_new_series(queued):
    with get_engine().begin() as conn:
        conn.execute(insert(comics), [{"ComicID": "C8", "ComicName": "Ferry", "Status": "Active"}])
        conn.execute(
            insert(issues),
            [
                {"IssueID": "I8", "ComicID": "C8", "Status": "Skipped", "AcquisitionIntent": None},
                {"IssueID": "I9", "ComicID": "C8", "Status": "Skipped", "AcquisitionIntent": "skipped"},
            ],
        )

    service._want_issues_after_imports("ARC", ["C8"], "Harbor War")

    # 3 and 6 were in the library before, and somebody skipped 9 meanwhile.
    assert queued() == [("issue", "I8")]
    assert [_library(n) for n in (3, 6, 8, 9)] == ["Skipped", "Skipped", "Wanted", "Skipped"]
    assert _shown()[6] == "Downloaded"


def test_a_search_in_a_paused_series_says_so():
    with get_engine().begin() as conn:
        conn.execute(comics.update().values(Status="Paused"))

    result = series_service.preview_wanted_issue("I4", actor="frankie", session_id="s")

    assert (result["status"], result["status_code"]) == ("series_paused", 409)
