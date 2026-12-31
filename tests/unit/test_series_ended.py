#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""When the pages show a series as Ended. The column itself never holds that word."""

import datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import insert, select

from comicarr.app.core import db, runtime
from comicarr.app.core.context import get_context
from comicarr.app.core.security import require_session
from comicarr.app.core.tables import comics, metadata
from comicarr.app.series import router, service
from comicarr.app.series.service import with_shown_status


def _shown(**values):
    row = {"ComicID": "1", "Status": "Active", "ContentType": "comic", "ForceContinuing": 0, "ComicPublished": None}
    return with_shown_status([{**row, **values}])[0]["Status"]


def _days_ago(days):
    return (datetime.date.today() - datetime.timedelta(days=days)).isoformat()


@pytest.mark.parametrize(
    "days, status", [(-40, "Active"), (20, "Active"), (330, "Active"), (430, "Ended"), (9000, "Ended")]
)
def test_a_comic_ends_a_year_after_its_last_issue(days, status):
    assert _shown(LatestDate=_days_ago(days)) == status


@pytest.mark.parametrize("date", [None, "", "0000-00-00", "Unknown", "Unknown date", "2024", "24-06-01"])
def test_a_comic_without_a_date_goes_on(date):
    assert _shown(LatestDate=date) == "Active"


@pytest.mark.parametrize("published, status", [("Ended", "Ended"), ("Continuing", "Active"), (None, "Active")])
def test_a_manga_ends_when_its_source_says_so(published, status):
    assert _shown(ContentType="manga", ComicPublished=published, LatestDate="2015-01-01") == status


@pytest.mark.parametrize("stored", ["Paused", "Loading", "Error"])
def test_every_other_status_stays(stored):
    assert _shown(Status=stored, LatestDate="1995-01-01") == stored


def test_a_series_that_is_kept_going_by_hand_goes_on():
    assert _shown(ForceContinuing=1, LatestDate="1995-01-01") == "Active"


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    metadata.create_all(db.get_engine())
    row = {"ComicName": "x", "ComicSortName": "x", "Status": "Active", "ContentType": "comic", "ComicPublished": "P"}
    with db.get_engine().begin() as conn:
        conn.execute(
            insert(comics),
            [
                {**row, "ComicID": "old", "LatestDate": "1995-06-01"},
                {**row, "ComicID": "new", "LatestDate": _days_ago(20)},
                {**row, "ComicID": "stopped", "LatestDate": "1995-06-01", "Status": "Paused"},
            ],
        )
    yield SimpleNamespace(config=None)
    db.shutdown_engine()


def test_the_web_shows_it_and_everything_else_goes_on_with_active(library):
    app = FastAPI()
    app.include_router(router.router)
    app.dependency_overrides[require_session] = lambda: None
    app.dependency_overrides[get_context] = lambda: library
    client = TestClient(app)
    shown = {"old": "Ended", "new": "Active", "stopped": "Paused"}
    stored = {**shown, "old": "Active"}

    listed = client.get("/api/series").json()
    paged = client.get("/api/series", params={"limit": 10}).json()["comics"]
    opened = [client.get("/api/series/" + comic_id).json()["comic"][0] for comic_id in shown]
    for rows in (listed, paged, opened):
        assert {row["ComicID"]: row["Status"] for row in rows} == shown
        assert not {"ComicPublished", "ForceContinuing"} & set(rows[0])

    # MCP, Interactive Search and the paged queries read these.
    assert {row["ComicID"]: row["Status"] for row in service.list_comics(library)} == stored
    assert service.get_comic_detail(library, "old")["comic"][0]["Status"] == "Active"
    assert len(service.list_matching_comics(library, status="Active")) == 2
    with db.get_engine().connect() as conn:
        assert dict(conn.execute(select(comics.c.ComicID, comics.c.Status)).tuples().all()) == stored
