#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""ComicVine answers a search by ID, oldest entry first, and only with titles that contain every word.
A search by relevance puts the series called what was typed first, with few requests."""

from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

from comicarr.app.core import runtime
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
        words = [word.lower() for word in query["filter"][0].replace("name:", "").split(",")]
        self.asked.append((" ".join(words), offset, limit))
        failure = self.fail(len(self.asked))
        if failure:
            return failure
        found = [row for row in self.series if all(word in row[1].lower() for word in words)]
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
    monkeypatch.setattr(state, "cv_rate_limiter", SimpleNamespace(acquire=lambda: None))
    monkeypatch.setattr(mb, "listLibrary", lambda: {})
    mb._listings.clear()
    yield fake
    mb._listings.clear()


def ask(name, limit=20, offset=0, sort="relevance", **kwargs):
    return find_comic(SimpleNamespace(config=None), name, limit=limit, offset=offset, sort=sort, **kwargs)


def ask_until_settled(name, **kwargs):
    for _ in range(10):
        answer = ask(name, **kwargs)
        if "sorting" not in answer:
            return answer
    raise AssertionError("the order never settled")


def ids(answer):
    return [row["comicid"] for row in answer["results"]]


def names(answer):
    return [row["name"] for row in answer["results"]]


def test_series_called_so_come_first_and_cost_one_request(comicvine):
    comicvine.fill("Harbor", 60, 1960, 1999)
    comicvine.add("The Old Harbor", 1999)
    short = comicvine.add("Harbor", 2003, issues=6)
    long = comicvine.add("HARBOR!", 2010, issues=50)

    answer = ask("harbor")

    assert ids(answer)[:2] == [long, short]
    # The others as before: titles that begin so, then the rest, oldest entry first.
    assert ids(answer)[2:] == [str(n) for n in range(1, 19)]
    assert names(ask("harbor", offset=60)) == ["Harbor Special 58", "Harbor Special 59", "The Old Harbor"]
    assert "sorting" not in answer and "loosened" not in answer
    assert answer["pagination"] == {"total": 63, "limit": 20, "offset": 0, "returned": 20}
    assert comicvine.asked == [("harbor", 0, 100)]


def test_a_well_known_title_reads_three_pages_and_no_more(comicvine):
    first = comicvine.add("Harbor", 1940, issues=700)
    comicvine.fill("Harbor", 700, 1941, 2020)
    new = comicvine.add("Harbor", 2021, issues=12)

    answer = ask("harbor")
    assert ids(answer)[0] == first and new not in ids(answer)
    assert answer["sorting"] == {"read": 100, "total": 702}
    assert ids(ask("harbor"))[:2] == [first, new]
    for _ in range(3):
        answer = ask("harbor")
        assert "sorting" not in answer
    assert comicvine.asked == [("harbor", 0, 100), ("harbor", 602, 100), ("harbor", 502, 100)]


@pytest.mark.parametrize("limit", [20, 30, 100])
@pytest.mark.parametrize("asks_once", [False, True])
@pytest.mark.parametrize("total", [100, 101, 203, 455, 1203])
def test_the_pages_hold_every_series_once(comicvine, total, asks_once, limit):
    comicvine.fill("Harbor", total, 1940, 2020)
    ask_until_settled("harbor", limit=limit, asks_once=asks_once)
    reads = len(comicvine.asked)
    assert reads == min(-(-total // 100), 1 if asks_once else 3)

    found = []
    for offset in range(0, total, limit):
        page = ask("harbor", limit=limit, offset=offset, asks_once=asks_once)
        assert page["pagination"]["total"] == total
        assert len(page["results"]) == min(limit, total - offset)
        found += ids(page)

    assert sorted(found, key=int) == [str(n) for n in range(1, total + 1)]
    # No more requests than one for each page, as before; one more where a page lies across two of ComicVine's.
    assert len(comicvine.asked) - reads <= -(-total // limit) + total // 100


def test_an_ignored_publisher_leaves_gaps_but_no_other_series_out(comicvine):
    for n in range(455):
        comicvine.add("Harbor %d" % n, 2000, publisher="Ignored Press" if n % 5 == 0 else "Example House")
    wanted = comicvine.add("Harbor", 2020)
    assert ids(ask_until_settled("harbor"))[0] == wanted
    # No page is empty, or a caller that goes on from the rows it got would not get further.
    assert len(ask("harbor", offset=240)["results"]) >= 15
    found = [comicid for offset in range(0, 456, 20) for comicid in ids(ask("harbor", offset=offset))]
    assert sorted(found, key=int) == [str(n + 1) for n in range(455) if n % 5] + [wanted]


def test_a_year_finds_the_series_of_that_year(comicvine):
    comicvine.fill("Harbor", 640, 1940, 2003)
    wanted = comicvine.add("Harbor", 2004, issues=9)
    comicvine.add("Harbor", 2005, issues=90)
    comicvine.fill("Harbor", 900, 2005, 2020)

    answer = ask("harbor 2004")
    # Nothing is called "harbor 2004", so the first answer is already for "harbor".
    assert answer["loosened"] == {"name": "harbor", "year": "2004"}
    answer = ask_until_settled("harbor 2004")
    assert ids(answer)[0] == wanted
    assert comicvine.asked[0] == ("harbor 2004", 0, 100)
    assert {asked[0] for asked in comicvine.asked[1:]} == {"harbor"}
    assert len(comicvine.asked) <= 1 + 5
    # The next page is one of the same search.
    page = ask("Harbor (2004)", offset=20)  # a new spelling of it needs no new request
    assert page["loosened"] == {"name": "Harbor", "year": "2004"}
    assert len(page["results"]) == 20 and not set(ids(page)) & set(ids(answer))


def test_a_year_stops_reading_once_its_series_is_there(comicvine):
    wanted = comicvine.add("Harbor", 1950)
    comicvine.fill("Harbor", 700, 1951, 2020)
    answer = ask("harbor 1950")
    assert ids(answer)[0] == wanted and "sorting" not in answer
    assert len(comicvine.asked) == 2


def test_the_nearest_year_comes_first(comicvine):
    near, far = comicvine.add("Harbor", 2015, issues=1), comicvine.add("Harbor", 1990, issues=99)
    assert ids(ask("harbor 2016")) == [near, far]


def test_a_year_that_is_part_of_the_titles_stays(comicvine):
    comicvine.add("Harbor", 1999)
    day = comicvine.add("Harbor Day 2016: Boats", 2016)
    called = comicvine.add("Harbor 2010", 1990)
    assert ids(ask("harbor day 2016")) == [day]
    assert ids(ask("harbor 2010")) == [called]
    assert comicvine.asked == [("harbor day 2016", 0, 100), ("harbor 2010", 0, 100)]


@pytest.mark.parametrize(
    "typed, title, asked",
    [
        ("salt and stone", "Salt & Stone", ["salt stone"]),
        ("the salt road", "Salt Road", ["salt road"]),
        ("saltman", "Salt-Man", ["salt man"]),
        ("xmen", "X-Men", ["x men"]),
        ("saltman 2012", "Saltman", ["saltman"]),
        ("the saltwoman 2012", "Salt-Woman", ["saltwoman", "salt woman"]),
    ],
)
def test_other_spellings_find_the_title(comicvine, typed, title, asked):
    comicvine.add("Unrelated", 2000)
    wanted = comicvine.add(title, 2012)
    answer = ask(typed)
    assert ids(answer) == [wanted]
    assert answer["loosened"]["name"] == asked[-1]
    assert [words for words, _offset, _limit in comicvine.asked] == [typed, *asked]


def test_titles_with_all_the_typed_words_stay_before_the_others(comicvine):
    comicvine.add("Harbor Lights", 1990)
    both = comicvine.add("The Harbor + The Sea", 2014)
    assert ids(ask("the harbor")) == [both, "1"]


def test_a_search_is_only_loosened_when_its_title_is_missing(comicvine):
    comicvine.add("Up the Harbor", 1989)
    called = comicvine.add("The Harbor", 1990)
    comicvine.add("Harbor", 1991)
    assert ids(ask("the harbor")) == [called, "1"]
    # Nor when there is nothing to leave out.
    assert ask("hrbor")["results"] == []
    assert comicvine.asked == [("the harbor", 0, 100), ("hrbor", 0, 100)]


def refused(_number):
    return SimpleNamespace(status_code=420, content=b"slow down")


def test_a_refused_search_says_so_and_can_be_repeated(comicvine):
    comicvine.add("Old Harbor", 1980)
    comicvine.add("Harbor", 1990)
    comicvine.fail = refused
    assert "request limit is used up" in ask("harbor")["error"]
    comicvine.fail = lambda _number: None
    assert ids(ask("harbor")) == ["2", "1"]


def test_a_refused_second_page_leaves_the_pager(comicvine):
    comicvine.fill("Harbor", 250, 1940, 2020)
    comicvine.fail = lambda number: refused(number) if number == 2 else None
    ask("harbor")
    answer = ask("harbor")
    assert "sorting" not in answer and "error" not in answer
    assert answer["pagination"]["total"] == 250 and len(answer["results"]) == 20
    assert ids(ask("harbor", offset=100))[0] == "250"


def test_a_refused_looser_search_keeps_what_was_found(comicvine):
    comicvine.add("The Harbor Sea", 1990)
    comicvine.fail = lambda number: refused(number) if number == 2 else None
    assert ids(ask("the harbor")) == ["1"]
    comicvine.fail = lambda number: refused(number) if number == 4 else None
    assert "request limit is used up" in ask("harbor 2016")["error"]


def test_a_caller_that_asks_once_never_gets_half_an_answer(comicvine):
    comicvine.fill("Harbor", 700, 1941, 2020)
    wanted = comicvine.add("Harbor", 2021)
    assert "sorting" not in ask("harbor", asks_once=True)
    assert len(comicvine.asked) == 1
    answer = ask("harbor 2021", asks_once=True)
    assert "sorting" not in answer and ids(answer)[0] == wanted


def test_a_year_sort_reads_its_own_list(comicvine):
    comicvine.fill("Harbor", 250, 1940, 2020)
    assert ask("harbor")["sorting"] == {"read": 100, "total": 250}
    assert ask("harbor", sort="start_year:desc")["sorting"] == {"read": 20, "total": 250}


def test_a_plus_in_a_title(comicvine):
    wanted = comicvine.add("Salt+Stone", 2012)
    answer = ask("the salt+stone")
    assert answer["loosened"]["name"] == "salt+stone"
    assert ids(answer) == [wanted]
