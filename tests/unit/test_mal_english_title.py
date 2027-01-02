#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Unit tests for MAL_PREFER_ENGLISH_TITLE selection (#1605)."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from comicarr.app.core import runtime
from comicarr.app.manga import myanimelist


def _sample_node(en="My Home Is a Kingdom", ja="うちがキングダム", synonyms=None):
    return {
        "id": 12345,
        "title": "Uchi ga Kingdom",
        "media_type": "manga",
        "main_picture": {"large": "https://cdn.myanimelist.net/images/manga/1.jpg"},
        "alternative_titles": {
            "en": en,
            "ja": ja,
            "synonyms": synonyms if synonyms is not None else ["Kingdom Home"],
        },
        "start_date": "2024-01-01",
        "status": "currently_publishing",
        "synopsis": "Test synopsis",
        "num_chapters": 10,
        "num_volumes": 1,
        "authors": [],
        "genres": [],
    }


@pytest.mark.parametrize(
    "prefer_en, expected_name, expected_first_alt",
    [
        (False, "Uchi ga Kingdom", "My Home Is a Kingdom"),
        (True, "My Home Is a Kingdom", "Uchi ga Kingdom"),
    ],
)
def test_search_manga_respects_mal_prefer_english_title(prefer_en, expected_name, expected_first_alt):
    cfg = SimpleNamespace(MAL_PREFER_ENGLISH_TITLE=prefer_en)
    payload = {"data": [{"node": _sample_node()}], "paging": {}}

    with (
        patch.object(runtime.current(), "config", cfg),
        patch.object(myanimelist, "_make_request", return_value=payload),
        patch.object(myanimelist, "listLibrary", return_value={}),
    ):
        res = myanimelist.search_manga("kingdom")

    assert len(res["results"]) == 1
    item = res["results"][0]
    assert item["name"] == expected_name
    assert item["alt_titles"][0] == expected_first_alt
    assert expected_name not in item["alt_titles"]
    assert "うちがキングダム" in item["alt_titles"]
    assert "Kingdom Home" in item["alt_titles"]


@pytest.mark.parametrize("en_title", ["", "   ", None])
def test_get_manga_details_falls_back_when_english_title_missing(en_title):
    cfg = SimpleNamespace(MAL_PREFER_ENGLISH_TITLE=True)
    node = _sample_node(en=en_title)

    with (
        patch.object(runtime.current(), "config", cfg),
        patch.object(myanimelist, "_make_request", return_value=node),
    ):
        details = myanimelist.get_manga_details("mal-12345")

    assert details["name"] == "Uchi ga Kingdom"
    assert "Uchi ga Kingdom" not in details["alt_titles"]


def test_get_manga_details_uses_english_title_and_keeps_romanized_as_alt():
    cfg = SimpleNamespace(MAL_PREFER_ENGLISH_TITLE=True)
    node = _sample_node(synonyms=["Uchi ga Kingdom", "My Home Is a Kingdom", "Extra"])

    with (
        patch.object(runtime.current(), "config", cfg),
        patch.object(myanimelist, "_make_request", return_value=node),
    ):
        details = myanimelist.get_manga_details("mal-12345")

    assert details["name"] == "My Home Is a Kingdom"
    assert details["alt_titles"] == ["Uchi ga Kingdom", "うちがキングダム", "Extra"]


def test_search_manga_matches_existing_romanized_series_when_prefer_english_enabled():
    cfg = SimpleNamespace(MAL_PREFER_ENGLISH_TITLE=True)
    payload = {"data": [{"node": _sample_node()}], "paging": {}}
    library = {"name:uchi ga kingdom:2024": "Yes"}

    with (
        patch.object(runtime.current(), "config", cfg),
        patch.object(myanimelist, "_make_request", return_value=payload),
        patch.object(myanimelist, "listLibrary", return_value=library),
    ):
        res = myanimelist.search_manga("kingdom")

    assert len(res["results"]) == 1
    assert res["results"][0]["name"] == "My Home Is a Kingdom"
    assert res["results"][0]["haveit"] == "Yes"
