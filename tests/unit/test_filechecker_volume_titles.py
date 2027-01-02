#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

from types import SimpleNamespace

import pytest

from comicarr.app.core import runtime
from comicarr.app.library import filechecker


@pytest.fixture(autouse=True)
def _filechecker_config(monkeypatch):
    monkeypatch.setattr(
        runtime.current(),
        "config",
        SimpleNamespace(
            IGNORE_SEARCH_WORDS=[],
            ANNUALS_ON=False,
            READ2FILENAME=False,
            ENABLE_TORRENTS=False,
        ),
    )


def _parse(title, watch):
    return filechecker.FileChecker(file=title, watchcomic=watch).listFiles()


def _match(title, watch):
    parsed = _parse(title, watch)
    matched = filechecker.FileChecker(watchcomic=watch).matchIT(parsed)
    return parsed, matched


@pytest.mark.parametrize(
    "title",
    [
        "Shepherdess Warriors Vol. 1 (2024)",
        "Shepherdess Warriors Vol 1 (2024)",
        "Shepherdess Warriors Volume 1 (2024)",
        "Shepherdess Warriors Vol. 1 (2024) (Digital)",
        "Shepherdess Warriors v1 (2024)",
    ],
)
def test_volume_token_is_stripped_from_series_name(title):
    parsed, matched = _match(title, "Shepherdess Warriors")

    assert parsed["parse_status"] == "success"
    assert parsed["series_name"] == "Shepherdess Warriors"
    assert parsed["series_volume"] == "v1"
    assert parsed["issue_number"] is None
    assert "One-Shot" in parsed["booktype"] or parsed["booktype"] in ("TPB", "HC", "GN")
    assert matched["process_status"] == "match"


def test_issue_number_after_volume_is_still_the_issue():
    parsed, matched = _match("Amazing Spider-Man Vol. 2 #15 (1999)", "Amazing Spider-Man")

    assert parsed["series_name"] == "Amazing Spider-Man"
    assert parsed["series_volume"] == "v2"
    assert parsed["issue_number"] == "15"
    assert matched["process_status"] == "match"
    assert matched["justthedigits"] == "15"


def test_hash_issue_is_unchanged():
    parsed, matched = _match("Shepherdess Warriors #1 (2024)", "Shepherdess Warriors")

    assert parsed["series_name"] == "Shepherdess Warriors"
    assert parsed["issue_number"] == "1"
    assert parsed["booktype"] == "issue"
    assert matched["process_status"] == "match"


def test_volume_word_in_series_title_does_not_capture_later_issue():
    parsed, matched = _match("The Volume Of Things #1 (2024)", "The Volume Of Things")

    assert parsed["series_name"] == "The Volume Of Things"
    assert parsed["series_volume"] is None
    assert parsed["issue_number"] == "1"
    assert parsed["booktype"] == "issue"
    assert matched["process_status"] == "match"


@pytest.mark.parametrize(
    ("title", "series", "expected"),
    [
        ("Sand and Glass", "S and Glass", "fail"),
        ("Theatre Lights", "Atre Lights", "fail"),
        ("Space Port", "Spaceport", "match"),
        ("StarLoom", "Star-Loom", "match"),
        ("ATLAS", "A.T.L.A.S.", "match"),
        ("GL Weaver", "G.L. Weaver", "match"),
        ("Orbit - High Frontier", "Orbit: The High Frontier", "match"),
        ("Lúna Over Foundry", "Luna Over Foundry", "fail"),
        ("Copper & Ink", "Copper and Ink", "match"),
        ("Spiderman", "Spider-Man", "match"),
        ("XMen", "X-Men", "match"),
        ("SHIELD", "S.H.I.E.L.D.", "match"),
        ("GI Joe", "G.I. Joe", "match"),
        ("Star Wars - High Republic", "Star Wars: The High Republic", "match"),
        ("2000 A D", "2000 AD", "match"),
        ("Asterix", "Astérix", "fail"),
        ("ガラス", "カラス", "fail"),
    ],
)
def test_series_matching_compares_complete_words(title, series, expected):
    _, matched = _match(f"{title} #1 (2024).cbz", series)

    assert matched["process_status"] == expected


def test_full_title_matching_keeps_linked_annual_alias(monkeypatch):
    monkeypatch.setattr(runtime.current().config, "ANNUALS_ON", True)
    checker = filechecker.FileChecker(
        file="Kiln & Ash #2 (2024).cbz",
        watchcomic="Copper and Ink Annual",
        AlternateSearch="Kiln and Ash!!synthetic-series-id",
    )

    matched = checker.matchIT(checker.listFiles())

    assert matched["process_status"] == "match"
    assert matched["justthedigits"] == "Annual 2"
    assert matched["annual_comicid"] == "synthetic-series-id"
