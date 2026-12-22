#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A failed download marks the row it belongs to and never inserts one."""

import pytest
from sqlalchemy import create_engine, select

import comicarr
from comicarr.app.core.tables import annuals, issues, metadata
from comicarr.app.series import queries


@pytest.fixture
def engine(monkeypatch):
    eng = create_engine("sqlite://")
    metadata.create_all(eng)
    monkeypatch.setattr(comicarr.app.core.db, "get_engine", lambda: eng)
    return eng


def _status(eng, table, issue_id):
    with eng.connect() as conn:
        rows = conn.execute(select(table.c.Status).where(table.c.IssueID == issue_id)).fetchall()
    return [row[0] for row in rows]


def test_a_failed_annual_marks_the_annual_and_adds_no_issue_row(engine):
    with engine.begin() as conn:
        conn.execute(annuals.insert(), {"IssueID": "A1", "ComicID": "C1", "Status": "Snatched"})

    assert queries.mark_issue_failed("A1") is True
    assert _status(engine, annuals, "A1") == ["Failed"]
    assert _status(engine, issues, "A1") == []


def test_a_failed_issue_marks_the_issue(engine):
    with engine.begin() as conn:
        conn.execute(issues.insert(), {"IssueID": "I1", "ComicID": "C1", "Status": "Snatched"})

    assert queries.mark_issue_failed("I1") is True
    assert _status(engine, issues, "I1") == ["Failed"]


def test_an_unknown_id_inserts_nothing(engine):
    assert queries.mark_issue_failed("missing") is False
    assert _status(engine, issues, "missing") == []
