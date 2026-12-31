#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""This week is the reader's week, also while the server is on another day."""

import datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from comicarr.app.common import dates
from comicarr.app.core.context import get_context
from comicarr.app.core.security import require_session
from comicarr.app.dashboard import router as dashboard_router
from comicarr.app.storyarcs import router as arc_router
from comicarr.app.storyarcs import service as arc_service
from comicarr.app.weekly import router as weekly_router
from comicarr.app.weekly import service as weekly_service


@pytest.fixture
def client():
    app = FastAPI()
    for module in (weekly_router, arc_router, dashboard_router):
        app.include_router(module.router)
    app.dependency_overrides[require_session] = app.dependency_overrides[get_context] = lambda: None
    return TestClient(app)


@pytest.fixture
def server_day(monkeypatch):
    """Put the server on a day, and read no list."""

    def put(day):
        class Day(datetime.date):
            @classmethod
            def today(cls):
                return cls.fromisoformat(day)

        clock = SimpleNamespace(date=Day, timedelta=datetime.timedelta)
        monkeypatch.setattr(weekly_service, "datetime", clock)
        monkeypatch.setattr(dates, "datetime", clock)

    monkeypatch.setattr(weekly_service.weekly_queries, "get_weekly_releases", lambda *_week: [])
    monkeypatch.setattr(weekly_service, "_ensure_week", lambda _window: "stored")
    monkeypatch.setattr(weekly_service, "_reread_future_week", lambda *_a: False)
    monkeypatch.setattr(weekly_service, "_manga_week", lambda _window: None)
    monkeypatch.setattr(weekly_service, "_annotate", lambda rows: rows)
    monkeypatch.setattr(arc_service, "_library_releases", lambda *_a: [])
    monkeypatch.setattr(
        arc_service.arc_queries,
        "get_upcoming",
        lambda week, year, include_downloaded=False: [{"IssueID": "%s-%s" % (year, int(week)), "Status": "Wanted"}],
    )
    monkeypatch.setattr(arc_service, "_attention_reasons", dict)
    return put


SATURDAY, SUNDAY = "2026-10-17", "2026-10-18"
# server, reader, week and year, its Sunday, weeks from the reader's own
DAYS = [
    (SATURDAY, SATURDAY, ("41", "2026"), "2026-10-11"),
    (SATURDAY, SUNDAY, ("42", "2026"), "2026-10-18"),
    (SUNDAY, SATURDAY, ("41", "2026"), "2026-10-11"),
    # New Year: 1 and 2 January 2027 are still in the last week of 2026.
    ("2026-12-31", "2027-01-01", ("52", "2026"), "2026-12-27"),
    ("2027-01-01", "2026-12-31", ("52", "2026"), "2026-12-27"),
    ("2027-01-02", "2027-01-03", ("1", "2027"), "2027-01-03"),
    ("2027-01-03", "2027-01-02", ("52", "2026"), "2026-12-27"),
    # A clock that is days off is not a time zone.
    (SATURDAY, "2026-10-20", ("41", "2026"), "2026-10-11"),
    (SATURDAY, "1970-01-01", ("41", "2026"), "2026-10-11"),
    (SATURDAY, "9999-12-31", ("41", "2026"), "2026-10-11"),
]


@pytest.mark.parametrize("server, reader, week, start", DAYS)
def test_releases_and_home_open_on_the_readers_week(client, server_day, server, reader, week, start):
    server_day(server)

    shown = client.get("/api/weekly", params={"today": reader}).json()
    assert (shown["week"], shown["year"], shown["start"], shown["offset"]) == (*week, start, 0)

    issue = "%s-%s" % (week[1], week[0])
    assert client.get("/api/upcoming", params={"today": reader}).json()[0]["IssueID"] == issue
    home = client.get("/api/dashboard/upcoming", params={"today": reader}).json()
    assert home["releases"][0]["IssueID"] == issue


@pytest.mark.parametrize("server", [SATURDAY, SUNDAY])
def test_without_a_date_the_server_decides(client, server_day, server):
    """A page that was open during an upgrade, and other programs."""
    server_day(server)
    week = "41" if server == SATURDAY else "42"
    assert client.get("/api/weekly").json()["week"] == week
    assert client.get("/api/upcoming").json()[0]["IssueID"] == "2026-" + week


@pytest.mark.parametrize(
    "server, reader, link, offset",
    [
        (SATURDAY, SUNDAY, ("42", "2026"), 0),
        (SATURDAY, SUNDAY, ("41", "2026"), -1),
        (SUNDAY, SATURDAY, ("42", "2026"), 1),
        ("2027-01-02", "2027-01-03", ("52", "2026"), -1),
        # The furthest week ahead that the reader's own page links to.
        (SATURDAY, SUNDAY, ("46", "2026"), 4),
    ],
)
def test_a_link_to_a_week_keeps_its_week_and_is_named_from_the_readers_day(
    client, server_day, server, reader, link, offset
):
    server_day(server)
    params = {"week": link[0], "year": link[1], "today": reader}

    shown = client.get("/api/weekly", params=params).json()

    assert (shown["week"], shown["year"], shown["offset"]) == (*link, offset)
    assert client.get("/api/upcoming", params=params).json()[0]["IssueID"] == "%s-%s" % (link[1], link[0])


def test_text_that_is_no_date_is_refused(client, server_day):
    server_day(SATURDAY)
    assert client.get("/api/weekly", params={"today": "tomorrow"}).status_code == 422
