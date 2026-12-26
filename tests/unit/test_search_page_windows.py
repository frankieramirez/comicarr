#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Metron and MyAnimeList searches return the page that was asked for, and
totals that keep the next page reachable at every page size."""

from collections import OrderedDict
from types import SimpleNamespace

import pytest

from comicarr.app.core import runtime
from comicarr.app.manga import myanimelist
from comicarr.app.metadata import metron


@pytest.mark.parametrize(
    "limit, offset, expected",
    [(20, 0, range(0, 20)), (20, 20, range(20, 40)), (50, 50, range(50, 70)), (100, 0, range(0, 70))],
)
def test_metron_search_returns_the_requested_page(monkeypatch, limit, offset, expected):
    # Like mokkari: every match from Metron's page ``page`` (30 a page) to the last one.
    matches = [
        SimpleNamespace(id=n, display_name="Example %d (2020)" % n, year_began=2020, issue_count=1, volume=1)
        for n in range(70)
    ]
    api = SimpleNamespace(series_list=lambda params: matches[(params.get("page", 1) - 1) * 30 :])
    monkeypatch.setattr(runtime.current(), "metron_api", api, raising=False)
    monkeypatch.setattr(metron, "listLibrary", lambda: {})
    monkeypatch.setattr(metron, "_backfill_images", lambda comiclist: None)

    found = metron.search_series("Example", limit=limit, offset=offset)

    assert [row["comicid"] for row in found["results"]] == ["metron-%d" % n for n in expected]
    assert found["pagination"] == {"total": 70, "limit": limit, "offset": offset, "returned": len(expected)}


@pytest.mark.parametrize("has_next, total", [(True, 101), (False, 97)])
def test_mal_total_keeps_the_next_page_when_entries_are_filtered_out(monkeypatch, has_next, total):
    # Three of the 50 entries are novels, which the search leaves out.
    entries = [
        {"node": {"id": n, "title": "Example %d" % n, "media_type": "novel" if n < 4 else "manga"}}
        for n in range(1, 51)
    ]
    answer = {"data": entries, "paging": {"next": "https://api.example/next"} if has_next else {}}
    monkeypatch.setattr(myanimelist, "_make_request", lambda *_args, **_kwargs: answer)
    monkeypatch.setattr(myanimelist, "listLibrary", lambda: {}, raising=False)

    found = myanimelist.search_manga("Example", limit=50, offset=50)

    assert found["pagination"] == {"total": total, "limit": 50, "offset": 50, "returned": 47}


def _metron_with_covers(monkeypatch):
    matches = [
        SimpleNamespace(id=n, display_name="Example %d (2020)" % n, year_began=2020, issue_count=1, volume=1)
        for n in range(70)
    ]
    asked = []

    def issues_list(params):
        asked.append(params["series_id"])
        return [SimpleNamespace(image="https://static.example/%s.jpg" % params["series_id"])]

    api = SimpleNamespace(series_list=lambda params: matches, issues_list=issues_list)
    monkeypatch.setattr(runtime.current(), "metron_api", api, raising=False)
    monkeypatch.setattr(metron, "listLibrary", lambda: {})
    monkeypatch.setattr(metron, "_IMAGE_CACHE", OrderedDict())
    return asked


def test_metron_search_looks_up_at_most_20_new_covers(monkeypatch):
    asked = _metron_with_covers(monkeypatch)

    first = metron.search_series("Example", limit=50, offset=0)["results"]
    second = metron.search_series("Example", limit=50, offset=0)["results"]

    assert [bool(row["comicimage"]) for row in first] == [True] * 20 + [False] * 30
    assert [bool(row["comicimage"]) for row in second] == [True] * 40 + [False] * 10
    assert sorted(asked, key=int) == [str(n) for n in range(40)]


def test_metron_covers_go_to_the_first_rows_of_a_sorted_page(monkeypatch):
    _metron_with_covers(monkeypatch)

    found = metron.search_series("Example", limit=50, offset=0, sort="name_desc")["results"]

    assert [bool(row["comicimage"]) for row in found] == [True] * 20 + [False] * 30


def test_metron_covers_known_to_be_missing_leave_room_for_others(monkeypatch):
    _metron_with_covers(monkeypatch)
    for n in range(20):
        metron._cache_image(str(n), None)

    found = metron.search_series("Example", limit=50, offset=0)["results"]

    assert [bool(row["comicimage"]) for row in found] == [False] * 20 + [True] * 20 + [False] * 10
