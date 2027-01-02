#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""An indexer lists the newest 100 of the releases it has for a query.

A release beyond them was never seen. When an answer was cut and has nothing for
the issue, the query is asked once more with the year.
"""

import feedparser
import pytest
import requests

from comicarr.app.core.tables import comics, issues
from comicarr.app.search import engine as search
from comicarr.app.search import interactive, interactive_sessions, search_history
from tests.fakes.indexers import FakeIndexers
from tests.unit.test_interactive_parallel import OWNER, _read, _start, build  # noqa: F401
from tests.unit.test_plain_spelling_query import _asked, _search, _words

WANTED = "Example Series 001 (2011) (Digital) (one)"
SHORTER = ["example series 01", "example series 1"]


def _newer(count):
    return ["Example Series %s 001 (2024) (Digital) (%d)" % (chr(97 + n % 26), n) for n in range(count)]


def _old_series(fake):
    with fake.engine.begin() as conn:
        conn.execute(comics.update().values(ComicYear="2011"))
        conn.execute(issues.update().values(IssueDate="2011-11-01", ReleaseDate="2011-09-01"))


def _listing(fake, releases, page=100):
    """Every indexer lists the first ``page`` of ``releases`` that have every word asked for."""
    fake.titles = lambda _host, query: [title for title in releases if _words(query) <= _words(title)][:page]


@pytest.fixture
def indexers(monkeypatch, tmp_path):
    fake = FakeIndexers(monkeypatch, tmp_path, {"Alpha": "alpha.test"})
    fake.config.SNATCHED_HAVETOTAL = False
    fake.taken = []

    def verification(matches, info):
        if isinstance(matches, (list, tuple)) and matches:
            info["foundc"]["status"] = True
            fake.taken.append(matches[0].candidate["title"])
        return info

    monkeypatch.setattr(search, "verification", verification)
    monkeypatch.setattr(search, "_honour_search_delay", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(search.series_service, "incr_snatched", lambda *_args: None)
    monkeypatch.setattr(search.EvaluationSession, "without_unshared", lambda _self, matches, _info: matches)
    _old_series(fake)
    yield fake
    fake.engine.dispose()


@pytest.mark.parametrize("newer", [100, 101, 1000])
def test_a_release_after_the_first_hundred_is_found(indexers, newer):
    _listing(indexers, [*_newer(newer), WANTED])

    _search()

    assert indexers.taken == [WANTED]
    assert _asked(indexers) == ["example series 001", "example series 001 2011"]


@pytest.mark.parametrize("newer", [0, 99])
def test_an_answer_with_everything_is_not_asked_for_again(indexers, newer):
    _listing(indexers, _newer(newer))

    _search()

    assert indexers.taken == []
    assert _asked(indexers) == ["example series 001", *SHORTER]


def test_a_find_in_the_first_answer_costs_no_request_more(indexers):
    _listing(indexers, [WANTED, *_newer(1000)])

    _search()

    assert indexers.taken == [WANTED]
    assert _asked(indexers) == ["example series 001"]


def test_nothing_found_costs_one_request_more_for_a_cut_answer(indexers):
    _listing(indexers, _newer(1000))

    _search()

    assert _asked(indexers) == ["example series 001", "example series 001 2011", *SHORTER]


def test_a_name_with_the_year_is_not_asked_for_again(indexers):
    with indexers.engine.begin() as conn:
        conn.execute(comics.update().values(ComicName="Example Series 2011"))
    _listing(indexers, ["Example Series 2011 %s 001 (2024)" % n for n in range(1000)])

    _search()

    assert _asked(indexers) == ["example series 2011 001", "example series 2011 01", "example series 2011 1"]


def test_a_release_in_both_answers_is_one_row_of_the_search_history(indexers, monkeypatch):
    also = "Example Series z 001 (2011) (Digital)"
    _listing(indexers, [also, *_newer(120), WANTED])
    titles = []
    monkeypatch.setattr(
        search_history, "record", lambda _id, seen: titles.extend(row["candidate"]["title"] for row in seen)
    )

    _search()

    assert titles.count(also) == 1 and len(titles) == 101


def test_an_indexer_at_its_limit_is_not_asked_on(indexers):
    _listing(indexers, _newer(1000))

    def refuse(_host, query):
        if query.endswith("2011"):
            response = requests.Response()
            response.status_code = 429
            return response

    indexers.before_answer = refuse

    _search()

    assert _asked(indexers) == ["example series 001", "example series 001 2011"]


def _answer(count, total=None, **values):
    place = "" if total is None else '<newznab:response offset="0" total="%s"/>' % total
    return feedparser.parse(
        '<rss version="2.0" xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/"><channel><title>x</title>'
        "%s%s</channel></rss>" % (place, "<item><title>a</title></item>" * count)
    )


@pytest.mark.parametrize(
    ("count", "total", "cut"),
    [(50, 51, True), (50, 50, False), (50, None, False), (100, 100, True), (100, None, True)]
    + [(250, None, False), (250, 250, False), (0, 400, False), (3, 400, False), (50, "many", False)]
    # Doubles were taken out of the list, but not out of the total.
    + [(75, 400, True), (60, 75, False), (99, 400, False)],
)
def test_a_cut_answer_is_told_by_the_total_or_by_a_full_hundred(count, total, cut):
    assert search._answer_was_cut(_answer(count, total)) is cut


def test_prowlarr_is_asked_again_only_when_one_of_its_indexers_has_a_full_answer():
    def answer(**counts):
        return {"entries": [{"indexer": name} for name, count in counts.items() for _ in range(count)]}

    assert search._answer_was_cut(answer(one=60, two=60)) is False
    assert search._answer_was_cut(answer(one=100, two=3)) is True


def _review(fake):
    session_id = _start(fake)
    fake.finish()
    return _read(session_id)


def _accepted(found):
    return [item["candidate"]["title"] for item in found["candidates"] if item["verdict"]["accepted"]]


def test_interactive_search_lists_it_once_and_each_other_release_once(build):  # noqa: F811
    fake = build({"Alpha": "alpha.test"})
    _old_series(fake)
    also = "Example Series z 001 (2011) (Digital)"
    _listing(fake, [also, *_newer(120), WANTED])

    found = _review(fake)

    titles = [item["candidate"]["title"] for item in found["candidates"]]
    assert _accepted(found) == [WANTED]
    assert titles.count(also) == 1 and len(titles) == 101


@pytest.mark.parametrize("each", [6, 10])
def test_interactive_search_keeps_what_can_be_taken_when_there_is_no_room_for_all(build, monkeypatch, each):  # noqa: F811
    monkeypatch.setattr(interactive_sessions, "MAX_CANDIDATES", 20)
    names = ("Alpha", "Beta", "Gamma", "Delta")
    fake = build({name: "%s.test" % name.lower() for name in names})
    _old_series(fake)
    fake.titles = lambda host, query: (
        ([WANTED] if host == "delta.test" else []) + ["Other %s %d 001 (2024)" % (host, n) for n in range(each)]
    )[:10]

    found = _review(fake)

    assert found["candidate_count"] == interactive_sessions.MAX_CANDIDATES
    assert _accepted(found) == [WANTED]
    assert found["provider_failures"][0]["code"] == "results_truncated"
    # The order of the list is still that of the providers.
    providers = [item["candidate"]["provider"] for item in found["candidates"]]
    assert providers == sorted(providers, key=names.index)


def test_every_release_of_both_answers_can_be_grabbed(build, monkeypatch):  # noqa: F811
    fake = build({"Alpha": "alpha.test"})
    _old_series(fake)
    first = "Example Series 001 (2024) (Digital) (first answer)"
    second = "Example Series 001 (1998) (Digital) (scan 2011)"
    _listing(fake, [first, *_newer(120), WANTED, second])
    monkeypatch.setattr(
        interactive.search,
        "verification",
        lambda matches, info: {**info, "foundc": {"status": bool(matches), "info": {}}} if info.get("smode") else info,
    )

    session_id = _start(fake)
    fake.finish()
    listed = {item["candidate"]["title"]: item for item in _read(session_id)["candidates"]}

    for title in (first, WANTED, second):
        verdict = listed[title]["verdict"]
        fake.forget()
        outcome = interactive.grab_candidate(
            fake.ctx,
            session_id=session_id,
            candidate_id=listed[title]["candidate_id"],
            override=not verdict["accepted"],
            **OWNER,
        )
        assert outcome["status"] == "submitted", (title, verdict, outcome)
