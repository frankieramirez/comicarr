#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""POST /series/issues/bulk-status does per id what PUT /series/issues/{id}/status does."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import StaticPool

from comicarr.app.core import db
from comicarr.app.core.context import AppContext, get_context
from comicarr.app.core.security import require_session
from comicarr.app.core.tables import annuals, comics, issues, metadata, storyarcs
from comicarr.app.series.router import MAX_BULK_IDS, router

URL = "/api/series/issues/bulk-status"
IDS = ["i-1", "missing", "i-2", "a-1", "both", "a-deleted", "i-3"]


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_session] = lambda: "alice"
    app.dependency_overrides[get_context] = lambda: AppContext(config=SimpleNamespace())
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def new_library(monkeypatch):
    def build():
        engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        issues.create(engine)
        annuals.create(engine)
        with engine.begin() as conn:
            for row in (
                {"IssueID": "i-1", "Status": "Downloaded", "Location": "one.cbz"},
                {"IssueID": "i-2", "Status": "Skipped", "AcquisitionIntent": "skipped"},
                {"IssueID": "i-3", "Status": "Wanted", "AcquisitionIntent": "wanted"},
                {"IssueID": "both", "Status": "Wanted"},
                {"IssueID": "untouched", "Status": "Wanted"},
            ):
                conn.execute(issues.insert().values(ComicID="c-1", **row))
            for row in (
                {"IssueID": "a-1", "Status": "Wanted"},
                {"IssueID": "both", "Status": "Downloaded"},
                {"IssueID": "a-deleted", "Status": "Wanted", "Deleted": 1},
            ):
                conn.execute(annuals.insert().values(ComicID="c-1", **row))
        monkeypatch.setattr(db, "get_engine", lambda: engine)
        return engine

    return build


def _rows(engine):
    with engine.connect() as conn:
        return [
            [dict(row._mapping) for row in conn.execute(select(table).order_by(table.c.IssueID))]
            for table in (issues, annuals)
        ]


@pytest.mark.parametrize("entity_type", [None, "issue", "annual"])
@pytest.mark.parametrize("status", ["Wanted", "skipped", "Ignored", "Archived"])
def test_bulk_leaves_the_same_rows_and_errors_as_one_put_per_issue(client, new_library, status, entity_type):
    body = {"status": status, "entity_type": entity_type}

    engine = new_library()
    singles = [client.put("/api/series/issues/%s/status" % issue_id, json=body) for issue_id in IDS]
    expected_rows = _rows(engine)

    engine = new_library()
    response = client.post(URL, json={"ids": IDS, **body})

    assert response.status_code == 200
    assert _rows(engine) == expected_rows
    payload = response.json()
    assert [row["id"] for row in payload["results"]] == IDS
    assert [row["success"] for row in payload["results"]] == [single.status_code == 200 for single in singles]
    assert [row.get("error") for row in payload["results"]] == [single.json().get("detail") for single in singles]
    assert payload["total"] == len(IDS)
    assert payload["updated"] == sum(row["success"] for row in payload["results"]) > 0


def test_skipping_the_wanted_list_in_bulk_writes_what_one_unqueue_per_issue_wrote(client, new_library):
    """The Wanted page skips in bulk with entity_type "issue"; ids shared with other rows stay safe."""
    shared = ("both", "leftover", "orphan")

    def library():
        engine = new_library()
        metadata.create_all(engine)
        with engine.begin() as conn:
            conn.execute(comics.insert().values(ComicID="c-1", ComicName="Series"))
            # What an old re-want left behind under an annual's id, and an issue without its series.
            conn.execute(issues.insert().values(IssueID="leftover", Status="Wanted"))
            conn.execute(issues.insert().values(IssueID="orphan", ComicID="gone", Status="Wanted"))
            conn.execute(annuals.update().values(Status="Wanted", Deleted=0))
            conn.execute(annuals.insert().values(IssueID="leftover", ComicID="c-1", Status="Wanted", Deleted=0))
            conn.execute(
                storyarcs.insert(), [{"IssueArcID": key, "IssueID": key, "Status": "Wanted"} for key in shared]
            )
        return engine

    def everything(engine):
        with engine.connect() as conn:
            return _rows(engine) + [[tuple(row) for row in conn.execute(select(storyarcs))]]

    def wanted(**params):
        return [row["IssueID"] for row in client.get("/api/wanted", params=params).json()["issues"]]

    engine = library()
    listed = wanted(limit=50, offset=0)
    # The leftover row is never listed, so its id cannot reach the bulk request.
    assert sorted(listed) == ["both", "i-3", "untouched"]
    for issue_id in listed:
        assert client.put("/api/series/issues/%s/unqueue" % issue_id).status_code == 200
    expected = everything(engine)

    engine = library()
    payload = client.post(URL, json={"ids": listed, "status": "Skipped", "entity_type": "issue"}).json()

    assert payload["updated"] == len(listed)
    assert everything(engine) == expected
    assert wanted(limit=50, offset=0) == []


def test_a_full_batch_is_one_transaction(client, new_library):
    engine = new_library()
    ids = ["n-%d" % number for number in range(MAX_BULK_IDS)]
    with engine.begin() as conn:
        conn.execute(issues.insert(), [{"IssueID": issue_id, "ComicID": "c-2"} for issue_id in ids])
    commits, selects = [], []
    event.listen(engine, "commit", lambda _conn: commits.append(1))
    event.listen(
        engine,
        "before_cursor_execute",
        lambda _conn, _cursor, sql, *_rest: selects.append(sql) if sql.startswith("SELECT") else None,
    )

    payload = client.post(URL, json={"ids": ids, "status": "Wanted", "entity_type": "issue"}).json()

    assert payload["updated"] == MAX_BULK_IDS
    assert len(commits) == 1
    assert len(selects) == 1


def test_a_write_error_midway_applies_nothing(client, new_library):
    engine = new_library()
    before = _rows(engine)
    updates = []

    @event.listens_for(engine, "before_cursor_execute")
    def fail_second_update(_conn, _cursor, sql, *_rest):
        if sql.startswith("UPDATE"):
            updates.append(sql)
            if len(updates) == 2:
                raise OperationalError(sql, {}, Exception("database is locked"))

    response = client.post(URL, json={"ids": ["i-1", "i-2", "i-3"], "status": "Ignored"})

    assert response.status_code == 500
    assert len(updates) == 2
    assert _rows(engine) == before


@pytest.mark.parametrize(
    ("body", "status_code", "detail"),
    [
        ({"status": "Wanted"}, 400, "Missing ids array"),
        ({"ids": [], "status": "Wanted"}, 400, "Missing ids array"),
        ({"ids": ["i-1", ""], "status": "Wanted"}, 422, "All IDs must be non-empty strings"),
        (
            {"ids": ["i-1"] * (MAX_BULK_IDS + 1), "status": "Wanted"},
            422,
            "Maximum %d IDs per bulk operation" % MAX_BULK_IDS,
        ),
        ({"ids": ["i-1"]}, 400, "Missing status"),
        (
            {"ids": ["i-1"], "status": "Downloaded"},
            400,
            "status must be one of: archived, ignored, skipped, wanted",
        ),
        (
            {"ids": ["i-1"], "status": "Wanted", "entity_type": "story_arc"},
            400,
            "entity_type must be 'issue' or 'annual'",
        ),
    ],
)
def test_a_bad_request_is_refused_before_any_write(client, new_library, body, status_code, detail):
    engine = new_library()
    before = _rows(engine)

    response = client.post(URL, json=body)

    assert (response.status_code, response.json()["detail"]) == (status_code, detail)
    assert _rows(engine) == before


def test_only_unknown_ids_is_an_answer_not_an_http_error(client, new_library):
    new_library()
    response = client.post(URL, json={"ids": ["missing"], "status": "Wanted"})
    assert response.status_code == 200
    assert response.json() == {
        "success": False,
        "updated": 0,
        "total": 1,
        "results": [{"id": "missing", "success": False, "error": "Issue not found: missing"}],
    }


def test_requires_a_session():
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_context] = lambda: AppContext(config=SimpleNamespace())
    response = TestClient(app, raise_server_exceptions=False).post(URL, json={"ids": ["i-1"], "status": "Wanted"})
    assert response.status_code == 401
