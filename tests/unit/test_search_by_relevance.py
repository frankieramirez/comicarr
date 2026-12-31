#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""ComicVine answers a search by ID, oldest entry first, and only with titles that contain every word.

A search by relevance must never be worse than that order, which a search without ``sort`` still gives:
its first page has every series of ComicVine's first page, the others are the same, and nothing is asked
more often. On top it puts the series called what was typed."""

from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

from comicarr.app.core import runtime
from comicarr.app.metadata import rate_limiter
from comicarr.app.search import mb
from comicarr.app.search.service import find_comic

VOLUME = (
    "<volume><id>%d</id><name>%s</name><start_year>%s</start_year><count_of_issues>%d</count_of_issues>"
    "<publisher><id>1</id><name>%s</name></publisher><first_issue><id>7</id><name>One</name>"
    "<issue_number>1</issue_number></first_issue><site_detail_url>https://cv.example/%d/</site_detail_url></volume>"
)


class FakeComicVine:
    """Finds each word inside the title, in the order of the IDs, which follow the years."""

    def __init__(self):
        self.series = []
        self.asked = []
        self.fail = lambda number: None

    def add(self, name, year, issues=5, publisher="Example House"):
        self.series.append((len(self.series) + 1, name, year, issues, publisher))
        return str(len(self.series))

    def fill(self, name, count, first_year, last_year):
        for n in range(count):
            self.add("%s Special %d" % (name, n), first_year + n * (last_year - first_year + 1) // count)

    def get(self, url, **_kwargs):
        query = parse_qs(urlparse(url).query)
        offset, limit = int(query["offset"][0]), int(query["limit"][0])
        newest_first = query.get("sort") == ["id:desc"]
        words = [word.lower() for word in query["filter"][0].replace("name:", "").split(",")]
        self.asked.append((" ".join(words) + (" from the newest" if newest_first else ""), offset, limit))
        failure = self.fail(len(self.asked))
        if failure:
            return failure
        found = [row for row in self.series if all(word in row[1].lower() for word in words)]
        if newest_first:
            found.reverse()
        volumes = "".join(
            VOLUME % (n, name.replace("&", "&amp;"), year, issues, publisher, n)
            for n, name, year, issues, publisher in found[offset : offset + limit]
        )
        answer = (
            "<response><status_code>1</status_code><number_of_total_results>%d</number_of_total_results>"
            "<results>%s</results></response>" % (len(found), volumes)
        )
        return SimpleNamespace(status_code=200, content=answer.encode())


@pytest.fixture
def comicvine(monkeypatch):
    fake = FakeComicVine()
    config = SimpleNamespace(
        COMICVINE_API="example",
        CV_PARALLEL_PAGINATION=False,
        CV_SKIP_IMPRINT_VALIDATION=True,
        CV_VERIFY=True,
        IGNORED_PUBLISHERS=["Ignored Press"],
        USE_METRON_SEARCH=False,
    )
    state = runtime.current()
    monkeypatch.setattr(state, "config", config)
    monkeypatch.setattr(state, "cv_url", "https://cv.example/api/")
    monkeypatch.setattr(state, "cv_session", fake)
    monkeypatch.setattr(state, "cv_rate_limiter", rate_limiter.ComicVineRateLimiter(calls_per_second=1e9))
    monkeypatch.setattr(mb, "listLibrary", lambda: {})
    mb._listings.clear()
    mb._found.clear()
    yield fake
    mb._listings.clear()
    mb._found.clear()


def ask(name, limit=20, offset=0, sort="relevance", **kwargs):
    return find_comic(SimpleNamespace(config=None), name, limit=limit, offset=offset, sort=sort, **kwargs)


def as_before(name, **kwargs):
    """What ComicVine has there, in its own order."""
    return ask(name, sort=None, **kwargs)


def ids(answer):
    return [row["comicid"] for row in answer["results"]]


def refused(_number):
    return SimpleNamespace(status_code=420, content=b"slow down")


def test_series_called_so_come_on_top_and_cost_one_request(comicvine):
    comicvine.fill("Harbor", 60, 1960, 1999)
    comicvine.add("The Old Harbor", 1999)
    short = comicvine.add("Harbor", 2003, issues=6)
    long = comicvine.add("THE HARBOR!", 2010, issues=50)

    answer = ask("harbor")

    assert ids(answer) == [long, short] + [str(n) for n in range(1, 21)]
    assert answer["pagination"] == {"total": 63, "limit": 20, "offset": 0, "returned": 22}
    assert not {"sorting", "loosened", "looked_through"} & set(answer)
    ask("harbor", offset=20)
    ask("harbor", offset=80)
    assert comicvine.asked == [("harbor", 0, 100)]


@pytest.mark.parametrize("read", [None, 300, 1100])
@pytest.mark.parametrize("limit", [20, 30, 50, 100])
@pytest.mark.parametrize("total", [1, 20, 99, 100, 101, 203, 455])
def test_no_page_has_fewer_right_series_than_comicvines_own(comicvine, total, limit, read):
    for n in range(total):
        # Every seventh is called so, every fifth is of an ignored publisher.
        name = "Harbor" if n % 7 == 3 else "Harbor %d" % n
        comicvine.add(name, 1940 + n // 6, issues=n % 40, publisher="Ignored Press" if n % 5 == 0 else "Example House")
    for offset in range(0, total + limit, limit):
        before = as_before("harbor", limit=limit, offset=offset)
        comicvine.asked.clear()
        now = ask("harbor", limit=limit, offset=offset, **({"read": read} if read and not offset else {}))
        if offset:
            assert now == before
            assert len(comicvine.asked) <= 1
        else:
            by_id = {row["comicid"]: row for row in now["results"]}
            assert len(by_id) == len(now["results"]) <= 2 * limit
            assert [by_id.get(row["comicid"]) for row in before["results"]] == before["results"]
            # The rows that are not called so keep their order.
            assert [row for row in now["results"] if row["name"] != "Harbor"] == [
                row for row in before["results"] if row["name"] != "Harbor"
            ]
            assert now["pagination"]["total"] == before["pagination"]["total"]
            assert read or len(comicvine.asked) == 1


def test_nothing_more_is_read_until_someone_asks(comicvine):
    first = comicvine.add("Harbor", 1940, issues=700)
    comicvine.fill("Harbor", 700, 1941, 2020)
    new = comicvine.add("Harbor", 2021, issues=12)

    for _ in range(3):
        answer = ask("harbor")
        assert ids(answer)[0] == first and new not in ids(answer)
        assert answer["looked_through"] == 100 and "sorting" not in answer
    assert comicvine.asked == [("harbor", 0, 100)]

    for _ in range(3):
        answer = ask("harbor", read=300)
        assert ids(answer)[:3] == [first, new, "2"]
        assert answer["looked_through"] == 300
    assert comicvine.asked[1:] == [("harbor from the newest", 0, 100), ("harbor from the newest", 100, 100)]

    assert "looked_through" not in ask("harbor", read=10**9)
    assert len(comicvine.asked) == 8


def test_no_more_than_eleven_requests_for_one_search(comicvine):
    comicvine.fill("Harbor", 2000, 1941, 2020)
    assert "looked_through" not in ask("harbor", read=10**9)
    assert len(comicvine.asked) == 11


def test_a_year_that_finds_nothing_is_left_out(comicvine):
    comicvine.fill("Harbor", 640, 1940, 2014)
    wanted = comicvine.add("Harbor", 2016, issues=9)
    near = comicvine.add("Harbor", 2018, issues=90)
    comicvine.fill("Harbor", 60, 2018, 2020)
    assert as_before("harbor 2016")["results"] == []
    comicvine.asked.clear()

    answer = ask("harbor 2016")

    assert answer["loosened"] == {"name": "harbor"}
    assert ids(answer)[:2] == [wanted, near]
    assert comicvine.asked == [("harbor 2016", 0, 100), ("harbor from the newest", 0, 100)]
    # The other pages are of the same list, from the same end.
    found = [comicid for offset in range(0, 720, 20) for comicid in ids(ask("Harbor (2016)", offset=offset))]
    assert sorted(set(found), key=int) == [str(n) for n in range(1, 703)]


def test_an_older_year_is_read_from_the_oldest_and_further_when_asked(comicvine):
    comicvine.fill("Harbor", 150, 1940, 1949)
    wanted = comicvine.add("Harbor", 1950)
    comicvine.fill("Harbor", 700, 1951, 2020)
    assert ids(ask("harbor 1950"))[0] == "1"
    assert ids(ask("harbor 1950", read=300))[0] == wanted
    assert comicvine.asked == [("harbor 1950", 0, 100), ("harbor", 0, 100), ("harbor", 100, 100), ("harbor", 200, 100)]


def test_a_search_with_an_older_year_reads_further_on_its_own(comicvine):
    comicvine.fill("Harbor", 150, 1940, 1949)
    old = comicvine.add("Harbor", 1950)
    comicvine.fill("Harbor", 700, 1951, 2020)
    new = comicvine.add("Harbor", 2021)
    assert ids(ask("harbor", read=300))[0] == new
    assert ids(ask("harbor 1950", read=300))[0] == old
    assert ids(ask("harbor", read=300))[0] == new


@pytest.mark.parametrize(
    "typed, title, asked",
    [
        ("salt and stone", "Salt & Stone", ["salt stone"]),
        ("the salt road", "Salt Road", ["salt road"]),
        ("saltman", "Salt-Man", ["salt man"]),
        ("xmen", "X-Men", ["x men"]),
        ("saltman 1999", "Saltman", ["saltman"]),
        ("the saltwoman 1999", "Salt-Woman", ["saltwoman", "salt woman"]),
        ("the salt+stone", "Salt+Stone", ["salt+stone"]),
    ],
)
def test_other_spellings_find_the_title(comicvine, typed, title, asked):
    comicvine.add("Unrelated", 2000)
    wanted = comicvine.add(title, 1999)
    answer = ask(typed)
    assert ids(answer) == [wanted]
    assert answer["loosened"]["name"] == asked[-1]
    assert [words for words, _offset, _limit in comicvine.asked] == [typed, *asked]


@pytest.mark.parametrize("typed", ["the harbor", "harbor day 2016", "harbor and sea"])
def test_a_search_that_finds_something_is_not_repeated(comicvine, typed):
    comicvine.add("The Harbor Sea Island", 1990)
    comicvine.add("Harbor Day 2016: Boats", 2016)
    comicvine.add("Harbor", 1991)
    before = as_before(typed)
    assert before["results"]
    comicvine.asked.clear()
    assert ask(typed) == before
    assert comicvine.asked == [(typed, 0, 100)]


def test_with_half_of_the_hour_used_no_search_costs_more_than_before(comicvine):
    comicvine.add("Harbor", 2016)
    limiter = runtime.current().cv_rate_limiter
    for _ in range(100):
        limiter.acquire()
    assert limiter.used_in_last_hour() == 100
    before = as_before("harbor 2016")
    comicvine.asked.clear()
    assert ask("harbor 2016") == before
    assert comicvine.asked == [("harbor 2016", 0, 100)]


def test_requests_older_than_an_hour_do_not_count(monkeypatch):
    clock = [5000.0]
    monkeypatch.setattr(rate_limiter.time, "monotonic", lambda: clock[0])
    limiter = rate_limiter.ComicVineRateLimiter(calls_per_second=1e9)
    for _ in range(3):
        limiter.acquire()
        clock[0] += 1800
    assert limiter.used_in_last_hour() == 1


def test_a_refused_repeat_is_as_before(comicvine):
    comicvine.add("Harbor", 1990)
    before = as_before("harbor 2016")
    comicvine.fail = lambda number: refused(number) if number == 3 else None
    assert ask("harbor 2016") == before
    assert ids(ask("harbor 2016")) == ["1"]


def test_a_refused_search_says_so_as_before_and_can_be_repeated(comicvine):
    comicvine.add("Old Harbor", 1980)
    comicvine.add("Harbor", 1990)
    comicvine.fail = refused
    assert ask("harbor") == as_before("harbor")
    assert "request limit is used up" in ask("harbor")["error"]
    assert len(comicvine.asked) == 3
    comicvine.fail = lambda _number: None
    assert ids(ask("harbor")) == ["2", "1"]


def test_a_refusal_while_reading_further_loses_nothing(comicvine):
    comicvine.fill("Harbor", 700, 1941, 2020)
    new = comicvine.add("Harbor", 2021)
    first = ask("harbor")
    comicvine.fail = lambda number: refused(number) if number in (2, 4) else None
    assert "request limit is used up" in ask("harbor", read=300)["error"]
    assert ask("harbor") == first
    answer = ask("harbor", read=300)
    assert ids(answer)[0] == new and answer["looked_through"] == 200


def test_an_answer_with_missing_rows_is_not_kept(comicvine):
    comicvine.fill("Harbor", 50, 1941, 2020)
    whole = comicvine.get

    def cut(url, **kwargs):
        answer = whole(url, **kwargs)
        return SimpleNamespace(status_code=200, content=answer.content.replace(b">50</number", b">90</number"))

    comicvine.get = cut
    assert len(ask("harbor")["results"]) == 20
    comicvine.get = whole
    assert ask("harbor")["pagination"]["total"] == 50


def test_the_added_rows_cost_no_imprint_check(comicvine, monkeypatch):
    comicvine.fill("Harbor", 30, 1941, 1980)
    comicvine.add("Harbor", 1990)
    monkeypatch.setattr(mb, "_checks_imprint", lambda _publisher: True)
    checked = []
    monkeypatch.setattr(mb, "_check_imprint", lambda row: checked.append(row["comicid"]) or dict(row, imprint="Dock"))
    answer = ask("harbor")
    assert checked == [str(n) for n in range(1, 21)]
    assert [row["imprint"] for row in answer["results"]] == [None] + ["Dock"] * 20
    # Nor do the rows of a repeated search, which ComicVine did not have for these words.
    assert ask("harbor 2016")["loosened"]
    assert len(checked) == 20


def test_the_lists_of_the_year_sorts_stay(comicvine):
    comicvine.fill("Harbor", 60, 1940, 2020)
    ask("harbor", sort="start_year:desc")
    while "sorting" in ask("harbor", sort="start_year:desc"):
        pass
    for n in range(8):
        ask("harbor special %d" % n)
    comicvine.asked.clear()
    assert ids(ask("harbor", sort="start_year:desc"))[0] == "60"
    assert comicvine.asked == []


@pytest.mark.parametrize("sort", [None, "name:asc", "start_year:desc", "count_of_issues:asc"])
def test_other_orders_do_not_change(comicvine, sort):
    comicvine.fill("Harbor", 30, 1940, 2020)
    comicvine.add("Harbor", 2021, issues=5)
    assert len(ask("harbor", sort=sort)["results"]) == 20
    assert comicvine.asked[0][2] == 20
    assert ask("harbor 2021", sort=sort)["results"] == []
    assert not mb._found
