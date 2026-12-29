#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A story arc issue marked as read is still owned, or still missing (#1815)."""

from types import SimpleNamespace

import pytest
from sqlalchemy import insert, select

from comicarr.app.core import runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import issues, metadata, storyarcs
from comicarr.app.storyarcs import queries, service


@pytest.fixture(autouse=True)
def _arc(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(CACHE_DIR=str(tmp_path / "cache")))
    shutdown_engine()
    monkeypatch.delenv("DATABASE_URL", raising=False)
    metadata.create_all(get_engine())
    # Read with a file of its own, read with its file in the library, read
    # without any file, and never read.
    rows = [
        ("A1", "I1", "Read", "/library/Example 001.cbz"),
        ("A2", "I2", "Read", None),
        ("A3", "I3", "Read", None),
        ("A4", "I4", "Skipped", None),
    ]
    with get_engine().begin() as conn:
        conn.execute(
            insert(storyarcs),
            [
                {
                    "StoryArcID": "ARC1",
                    "CV_ArcID": "55555",
                    "StoryArc": "Example Event",
                    "ComicName": "Example",
                    "IssueNumber": key[-1],
                    "IssueArcID": key,
                    "IssueID": issue,
                    "ReadingOrder": int(key[-1]),
                    "Status": status,
                    "Location": location,
                }
                for key, issue, status, location in rows
            ],
        )
        conn.execute(insert(issues), [{"IssueID": "I2", "Status": "Downloaded"}, {"IssueID": "I3", "Status": "Wanted"}])
    yield
    shutdown_engine()


def _statuses():
    with get_engine().connect() as conn:
        return dict(conn.execute(select(storyarcs.c.IssueArcID, storyarcs.c.Status)).all())


def test_read_issues_count_as_owned_only_when_their_file_is_there():
    assert queries.get_arc_stats("ARC1")["Have"] == 2


def test_unread_brings_back_the_status_from_before():
    for key in ("A1", "A2", "A3"):
        assert service.set_issue_status(key, "Unread") == {"success": True}

    assert _statuses() == {"A1": "Downloaded", "A2": "Downloaded", "A3": "Wanted", "A4": "Skipped"}
    assert service.set_issue_status("missing", "Unread")["status_code"] == 404


def test_wanting_the_whole_arc_leaves_read_issues_alone():
    queries.want_all_issues("ARC1")

    assert _statuses() == {"A1": "Read", "A2": "Read", "A3": "Read", "A4": "Wanted"}


def test_the_saved_picture_is_found(tmp_path):
    assert service.arc_image("55555") is None
    folder = tmp_path / "cache" / "storyarcs"
    folder.mkdir(parents=True)
    (folder / "55555-banner.jpg").write_bytes(b"picture")

    assert service.arc_image("55555") == str(folder / "55555-banner.jpg")
    assert service.arc_image("../55555") is None
