#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.


"""POST /api/storyarcs adds an arc from arc search (#1503)."""

import asyncio
import random
import re
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from comicarr.app.core import runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.security import require_session
from comicarr.app.core.tables import metadata, storyarcs
from comicarr.app.search import mb
from comicarr.app.storyarcs import service
from comicarr.app.storyarcs.router import router as storyarcs_router


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    shutdown_engine()
    monkeypatch.delenv("DATABASE_URL", raising=False)
    metadata.create_all(get_engine())
    yield
    shutdown_engine()


def test_add_arc_starts_the_background_add(monkeypatch):
    started = {}

    def fake_start(target, kwargs, name):
        started.update(kwargs=kwargs, name=name)

    monkeypatch.setattr(service, "start_background_thread", fake_start)

    result = service.add_arc(
        {"arcid": "4045-1", "cvarcid": "4045-1", "storyarcname": "Arc", "storyarcissues": "3", "arclist": "1,1|2,2"}
    )

    assert result["success"] is True
    assert started["name"] == "StoryArcAdd"
    assert started["kwargs"]["cvarcid"] == "4045-1"
    assert started["kwargs"]["storyarcissues"] == 3


def test_route_exists_for_post():
    from comicarr.app.storyarcs.router import router

    assert any(route.path == "/api/storyarcs" and "POST" in route.methods for route in router.routes)


ARC_ISSUES = [500000 + n for n in range(40, 0, -1)]


def _answer(results, total=1, error="OK"):
    return (
        '<?xml version="1.0" encoding="utf-8"?><response><error>%s</error><limit>100</limit><offset>0</offset>'
        "<number_of_page_results>%d</number_of_page_results><number_of_total_results>%d</number_of_total_results>"
        "<status_code>1</status_code><results>%s</results></response>" % (error, total, total, results)
    ).encode()


ARC_IN_SEARCH = (
    "<story_arc><deck/><id>40615</id><name><![CDATA[Harbor War]]></name>"
    "<publisher><api_detail_url>https://cv.example/api/publisher/4010-10/</api_detail_url><id>10</id>"
    "<name><![CDATA[Harbor]]></name></publisher>"
    "<site_detail_url>https://cv.example/harbor-war/4045-40615/</site_detail_url></story_arc>"
)


class _ComicVine:
    """Answers each ComicVine request the add makes, in the API's own shape."""

    def __init__(self):
        self.urls = []
        self.arc_answer = _answer(
            "<deck/><issues>%s</issues><name><![CDATA[Harbor War]]></name>"
            % "".join(
                "<issue><api_detail_url>https://cv.example/api/issue/4000-%d/</api_detail_url><id>%d</id>"
                "<name><![CDATA[Part]]></name></issue>" % (n, n)
                for n in ARC_ISSUES
            )
        )

    def get(self, url, params=None, verify=None, timeout=None):
        self.urls.append(url)
        path = url.split("/api/", 1)[1]
        if path.startswith("story_arcs"):
            body = _answer(ARC_IN_SEARCH)
        elif path.startswith("story_arc/4045-40615/"):
            body = self.arc_answer
            if isinstance(body, Exception):
                raise body
        elif path.startswith("issues/"):
            ids = sorted(re.search(r"filter=id:([\d|]+)", path).group(1).split("|"))
            body = _answer(
                "".join(
                    "<issue><cover_date>2011-01-01</cover_date><id>%s</id><issue_number>%d</issue_number>"
                    "<name><![CDATA[Part]]></name><store_date>2011-01-05</store_date>"
                    "<volume><id>7000</id><name><![CDATA[Harbor]]></name></volume></issue>" % (issue_id, n)
                    for n, issue_id in enumerate(ids, 1)
                ),
                len(ids),
            )
        else:
            assert path.startswith("volumes/"), path
            body = _answer(
                "<volume><count_of_issues>40</count_of_issues><id>7000</id><name><![CDATA[Harbor]]></name>"
                "<publisher><id>10</id><name><![CDATA[Harbor]]></name></publisher><start_year>2011</start_year></volume>"
            )
        return SimpleNamespace(status_code=200, content=body, text=body.decode())


@pytest.fixture
def comicvine(monkeypatch, tmp_path):
    config = SimpleNamespace(
        COMICVINE_API="key123",
        ANNUALS_ON=False,
        CV_PARALLEL_PAGINATION=False,
        CV_ONLY=True,
        CV_CACHE_ENABLED=False,
        CV_VERIFY=True,
        CVAPI_RATE=2,
        CACHE_DIR=str(tmp_path / "cache"),
        PROBLEM_DATES=[],
        PROBLEM_DATES_SECONDS=0,
    )
    (tmp_path / "cache" / "storyarcs").mkdir(parents=True)
    session = _ComicVine()
    monkeypatch.setattr(runtime.current(), "config", config)
    monkeypatch.setattr(runtime.current(), "cv_url", "https://cv.example/api/")
    monkeypatch.setattr(runtime.current(), "cv_rate_limiter", MagicMock())
    monkeypatch.setattr(runtime.current(), "cv_cache", None)
    monkeypatch.setattr(runtime.current(), "cv_session", session)
    monkeypatch.setattr(service.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(service, "_arc_watchlist", lambda _arc_id: None)
    monkeypatch.setattr(service, "start_background_thread", lambda target, kwargs, name: target(**kwargs))
    return session


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(storyarcs_router)
    app.dependency_overrides[require_session] = lambda: "alice"
    return TestClient(app)


def _add_as_the_search_card_does(client):
    found = mb.findComic("harbor war", None, None, search_type="story_arc")[0]
    return client.post(
        "/api/storyarcs",
        json={
            "arcid": found["cvarcid"],
            "cvarcid": found["cvarcid"],
            "storyarcname": found["name"],
            "storyarcissues": 0,  # The card has "?" here.
            "arclist": found["arclist"] or "",
            "storyarcpublisher": found["publisher"],
            "image": None,
        },
    )


def _stored():
    with get_engine().connect() as conn:
        stmt = select(storyarcs).order_by(storyarcs.c.ReadingOrder)
        return [dict(row._mapping) for row in conn.execute(stmt)]


def test_an_arc_from_search_is_added_with_every_issue_in_order(comicvine, client, monkeypatch):
    # Whatever the random numbers are, no issue may take another one's row.
    monkeypatch.setattr(random, "randint", lambda _low, _high: 4242)

    response = _add_as_the_search_card_does(client)

    assert response.status_code == 200, response.text
    rows = _stored()
    assert [row["IssueID"] for row in rows] == [str(n) for n in ARC_ISSUES]
    assert [row["ReadingOrder"] for row in rows] == list(range(1, 41))
    assert {(row["StoryArcID"], row["StoryArc"], row["TotalIssues"], row["Publisher"]) for row in rows} == {
        ("40615", "Harbor War", "40", "Harbor")
    }


def test_adding_a_tracked_arc_again_refreshes_it(comicvine, client):
    assert _add_as_the_search_card_does(client).status_code == 200
    with get_engine().begin() as conn:
        conn.execute(update(storyarcs).where(storyarcs.c.ReadingOrder == 1).values(Manual="deleted", Status="Skipped"))
        # An arc from an older version has other row ids.
        conn.execute(update(storyarcs).where(storyarcs.c.ReadingOrder == 2).values(IssueArcID="40615_1234"))
    before = _stored()

    assert _add_as_the_search_card_does(client).status_code == 200

    assert _stored() == before


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (_answer("<issues/>"), "ComicVine lists no issues for this story arc"),
        (_answer("", 0, "Rate limit exceeded.  Slow down cowboy."), "did not return this story arc"),
        (b"<html><title>Bad gateway", "did not return this story arc"),
        (b"<html><title>Abnormal Traffic Detected", "did not return this story arc"),
        (ConnectionError("refused"), "did not return this story arc"),
    ],
    ids=["no issues", "rate limit", "broken page", "blocked", "unreachable"],
)
def test_an_arc_whose_issues_cannot_be_read_is_refused(comicvine, client, answer, reason):
    comicvine.arc_answer = answer

    response = _add_as_the_search_card_does(client)

    assert response.status_code == 400
    assert reason in response.json()["detail"]
    assert _stored() == []


def test_the_add_waits_for_comicvine_off_the_event_loop(client, monkeypatch):
    observed = []

    def add_arc(_params):
        try:
            asyncio.get_running_loop()
            observed.append("event loop")
        except RuntimeError:
            observed.append("worker thread")
        return {"success": True}

    monkeypatch.setattr(service, "add_arc", add_arc)

    assert client.post("/api/storyarcs", json={"cvarcid": "1"}).status_code == 200
    assert observed == ["worker thread"]
