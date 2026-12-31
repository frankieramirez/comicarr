#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""An indexer is asked for "Worlds Finest" too when the series is "World's Finest".

An indexer lists the titles that have every word asked for, so the usual query
never shows a release without the apostrophe.
"""

import re

import pytest
import requests

from comicarr.app.common.strings import filesafe
from comicarr.app.core.tables import comics, issues
from comicarr.app.search import engine as search
from comicarr.app.search import interactive
from comicarr.app.search.evaluation import EvaluationSession
from tests.fakes.indexers import FakeIndexers
from tests.unit.test_interactive_parallel import OWNER, _read, _start, build  # noqa: F401

USUAL, PLAIN = "world's finest 001", "worlds finest 001"
RELEASES = ["World's Finest 001 (2024) (Digital) (one)", "Worlds Finest 001 (2024) (Digital) (two)"]


def _words(text):
    return set(re.findall(r"\w+", text.lower()))


def _name(fake, title, booktype="Print", **values):
    with fake.engine.begin() as conn:
        conn.execute(comics.update().values(ComicName=title, ComicName_Filesafe=filesafe(title), Type=booktype))
        conn.execute(issues.update().values(ComicName=title))
        if values:
            conn.execute(comics.update().values(**values))


@pytest.fixture
def indexers(monkeypatch, tmp_path):
    """Two indexers that list the releases with every word asked for; each find is taken."""
    fake = FakeIndexers(monkeypatch, tmp_path, {"Alpha": "alpha.test", "Beta": "beta.test"})
    fake.config.SNATCHED_HAVETOTAL = False
    fake.releases = []
    fake.taken = []
    fake.titles = lambda _host, query: [title for title in fake.releases if _words(query) <= _words(title)]

    def verification(matches, info):
        if isinstance(matches, (list, tuple)) and matches:
            info["foundc"]["status"] = True
            fake.taken.append((matches[0].candidate["title"], info["ComicName"]))
        return info

    monkeypatch.setattr(search, "verification", verification)
    monkeypatch.setattr(search, "_honour_search_delay", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(search.series_service, "incr_snatched", lambda *_args: None)
    _name(fake, "World's Finest")
    yield fake
    fake.engine.dispose()


def _search(**kwargs):
    return search.searchforissue("i1", entity_type="issue", **kwargs)


def _asked(fake, host="alpha.test"):
    return [query for asked, query in fake.requests if asked == host]


def test_a_release_without_the_apostrophe_is_found_and_taken_for_the_series(indexers):
    indexers.releases = RELEASES[1:]

    _search()

    assert indexers.taken == [(RELEASES[1], "World's Finest")]
    assert indexers.requests == [("alpha.test", USUAL), ("alpha.test", PLAIN)]

    # It costs no request when the usual spelling finds a release.
    indexers.forget()
    indexers.releases = RELEASES
    _search()

    assert indexers.taken[1:] == [(RELEASES[0], "World's Finest")]
    assert indexers.requests == [("alpha.test", USUAL)]


def test_nothing_found_costs_one_request_more_for_each_indexer(indexers):
    _search()

    for host in ("alpha.test", "beta.test"):
        assert _asked(indexers, host) == [USUAL, PLAIN, "world's finest 01", "world's finest 1"]


def test_torrent_indexers_are_asked_too_but_not_getcomics_or_the_feed(indexers, monkeypatch):
    asked = []

    def ask(scarios):
        [provider] = scarios["current_prov"]
        asked.append((provider, scarios["RSS"], scarios["cmloopit"], scarios["ComicName"]))
        return {"status": False, "lastrun": 0}

    monkeypatch.setattr(search, "search_the_matrix", ask)
    monkeypatch.setattr(
        search,
        "provider_order",
        lambda **_kwargs: {
            "prov_order": ["DDL(GetComics)", "torznab"],
            "torznab_info": [{"provider": "torznab", "info": ("Tracker", "https://tracker.test", "0", "key", "8020")}],
            "newznab_info": [],
            "totalproviders": 2,
        },
    )
    indexers.config.ENABLE_RSS = True

    _search()

    assert [call for call in asked if call[3] == "Worlds Finest"] == [("Tracker", "no", 3, "Worlds Finest")]


@pytest.mark.parametrize("booktype", ["TPB", "HC", "GN"])
def test_a_collected_edition_is_asked_for_without_its_number(indexers, booktype):
    _name(indexers, "World's Finest", booktype)

    _search()

    assert _asked(indexers) == [USUAL, "world's finest 01", "world's finest", "worlds finest"]


def test_an_indexer_that_reached_its_limit_is_not_asked_for_the_plain_spelling(indexers):
    def refuse(host, _query):
        if host == "alpha.test":
            response = requests.Response()
            response.status_code = 429
            return response

    indexers.before_answer = refuse
    indexers.releases = RELEASES[1:]

    _search()

    assert indexers.requests == [("alpha.test", USUAL), ("beta.test", USUAL), ("beta.test", PLAIN)]
    assert indexers.taken == [(RELEASES[1], "World's Finest")]


@pytest.mark.parametrize("ignores_apostrophes", [False, True], ids=["by-word", "ignores-apostrophes"])
def test_interactive_search_lists_both_spellings_once_and_either_can_be_grabbed(
    build,  # noqa: F811
    monkeypatch,
    ignores_apostrophes,
):
    fake = build({"Alpha": "alpha.test"})
    _name(fake, "World's Finest")
    plain = (lambda text: text.replace("'", "")) if ignores_apostrophes else str
    fake.titles = lambda _host, query: [title for title in RELEASES if _words(plain(query)) <= _words(plain(title))]
    monkeypatch.setattr(
        search,
        "verification",
        lambda matches, info: {**info, "foundc": {"status": bool(matches), "info": {}}} if info.get("smode") else info,
    )

    session_id = _start(fake)
    fake.finish()
    listed = _read(session_id)["candidates"]

    assert [query for _host, query in fake.requests] == [USUAL, PLAIN]
    assert [item["candidate"]["title"] for item in listed] == RELEASES
    for item in listed:
        fake.forget()
        outcome = interactive.grab_candidate(
            fake.ctx, session_id=session_id, candidate_id=item["candidate_id"], **OWNER
        )
        assert outcome["status"] == "submitted", outcome


@pytest.mark.parametrize(
    ("title", "queries"),
    [
        ("Plain Title", ["plain title 001"]),
        ("Cloak & Dagger: Shadows?!", ["cloak dagger shadows 001"]),
        ("Clobberin' Time", ["clobberin' time 001"]),
        ("Captain Britain and MI:13", ["captain britain mi 13 001", "captain britain mi13 001"]),
        ("Kung Fu (B&W)", ["kung fu (b w) 001"]),
        ("The Tick #100: Meets Invincible", [" tick 100 meets invincible 001"]),
        ("Marvel\u2019s Voices", ["marvel\u2019s voices 001", "marvels voices 001"]),
        # The accent goes first, the apostrophe stays.
        ("Ast\u00e9rix's Return", ["ast\u00e9rix's return 001", "asterix's return 001"]),
    ],
)
def test_what_an_indexer_is_asked(indexers, title, queries):
    _name(indexers, title)

    _search(manual=True, evaluator=EvaluationSession(review=True))

    assert _asked(indexers) == queries


@pytest.mark.parametrize("alternate", ["Worlds Finest", "!!Worlds Finest", "World's Finest"])
def test_an_alternate_name_that_only_drops_the_apostrophe_does_not_end_the_search(indexers, alternate):
    _name(indexers, "World's Finest", AlternateSearch=alternate)

    _search(manual=True, evaluator=EvaluationSession(review=True))

    assert _asked(indexers) == [USUAL, PLAIN]
