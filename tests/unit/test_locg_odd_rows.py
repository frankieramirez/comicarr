#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A release list that cannot be read is a failed read, so the saved week and the backup sources are used."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

from comicarr.app.common import configured
from comicarr.app.core import runtime
from comicarr.app.weekly import locg, pull_list


def _release(number, **changes):
    row = {
        "series": "Harbor Lights",
        "alias": None,
        "issue": str(number),
        "publisher": "Lantern Press",
        "shipdate": "2026-07-29",
        "coverdate": "2026-09-01",
        "comicid": "9001",
        "issueid": str(number),
        "weeknumber": "30",
        "link": None,
        "year": "2026",
        "volume": "1",
        "seriesyear": "2026",
        "type": "Print",
    }
    row.update(changes)
    return {key: value for key, value in row.items() if value != "missing"}


@pytest.fixture
def answer(monkeypatch):
    """Let Walksoftly answer with this body and status 200."""
    monkeypatch.setattr(runtime.current(), "user_agent", "Comicarr/1.0.0 (comicarr)")
    monkeypatch.setattr(runtime.current(), "backend_status_ws", "up", raising=False)
    config = SimpleNamespace(IGNORED_PUBLISHERS=None, ALT_PULL=2, CACHE_DIR="/tmp")
    monkeypatch.setattr(runtime.current(), "config", config)

    def give(body):
        response = requests.Response()
        response.status_code = 200
        response._content = (body if isinstance(body, str) else json.dumps(body)).encode()
        monkeypatch.setattr(locg.requests, "get", MagicMock(return_value=response))

    return give


@pytest.mark.parametrize(
    "odd",
    [
        _release(2, issue=None),
        _release(2, series=None),
        _release(2, alias="missing"),
        _release(2, publisher="missing"),
        {},
        [],
        None,
        "Harbor Lights",
    ],
)
@pytest.mark.parametrize("place", [0, 1, 2])
def test_a_list_with_a_release_that_cannot_be_read_is_a_failed_read(answer, odd, place):
    releases = [_release(1), _release(3)]
    answer(releases[:place] + [odd] + releases[place:])
    store = MagicMock()

    assert locg.locg(weeknumber="30", year="2026", store=store) == {"status": "failure"}
    assert runtime.current().backend_status_ws == "down"
    store.assert_not_called()


def test_odd_values_that_can_be_stored_stay_on_the_list(answer):
    answer([_release(1, issue="", publisher=None, shipdate=None, comicid=None, issueid=None, type=None)])
    stored = []

    locg.locg(weeknumber="30", year="2026", store=lambda pull, *week: stored.extend(pull))

    assert len(stored) == 1


@pytest.mark.parametrize(
    "body", ["<html><title>Just a moment...</title></html>", "", '[{"series": "Har', '{"error": "maintenance"}', "null"]
)
def test_a_page_that_is_no_release_list_is_a_failed_read(answer, body):
    answer(body)
    store = MagicMock()

    assert locg.locg(weeknumber="30", year="2026", store=store) == {"status": "failure"}
    assert runtime.current().backend_status_ws == "down"
    store.assert_not_called()


@pytest.mark.parametrize(
    "body", ["<html><title>Just a moment...</title></html>", [_release(1), _release(2, issue=None)]]
)
@pytest.mark.parametrize("saved", [False, True])
def test_the_job_goes_on_with_saved_rows_and_backup_sources(answer, monkeypatch, body, saved):
    answer(body)
    asked, matched = [], []
    weeks = {"weeknumber": 30, "year": 2026, "prev_weeknumber": 29, "prev_year": 2026}
    monkeypatch.setattr(configured, "weekly_info", lambda: weeks)
    monkeypatch.setattr(pull_list.db, "select_one", lambda *query: {"SHIPDATE": "20260723"})
    monkeypatch.setattr(pull_list.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(pull_list, "_weekly_pull_has_data", lambda week, year: saved)
    monkeypatch.setattr(
        pull_list, "_pull_from_backup", lambda week, year: asked.append(week) or {"status": "success", "source": "x"}
    )
    monkeypatch.setattr(pull_list, "new_pullcheck", lambda week, *rest, **options: matched.append(week))

    assert pull_list.pullit()["status"] == "success"
    assert asked == ([30] if saved else [29, 30])
    assert matched == [29, 30]


def test_a_release_of_an_ignored_publisher_is_not_read(answer):
    runtime.current().config.IGNORED_PUBLISHERS = ["Tidewater"]
    answer([_release(1), _release(2, publisher="Tidewater", issue=None)])
    stored = []

    result = locg.locg(weeknumber="30", year="2026", store=lambda pull, *week: stored.extend(pull))

    assert (result["status"], [row["issue"] for row in stored]) == ("success", ["1"])
