#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Manga that Prowlarr lists under Books and not under Comics, as all of it from Nyaa, and no light novels."""

import json
import types
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from comicarr.app.core import runtime
from comicarr.app.manga.manga_parser import may_be_prose
from comicarr.app.search import _pack_membership, prowlarr, service
from comicarr.app.search import engine as search
from comicarr.app.search.evaluation import EvaluationSession

MB = 1024 * 1024


@pytest.fixture
def ask(monkeypatch):
    """Search on a Prowlarr that has one release, and return the categories it was asked for and the verdicts."""
    config = types.SimpleNamespace(
        IGNORE_SEARCH_WORDS=[],
        USE_MINSIZE=False,
        USE_MAXSIZE=False,
        IGNORE_COVERS=False,
        ANNUALS_ON=False,
        READ2FILENAME=False,
        ENABLE_TORRENTS=True,
        ENABLE_TORRENT_SEARCH=True,
        ENABLE_RSS=False,
        USENET_RETENTION=None,
        SNATCHED_HAVETOTAL=False,
        PROWLARR_HOST="http://prowlarr.test:9696",
        PROWLARR_APIKEY="key",
    )
    monkeypatch.setattr(runtime.current(), "config", config)
    monkeypatch.setattr(search, "_indexer_cooldowns", {})
    monkeypatch.setattr(search, "last_run_check", lambda **kwargs: {})
    monkeypatch.setattr(search, "check_the_search_delay", lambda *args: 0)
    monkeypatch.setattr(search, "_honour_search_delay", lambda *args, **kwargs: None)
    monkeypatch.setattr(service, "block_provider_check", lambda *args, **kwargs: False)
    monkeypatch.setattr(search.series_service, "get_issue_title", lambda *args, **kwargs: None)
    monkeypatch.setattr(search, "verification", lambda matches, is_info: None)
    monkeypatch.setattr(_pack_membership, "chapter_satisfies", lambda *args: True)

    def run(
        title,
        series="Example",
        volume="2",
        chapter=None,
        listed=(7000,),
        size=100 * MB,
        chosen="7030",
        usenet=False,
        manga=True,
        whole_series=False,
    ):
        config.PROWLARR_CATEGORIES = chosen
        kind = "newznab" if usenet else "torznab"
        entry = prowlarr.usenet_provider_entry(config) if usenet else prowlarr.provider_entry(config)
        order = {"prov_order": [kind], "torznab_info": [], "newznab_info": [], "totalproviders": 1}
        order[kind + "_info"] = [{"provider": kind, "info": entry}]
        monkeypatch.setattr(search, "provider_order", lambda **kwargs: order)
        asked, verdicts = set(), []

        def get(url, **kwargs):
            categories = tuple(parse_qs(urlsplit(url).query)["categories"])
            asked.add(categories)
            response = requests.Response()
            response.status_code = 200
            wanted = {n for c in categories for n in ([7000, 7010, 7020, 7030, 7050] if c == "7000" else [int(c)])}
            found = {
                "protocol": "usenet" if usenet else "torrent",
                "title": title,
                "downloadUrl": "http://prowlarr.test:9696/3/download?apikey=key&link=abc",
                "guid": "https://tracker.test/1",
                "publishDate": "2026-06-24T12:00:00Z",
                "size": size,
                "seeders": 12,
                "categories": [{"id": n, "name": "x"} for n in listed],
            }
            response._content = json.dumps([found] if wanted & set(listed) else []).encode()
            return response

        monkeypatch.setattr(search, "get_http_session", lambda **kwargs: types.SimpleNamespace(get=get))
        evaluator = EvaluationSession()
        evaluate = evaluator.evaluate

        def observe(entries, is_info=None, **kwargs):
            batch = evaluate(entries, is_info, **kwargs)
            verdicts.extend(evaluation.verdict["reason_code"] for evaluation in batch.evaluations)
            return batch

        monkeypatch.setattr(evaluator, "evaluate", observe)
        with search.unfiltered_series_pass() if whole_series else search.only_provider(None):
            search._search_init(
                series,
                chapter or volume,
                "2026",
                "2020",
                None,
                "2026-06-20",
                "2026-06-20",
                "wanted",
                ComicID="md-1",
                booktype="Manga" if manga else "Print",
                content_type="manga" if manga else "comic",
                chapter_number=chapter,
                volume_number=None if chapter or not manga else volume,
                manual=True,
                manualsearch=True,
                evaluator=evaluator,
            )
        return asked, verdicts

    return run


@pytest.mark.parametrize(
    "wanted",
    [{"title": "Example v02 (2026) (Digital) (Group)"}, {"title": "Example c005 (2026) (Digital)", "chapter": "5"}],
)
def test_manga_listed_under_books_is_found(ask, wanted):
    asked, verdicts = ask(**wanted)

    assert asked == {("7030", "7000")}
    assert "accepted.issue" in verdicts


@pytest.mark.parametrize(
    ("change", "asked"),
    [
        ({"chosen": "7030,7010"}, ("7030", "7010")),
        ({"chosen": "7020"}, ("7020",)),
        ({"chosen": "7000"}, ("7000",)),
        ({"usenet": True}, ("7030",)),
        ({"manga": False}, ("7030",)),
        ({"whole_series": True}, ("7030",)),
    ],
)
def test_other_searches_ask_for_the_same_categories_as_before(ask, change, asked):
    assert ask("Example v02 (2026) (Digital)", **change)[0] == {asked}


@pytest.mark.parametrize(
    "title",
    [
        "Example v02 [LN] (2026)",
        "Example v02 (Light Novel) (2026) (Digital)",
        "Example (Light Novel) v02 (2026)",
        "[Yen On] Example v02",
        "Example v02 [Yen Press] [Kobo]",
        "Example v02 [J-Novel Club] [Premium]",
        "Example v02 (2026) [epub]",
        "Example v02 (2026).epub",
        "Example WN v02",
    ],
)
def test_a_light_novel_listed_under_books_is_not_the_manga(ask, title):
    assert "accepted.issue" not in ask(title)[1]


@pytest.mark.parametrize("title", ["Example c005 (RAW)", "[Raw] Example c005", "Example 005 (2026) (Digital) (Raw)"])
def test_an_untranslated_chapter_listed_under_books_is_not_taken(ask, title):
    """It comes out first, and the issue would be Downloaded before there is a translation."""
    assert "accepted.issue" not in ask(title, chapter="5", size=20 * MB)[1]
    assert "accepted.issue" in ask(title, chapter="5", size=20 * MB, listed=(7000, 7030))[1]
    assert "accepted.issue" in ask("Raw Hero c005 (2026)", series="Raw Hero", chapter="5", size=20 * MB)[1]


def test_a_volume_under_books_has_to_look_like_a_comic(ask):
    assert "accepted.issue" not in ask("Example v02 (2026) (Digital) (Group)", size=12 * MB)[1]
    assert "accepted.issue" not in ask("Example v02 [Yen Press]")[1]
    assert "accepted.issue" not in ask("Example 05 [Yen Press]", chapter="5", size=12 * MB)[1]
    # A chapter is small, and a light novel has none.
    assert "accepted.issue" in ask("Example c005 (2026)", chapter="5", size=12 * MB)[1]


def test_what_is_listed_under_comics_or_was_asked_for_is_judged_as_before(ask):
    title = "Example v02 (2026) [Kobo]"
    assert "accepted.issue" in ask(title, listed=(7000, 7030), size=12 * MB)[1]
    assert "accepted.issue" in ask(title, chosen="7000", size=12 * MB)[1]


@pytest.mark.parametrize(
    ("title", "series", "prose"),
    [
        ("Example v02 [LN] (2018)", "Example", True),
        ("Example Light Novels v01-05", "Example", True),
        ("Example v02 (Lnscans)", "Example", False),
        ("Example v02 [EPUB]", "Example", False),
        ("The Light Novel Club v02 (2018)", "The Light Novel Club", False),
        ("The Light Novel Club v02 (Light Novel)", "The Light Novel Club", True),
    ],
)
def test_a_release_that_says_light_novel(title, series, prose):
    assert may_be_prose(title, series) is prose


def test_the_name_of_a_series_does_not_make_it_prose():
    assert not may_be_prose("The Novel's Extra v02 (Digital)", "The Novel's Extra", 100 * MB, is_volume=True)
    assert may_be_prose("The Novel's Extra v02 (Novel) (Digital)", "The Novel's Extra", 100 * MB, is_volume=True)
