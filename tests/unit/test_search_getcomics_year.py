#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""GetComics results whose title has no year are year-checked on the post's Year field."""

from types import SimpleNamespace

import pytest

from comicarr.app.core import runtime
from comicarr.app.search import evaluation
from comicarr.app.search.evaluation import EvaluationSession


@pytest.fixture(autouse=True)
def _search_environment(monkeypatch):
    monkeypatch.setattr(
        runtime.current(),
        "config",
        SimpleNamespace(
            IGNORE_SEARCH_WORDS=[],
            USE_MINSIZE=False,
            MINSIZE="10",
            USE_MAXSIZE=False,
            MAXSIZE="1000",
            IGNORE_COVERS=False,
            ANNUALS_ON=False,
            READ2FILENAME=False,
            ENABLE_TORRENTS=False,
        ),
    )
    monkeypatch.setattr(evaluation, "generate_id", lambda _provider, identity, _name: str(identity))


def _info(**overrides):
    values = {
        "ComicName": "Shepherdess Warriors",
        "nzbprov": "DDL(GetComics)",
        "RSS": "no",
        "UseFuzzy": "0",
        "StoreDate": "2024-06-19",
        "IssueDate": "2024-06-19",
        "digitaldate": "0000-00-00",
        "booktype": None,
        "ignore_booktype": False,
        "SeriesYear": "2024",
        "ComicVersion": None,
        "IssDateFix": "no",
        "ComicYear": "2024",
        "IssueID": "issue-5",
        "ComicID": "comic-1",
        "IssueNumber": "5",
        "manual": True,
        "newznab_host": None,
        "torznab_host": None,
        "oneoff": False,
        "tmpprov": "DDL(GetComics)",
        "SARC": None,
        "IssueArcID": None,
        "cmloopit": 1,
        "findcomiciss": "5",
        "intIss": 5000,
        "chktpb": 0,
        "provider_stat": {"type": "DDL", "id": 200, "active": True, "hits": 0},
    }
    values.update(overrides)
    return values


def _entry(**overrides):
    values = {
        "title": "Shepherdess Warriors #5",
        "filename": "Shepherdess Warriors #5",
        "link": "https://getcomics.org/other-comics/shepherdess-warriors-5/",
        "pubdate": "Wed, 19 Jun 2024 12:00:00 +0000",
        "size": "50M",
        "length": "52428800",
        "site": "DDL(GetComics)",
        "id": "31921370",
        "pack": False,
        "series": "Shepherdess Warriors #5",
        "gc_booktype": "issue",
        "issues": None,
        "year": "2024",
        "seeders": "0",
        "peers": "0",
    }
    values.update(overrides)
    return values


def _verdict(entry, info):
    return EvaluationSession().evaluate([entry], info).evaluations[0].verdict


def test_post_year_matches_a_later_volume_series():
    verdict = _verdict(_entry(), _info(ComicVersion="v2"))

    assert verdict["accepted"] is True
    assert verdict["reason_code"] == "accepted.issue"


def test_post_year_rejects_a_same_named_series_from_another_year():
    verdict = _verdict(_entry(year="2011"), _info())

    assert verdict["accepted"] is False
    assert verdict["reason_code"] == "rejected.year_mismatch"


def test_title_year_wins_over_post_year():
    verdict = _verdict(_entry(title="Shepherdess Warriors #5 (2024)", year="2011"), _info())

    assert verdict["accepted"] is True


@pytest.mark.parametrize("year", [None, "2011-2024"])
def test_unusable_post_year_keeps_the_single_volume_bypass(year):
    verdict = _verdict(_entry(year=year), _info())

    assert verdict["accepted"] is True
