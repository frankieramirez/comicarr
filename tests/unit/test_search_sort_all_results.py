#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""ComicVine ignores a sort by year or issue count. These sorts answer at once with
the best of ComicVine's first page, read one more page per request, and say how
much was read until the order covers every result."""

import threading
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

from comicarr.app.core import runtime
from comicarr.app.search import mb
from comicarr.app.search.service import find_comic

VOLUME = (
    "<volume><id>%d</id><name>Example %d</name><start_year>%s</start_year><count_of_issues>%d</count_of_issues>"
    "<description>An invented series</description>"
    "<publisher><id>1</id><name>%s</name></publisher><first_issue><id>7</id><name>One</name>"
    "<issue_number>1</issue_number></first_issue><site_detail_url>https://cv.example/%d/</site_detail_url></volume>"
)


class FakeComicVine:
    """Serves ``total`` invented volumes by ID; ``id:desc`` is the only sort it knows."""

    def __init__(self, total):
        self.total = total
        self.offsets = []
        self.asked = []
        self.status = 1
        self.total_tag = "<number_of_total_results>%d</number_of_total_results>"
        self.edit = lambda ids: ids

    @staticmethod
    def year(number):
        return "" if number % 17 == 0 else str(1940 + number * 7919 % 86)

    @staticmethod
    def count(number):
        return 0 if number % 23 == 0 else number * 104729 % 300 + 1

    @staticmethod
    def publisher(number):
        return "Ignored Press" if number % 10 == 0 else "Marvel" if number % 3 == 0 else "Example House"

    def get(self, url, **_kwargs):
        query = parse_qs(urlparse(url).query)
        offset, limit = int(query["offset"][0]), int(query["limit"][0])
        sort = query.get("sort", [None])[0]
        self.offsets.append(offset)
        self.asked.append((offset, limit, sort))
        ids = list(range(1, self.total + 1))
        ids = self.edit((ids[::-1] if sort == "id:desc" else ids)[offset : offset + limit])
        volumes = "".join(VOLUME % (n, n, self.year(n), self.count(n), self.publisher(n), n) for n in ids)
        answer = "<response><status_code>%d</status_code>%s<results>%s</results></response>" % (
            self.status,
            self.total_tag % self.total if self.total_tag else "",
            volumes,
        )
        return SimpleNamespace(status_code=200, content=answer.encode())


@pytest.fixture
def comicvine(monkeypatch):
    fake = FakeComicVine(250)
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


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(mb.time, "monotonic", lambda: now[0])
    return now


NEWEST_FIRST = ("start_year:desc", "count_of_issues:asc")


def ask(sort="start_year:desc", limit=20, offset=0, name="example", type_="comic"):
    return find_comic(SimpleNamespace(config=None), name, type_=type_, limit=limit, offset=offset, sort=sort)


def ask_until_whole(**kwargs):
    for _ in range(60):
        answer = ask(**kwargs)
        if "sorting" not in answer:
            return answer
    raise AssertionError("the list never became whole")


@pytest.mark.parametrize("size", [20, 50, 100])
@pytest.mark.parametrize(
    "sort, value, sign",
    [
        ("start_year:desc", FakeComicVine.year, -1),
        ("start_year:asc", FakeComicVine.year, 1),
        ("count_of_issues:desc", FakeComicVine.count, -1),
        ("count_of_issues:asc", FakeComicVine.count, 1),
    ],
)
def test_every_result_is_sorted_across_pages(comicvine, sort, value, sign, size):
    ask_until_whole()
    found = []
    for offset in range(0, 225, size):
        page = ask(sort=sort, limit=size, offset=offset)
        assert page["pagination"]["total"] == 225  # ignored publishers don't count
        found += [int(row["comicid"]) for row in page["results"]]

    # Unknown values last; equal ones from the end the sort is read from.
    newest_first = -1 if sort in NEWEST_FIRST else 1
    kept = [n for n in range(1, 251) if n % 10]
    assert found == sorted(kept, key=lambda n: (not value(n), sign * int(value(n) or 0), newest_first * n))
    assert comicvine.offsets == [0, 20, 120, 220]


@pytest.mark.parametrize("sort", ["start_year:desc", "start_year:asc", "count_of_issues:desc", "count_of_issues:asc"])
@pytest.mark.parametrize("size", [20, 50, 100])
def test_the_first_answer_costs_one_page_of_the_size_asked_for(comicvine, sort, size):
    answer = ask(sort=sort, limit=size)
    assert comicvine.asked == [(0, size, "id:desc" if sort in NEWEST_FIRST else None)]
    assert len(answer["results"]) == size * 9 // 10  # without the ignored publishers
    assert answer["sorting"] == {"read": size, "total": 250}


def test_each_request_reads_one_more_page_and_says_how_much_was_read(comicvine):
    found = []
    for read in [20, 120, 220]:
        answer = ask(offset=40)
        assert answer["sorting"] == {"read": read, "total": 250}
        # The best of what was read, always from the top: there are no pages yet.
        best = [n for n in range(251 - read, 251) if n % 10]
        best.sort(key=lambda n: (-int(FakeComicVine.year(n) or 0), -n))
        assert [int(row["comicid"]) for row in answer["results"]] == best[:20]
        assert answer["pagination"]["offset"] == 0
        found.append(answer["results"])
    whole = ask(offset=40)
    assert "sorting" not in whole
    assert whole["pagination"] == {"total": 225, "limit": 20, "offset": 40, "returned": 20}
    assert comicvine.asked == [(0, 20, "id:desc"), (20, 100, "id:desc"), (120, 100, "id:desc"), (220, 100, "id:desc")]


def test_another_sort_of_the_same_search_starts_from_what_was_read(comicvine):
    ask()
    ask()
    answer = ask(sort="count_of_issues:desc")
    assert answer["sorting"] == {"read": 120, "total": 250}
    assert len(answer["results"]) == 20
    assert comicvine.offsets == [0, 20]
    assert ask(sort="count_of_issues:desc")["sorting"]["read"] == 220
    assert {asked[2] for asked in comicvine.asked} == {"id:desc"}


def test_another_sort_does_not_wait_for_the_page_being_read(comicvine):
    ask()
    with next(iter(mb._listings.values())):
        answers = []
        other = threading.Thread(target=lambda: answers.append(ask(sort="start_year:asc")), daemon=True)
        other.start()
        other.join(5)
        assert [answer["sorting"]["read"] for answer in answers] == [20]


def test_a_search_with_one_page_is_sorted_at_once(comicvine):
    comicvine.total = 20
    assert "sorting" not in ask()
    comicvine.total = 0
    assert ask(name="nothing")["results"] == []


def no_answer(comicvine, broken):
    broken.setattr(comicvine, "get", lambda *_args, **_kwargs: 1 / 0)


def no_total(comicvine, broken):
    broken.setattr(comicvine, "total_tag", "")


def bad_status(comicvine, broken):
    broken.setattr(comicvine, "status", 107)


def short_page(comicvine, broken):
    broken.setattr(comicvine, "edit", lambda ids: ids[:-1])


def limiter_fails(_comicvine, broken):
    broken.setattr(runtime.current().cv_rate_limiter, "acquire", lambda: 1 / 0)


def unreadable_row(_comicvine, broken):
    broken.setattr(mb, "ignored_publisher_check", lambda _publisher: 1 / 0)


@pytest.mark.parametrize(
    "fail, requests, reason",
    [
        (no_answer, 0, "Comic Vine did not answer"),
        (no_total, 1, "Comic Vine did not answer"),
        (bad_status, 1, "Comic Vine did not answer"),
        (short_page, 1, "Comic Vine did not answer"),
        (limiter_fails, 0, "Comicarr could not read"),
        (unreadable_row, 1, "Comicarr could not read"),
    ],
)
def test_a_page_that_fails_keeps_the_rows_and_is_read_again_after_a_pause(comicvine, clock, fail, requests, reason):
    rows = ask()["results"]
    with pytest.MonkeyPatch.context() as broken:
        fail(comicvine, broken)
        failed = ask()
    for answer in [failed, ask()]:
        assert answer["results"] == rows
        assert reason in answer["sorting"].pop("error")
        assert answer["sorting"] == {"read": 20, "total": 250}
    # Another sort says so too, and asks ComicVine nothing.
    assert reason in ask(sort="start_year:asc")["sorting"]["error"]
    assert comicvine.offsets == [0] + [20] * requests

    clock[0] += 61
    # A sort chosen now shows what there is, and leaves the browser asking.
    assert ask(sort="count_of_issues:asc")["sorting"] == {"read": 20, "total": 250}
    assert len(ask_until_whole()["results"]) == 20
    assert comicvine.offsets == [0] + [20] * requests + [20, 120, 220]


def test_no_answer_to_the_first_request_is_an_error(comicvine, monkeypatch):
    no_answer(comicvine, monkeypatch)
    assert "Comic Vine did not answer" in ask()["error"]


def test_a_rejected_api_key_says_so_until_the_key_changes(comicvine, monkeypatch):
    comicvine.status, comicvine.total = 100, 0
    assert "rejected the API key" in ask()["error"]
    comicvine.status, comicvine.total = 1, 250
    assert "rejected the API key" in ask()["error"]
    monkeypatch.setattr(runtime.current().config, "COMICVINE_API", "another")
    assert ask()["sorting"]["read"] == 20


@pytest.mark.parametrize("edit", [lambda ids: [250] + ids[1:], lambda ids: [ids[1]] + ids[1:]])
def test_a_repeated_series_keeps_the_rows_and_starts_over(comicvine, clock, edit):
    rows = ask()["results"]
    comicvine.edit = edit
    answer = ask()
    assert "Comic Vine's results changed" in answer["sorting"]["error"]
    assert answer["results"] == rows

    comicvine.edit = lambda ids: ids
    clock[0] += 61
    assert ask()["sorting"] == {"read": 20, "total": 250}
    assert comicvine.offsets == [0, 20, 0]


def test_a_total_that_changes_starts_over(comicvine, clock):
    ask(sort="start_year:asc")
    comicvine.total = 251
    assert "Comic Vine's results changed" in ask(sort="start_year:asc")["sorting"]["error"]
    clock[0] += 61
    assert ask(sort="start_year:asc")["sorting"] == {"read": 20, "total": 251}


def test_rows_stay_when_starting_over_fails_too(comicvine, clock):
    rows = ask()["results"]
    comicvine.total = 251
    ask()
    for _ in range(2):
        clock[0] += 61
        with pytest.MonkeyPatch.context() as broken:
            no_answer(comicvine, broken)
            answer = ask()
        assert answer["results"] == rows
        assert "Comic Vine did not answer" in answer["sorting"]["error"]
        assert answer["sorting"]["read"] == 20
    clock[0] += 61
    assert ask_until_whole()["pagination"]["total"] == 226


def test_starting_over_shows_the_new_details_of_checked_rows(comicvine, clock, monkeypatch):
    unchanged = {"Type": "None", "ComicDescription": "None", "ComicVersion": "None", "PublisherImprint": "None"}
    monkeypatch.setattr(
        mb.cv, "get_imprint_volume_and_booktype", lambda *args, **_kwargs: dict(unchanged, ComicPublisher=args[2])
    )
    monkeypatch.setattr(runtime.current().config, "CV_SKIP_IMPRINT_VALIDATION", False)
    ask()
    comicvine.total = 251
    ask()
    monkeypatch.setattr(FakeComicVine, "year", staticmethod(lambda _number: "2026"))
    clock[0] += 61
    assert {row["comicyear"] for row in ask()["results"]} == {"2026"}


def test_two_tabs_check_an_imprint_once(comicvine, monkeypatch):
    checked = []
    both = threading.Barrier(2)

    def check(*_args, series_name, **_kwargs):
        checked.append(series_name)
        try:
            # The other tab gets here too, unless it waits for this check.
            both.wait(0.2)
        except threading.BrokenBarrierError:
            pass
        return dict.fromkeys(["Type", "ComicDescription", "ComicVersion", "ComicPublisher", "PublisherImprint"], "None")

    monkeypatch.setattr(mb.cv, "get_imprint_volume_and_booktype", check)
    comicvine.total = 20
    ask()
    monkeypatch.setattr(runtime.current().config, "CV_SKIP_IMPRINT_VALIDATION", False)
    tabs = [threading.Thread(target=ask) for _ in range(2)]
    for tab in tabs:
        tab.start()
    for tab in tabs:
        tab.join()
    assert len(checked) == len(set(checked)) > 3


def test_a_slow_imprint_check_holds_up_only_its_own_row(comicvine, monkeypatch):
    comicvine.total = 20
    monkeypatch.setattr(runtime.current().config, "CV_SKIP_IMPRINT_VALIDATION", False)
    go_on, waiting = threading.Event(), threading.Event()
    slow, gave_up = "Example 3", []

    def check(*_args, series_name, **_kwargs):
        if series_name == slow:
            waiting.set()
            gave_up.append(not go_on.wait(2))
        return dict.fromkeys(["Type", "ComicDescription", "ComicVersion", "ComicPublisher", "PublisherImprint"], "None")

    monkeypatch.setattr(mb.cv, "get_imprint_volume_and_booktype", check)
    first = threading.Thread(target=ask)
    first.start()
    assert waiting.wait(5)
    try:
        # Example 15 is checked now; the slow row is not among these.
        assert slow not in [row["name"] for row in ask(sort="start_year:asc", limit=5)["results"]]
    finally:
        go_on.set()
        first.join()
    assert gave_up == [False]


def test_too_many_results_show_the_first_page_and_cost_one_request(comicvine, clock):
    comicvine.total = 5001
    assert len(ask()["results"]) == 18
    for _ in range(2):
        answer = ask()
        assert "Comic Vine has 5001 results" in answer["sorting"]["error"]
        assert len(answer["results"]) == 18
        clock[0] += 61
    assert comicvine.offsets == [0]


def test_two_tabs_share_one_list(comicvine):
    answers = []
    tabs = [threading.Thread(target=lambda: answers.append(ask_until_whole())) for _ in range(3)]
    for tab in tabs:
        tab.start()
    for tab in tabs:
        tab.join()
    assert [answer["pagination"]["total"] for answer in answers] == [225] * 3
    assert sorted(comicvine.offsets) == [0, 20, 120, 220]


def kept():
    return [" ".join(key[0]) for key in mb._listings]


def test_searches_being_read_are_never_dropped(comicvine, clock):
    names = ["example %s" % n for n in ["one", "two", "three", "four", "five"]]
    for _ in range(3):
        for name in names:
            assert "error" not in ask(name=name)["sorting"]
    assert kept() == names
    for name in names:
        assert "sorting" not in ask(name=name)
    assert len(comicvine.offsets) == 5 * 4

    # Finished lists make room, the one used longest ago first.
    ask(name="example one")
    ask(name="example six")
    assert kept() == ["example five", "example one", "example six"]


def test_a_search_that_was_left_makes_room(comicvine, clock):
    for name in ["example one", "example two", "example three"]:
        ask(name=name)
    clock[0] += 9
    # ComicVine takes 11 seconds over the next page of the second search.
    comicvine.edit = lambda ids: clock.__setitem__(0, clock[0] + 11) or ids
    ask(name="example two")
    comicvine.edit = lambda ids: ids

    ask(name="example four")
    ask(name="example five")
    assert kept() == ["example two", "example four", "example five"]

    # Nor does a list go while its request is running, however long that takes.
    clock[0] += 11
    with mb._listings[next(iter(mb._listings))]:
        ask(name="example six")
    assert kept() == ["example two", "example five", "example six"]


def test_finished_lists_are_kept_for_an_hour_from_the_first_read(comicvine, clock):
    names = ["example one", "example two", "example three"]
    for name in names:
        ask_until_whole(name=name)
    for _ in range(2):
        clock[0] += 29 * 60
        for name in names:
            assert ask(name=name, sort="count_of_issues:asc", offset=200)["results"]
    assert len(comicvine.offsets) == 12

    clock[0] += 3 * 60
    assert ask(name="example one")["sorting"]["read"] == 20
    assert kept() == ["example one"]


@pytest.mark.parametrize(
    "change",
    [
        {"name": "example two"},
        {"issue": "5"},
        {"limityear": "1987"},
        {"IGNORED_PUBLISHERS": ["Example House"]},
        {"COMICVINE_API": "another"},
    ],
)
def test_a_search_that_gives_other_rows_has_its_own_list(comicvine, monkeypatch, change):
    def read(name="example", issue=None, limityear=None):
        return mb.findComic(name, "series", issue, limityear=limityear, limit=20, sort="start_year:asc")["sorting"]

    assert read()["read"] == 20
    for setting in [setting for setting in change if setting.isupper()]:
        monkeypatch.setattr(runtime.current().config, setting, change.pop(setting))
    assert read(**change)["read"] == 20
    assert len(mb._listings) == 2


def test_a_series_added_meanwhile_shows_as_in_the_library(comicvine, monkeypatch):
    first = ask_until_whole()["results"][0]
    assert first["in_library"] is False
    monkeypatch.setattr(mb, "haveit_for_comicvine", lambda comicid, _library: {"comicid": comicid})
    assert ask()["results"][0]["in_library"] is True
    assert len(comicvine.offsets) == 4


@pytest.mark.parametrize("sort", [None, "name:asc"])
def test_other_sorts_still_ask_comicvine_for_the_page(comicvine, sort):
    assert ask(sort=sort, offset=100)["pagination"] == {"total": 250, "limit": 20, "offset": 100, "returned": 18}
    assert comicvine.offsets == [100]


@pytest.mark.parametrize("sort", [{}, []])
def test_a_sort_that_is_not_text_is_ignored(comicvine, sort):
    assert ask(sort=sort)["pagination"]["total"] == 250
    assert comicvine.offsets == [0]


def test_story_arcs_are_not_read_whole(comicvine):
    assert "sorting" not in ask(type_="story_arc")
    assert comicvine.offsets == [0]
    assert not mb._listings


@pytest.mark.parametrize("limit, offset", [(None, None), (0, 0), (-5, 0), (20, -1)])
def test_a_request_without_a_valid_page_is_not_read_whole(comicvine, limit, offset):
    mb.findComic("example", "series", None, limit=limit, offset=offset, sort="start_year:desc")
    assert not mb._listings


def test_a_page_has_at_most_100_rows(comicvine):
    assert len(ask_until_whole(limit=500)["results"]) == 100


def test_a_year_with_a_question_mark_counts_as_unknown(comicvine, monkeypatch):
    comicvine.total = 5
    monkeypatch.setattr(
        FakeComicVine, "year", staticmethod(lambda number: "198?" if number == 1 else str(1990 + number))
    )
    assert [row["comicid"] for row in ask(sort="start_year:asc")["results"]] == ["2", "3", "4", "5", "1"]
    assert [row["comicid"] for row in ask(sort="start_year:desc")["results"]] == ["5", "4", "3", "2", "1"]


def test_imprints_are_checked_for_the_rows_shown_only(comicvine, monkeypatch):
    checked = []

    def check(*args, issue_count, series_name):
        checked.append(series_name)
        odd = int(issue_count) % 2
        return {
            "Type": "%s %s" % (args, issue_count),
            "ComicDescription": "None" if odd else "Checked",
            "ComicVersion": "v2" if odd else "None",
            "ComicPublisher": "None" if odd else "Example Group",
            "PublisherImprint": "Example Imprint" if odd else "None",
        }

    monkeypatch.setattr(mb.cv, "get_imprint_volume_and_booktype", check)
    monkeypatch.setattr(runtime.current().config, "CV_SKIP_IMPRINT_VALIDATION", False)

    comicvine.total = 90
    unsorted = {row["comicid"]: row for row in ask(sort=None, limit=100)["results"]}
    del checked[:]
    first, page = ask()["results"], ask()["results"]
    assert page == [unsorted[row["comicid"]] for row in page]
    # Both answers' rows, each of them once.
    shown = {row["comicid"]: row["name"] for row in first + page}
    marvel = [name for comicid, name in shown.items() if FakeComicVine.publisher(int(comicid)) == "Marvel"]
    assert sorted(checked) == sorted(marvel)
    assert len(checked) > 3

    # A check can cost a ComicVine request, so no row is checked twice in any sort.
    del checked[:]
    comicvine.total = 250
    ask_until_whole(name="example two")
    for sort in mb._WHOLE_LIST_SORTS:
        ask(name="example two", sort=sort)
    assert len(checked) == len(set(checked)) > 3

    monkeypatch.setattr(runtime.current().config, "CV_SKIP_IMPRINT_VALIDATION", True)
    del checked[:]
    assert all(row["type"] is None for row in ask(limit=20)["results"])
    assert checked == []


def test_a_page_that_was_fetched_is_not_sent_to_metron(comicvine, monkeypatch):
    from comicarr.app.metadata import metron

    def metron_goes_on(ids):
        monkeypatch.setattr(runtime.current().config, "USE_METRON_SEARCH", True)
        return ids

    asked = []
    monkeypatch.setattr(runtime.current(), "metron_api", object(), raising=False)
    monkeypatch.setattr(metron, "search_series", lambda *args, **kwargs: asked.append(args) or {"results": []})
    comicvine.edit = metron_goes_on
    assert ask()["sorting"]["read"] == 20
    assert asked == []


def refused(comicvine, broken):
    broken.setattr(comicvine, "get", lambda *_args, **_kwargs: SimpleNamespace(status_code=420, content=b"slow down"))


def key_rejected(comicvine, broken):
    broken.setattr(comicvine, "status", 100)


@pytest.mark.parametrize("type_, sort", [("comic", None), ("comic", "name:asc"), ("story_arc", None)])
@pytest.mark.parametrize("limit", [20, None])
@pytest.mark.parametrize(
    "fail, reason",
    [
        (refused, "request limit is used up"),
        (bad_status, "request limit is used up"),
        (key_rejected, "rejected the API key"),
        (no_answer, "did not answer"),
    ],
)
def test_a_search_comicvine_does_not_answer_is_an_error_and_not_an_empty_list(
    comicvine, monkeypatch, fail, reason, type_, sort, limit
):
    fail(comicvine, monkeypatch)

    answer = ask(type_=type_, sort=sort, limit=limit)

    assert list(answer) == ["error"]
    assert reason in answer["error"]


def test_a_search_without_results_is_still_an_empty_list(comicvine):
    comicvine.total = 0

    assert ask(sort=None)["results"] == []
