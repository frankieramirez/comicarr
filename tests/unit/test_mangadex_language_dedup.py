#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Regression coverage for multi-language chapter de-duplication.

MangaDex returns a chapter number once per translated language. The importer
keys issues by chapter number alone (``comic_add.py`` -> ``IssueID`` of
``<mangaid>-ch<num>``) and upserts last-wins, so before this fix an enabled
fallback language could silently overwrite the preferred one and the chapter
surfaced in the UI in a language the operator never chose. ``get_all_chapters``
now collapses each chapter number to a single entry in the earliest configured
(priority) language, keeping the fallback only where the preferred language has
no upload.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from comicarr.app.core import runtime
from comicarr.app.manga import mangadex

MANGA_ID = "15edb207-8ef9-4392-81b1-4ac92b31496b"


def _chapter(num, language, title):
    """Build a minimal MangaDex chapter dict as get_manga_chapters would return it."""
    return {
        "id": f"{language}-{num}",
        "chapter": num,
        "volume": None,
        "title": title,
        "language": language,
        "pages": 20,
        "publish_at": None,
        "created_at": None,
        "updated_at": None,
        "scanlation_group": None,
        "external_url": None,
    }


class TestLanguageDedup:
    @patch("comicarr.app.manga.mangadex.get_manga_chapters")
    def test_preferred_language_wins_and_fallback_fills_gaps(self, mock_chapters):
        """Each chapter keeps its highest-priority language; lower ones fill only gaps."""
        mangadex.clear_cache()
        mock_chapters.return_value = {
            "chapters": [
                _chapter("1", "de", "Kapitel Eins"),
                _chapter("1", "en", "Chapter One"),  # en outranks de -> wins ch1
                _chapter("2", "fr", "Chapitre Deux"),
                _chapter("2", "de", "Kapitel Zwei"),  # de outranks fr -> wins ch2
                _chapter("3", "fr", "Chapitre Trois"),  # only fr available -> kept
            ],
            "pagination": {"total": 5, "limit": 100, "offset": 0, "returned": 5},
        }

        result = mangadex.get_all_chapters(MANGA_ID, languages=["en", "de", "fr"], include_unavailable=False)

        by_num = {c["chapter"]: c for c in result}
        assert by_num["1"]["language"] == "en"
        assert by_num["2"]["language"] == "de"
        assert by_num["3"]["language"] == "fr"  # fallback fills the gap
        assert len([c for c in result if c["chapter"] == "1"]) == 1  # no duplicate

    @patch("comicarr.app.manga.mangadex.get_manga_chapters")
    def test_unnumbered_chapters_are_preserved(self, mock_chapters):
        """Chapters without a number (oneshots) survive de-duplication."""
        mangadex.clear_cache()
        mock_chapters.return_value = {
            "chapters": [
                _chapter(None, "en", "Oneshot"),
                _chapter("1", "en", "Chapter One"),
            ],
            "pagination": {"total": 2, "limit": 100, "offset": 0, "returned": 2},
        }

        result = mangadex.get_all_chapters(MANGA_ID, languages=["en"], include_unavailable=False)

        assert any(c["chapter"] is None for c in result)
        assert any(c["chapter"] == "1" for c in result)


def test_unavailable_metadata_is_opt_in_and_ranks_availability_within_language(monkeypatch):
    def entry(chapter_id, number, language, unavailable=False):
        return {
            "id": chapter_id,
            "attributes": {
                "chapter": number,
                "translatedLanguage": language,
                "isUnavailable": unavailable,
                "publishAt": "2024-12-24T23:16:37+00:00",
            },
        }

    def request(path, params):
        assert path == "/chapter"
        assert params["translatedLanguage[]"] == ["en", "de"]
        if not params.get("includeUnavailable"):
            assert "includeUnavailable" not in params
            return {"result": "ok", "total": 1, "data": [entry("de-1", "1", "de")]}
        assert params["includeUnavailable"] == 1
        if params["offset"] == 0:
            return {
                "result": "ok",
                "total": 101,
                "data": [
                    entry("de-1", "1", "de"),
                    entry("en-1", "1", "en", unavailable=True),
                    entry("en-2-unavailable", "2", "en", unavailable=True),
                    entry("en-3", "3", "en"),
                ],
            }
        assert params["offset"] == 100
        return {
            "result": "ok",
            "total": 101,
            "data": [entry("en-2", "2", "en"), entry("en-3-unavailable", "3", "en", unavailable=True)],
        }

    monkeypatch.setattr(mangadex, "_make_request", request)
    monkeypatch.setattr(mangadex, "_CHAPTER_CACHE", {})
    options = {"languages": ["en", "de"], "include_unavailable": False}

    default = mangadex.get_all_chapters(MANGA_ID, **options)
    opted_in = mangadex.get_all_chapters(MANGA_ID, **options, include_unavailable_metadata=True)

    assert [chapter["id"] for chapter in default] == ["de-1"]
    assert [chapter["id"] for chapter in opted_in] == ["en-1", "en-2", "en-3"]
    assert opted_in[0]["release_date"] == "2024-12-24"
    assert opted_in[0]["unavailable"] is True
    assert mangadex.get_all_chapters(MANGA_ID, **options) == default


def test_fallback_dates_batches_and_paginates_without_a_language_filter(monkeypatch):
    monkeypatch.setattr(mangadex, "_get_languages", lambda: ["en", "de"])
    requests = []

    def entry(number, language, publication):
        return {"attributes": {"chapter": number, "translatedLanguage": language, "publishAt": publication}}

    def request(path, params):
        assert path == "/chapter"
        assert params["includeUnavailable"] == 1
        assert "translatedLanguage[]" not in params
        batch, offset = params["chapter[]"], params["offset"]
        requests.append((batch[0], len(batch), offset))
        if batch == ["200"]:
            return {"result": "ok", "total": 1, "data": [entry("200", "ru", "2025-03-03T00:00:00Z")]}
        if offset == 0:
            return {
                "result": "ok",
                "total": 101,
                "data": [entry("100", "de", "2025-01-01"), entry("101", "ru", "2025-01-02")],
            }
        return {
            "result": "ok",
            "total": 101,
            "data": [
                entry("100", "en", "2025-02-02"),
                entry("101", "fr", "2025-02-03"),
                entry("102", "en", "0000-00-00"),
            ],
        }

    monkeypatch.setattr(mangadex, "_make_request", request)

    assert mangadex.get_fallback_chapter_dates(MANGA_ID, map(str, range(100, 201))) == {
        "100": "2025-02-02",
        "101": "2025-01-02",
        "200": "2025-03-03",
    }
    assert requests == [("100", 100, 0), ("100", 100, 100), ("200", 1, 0)]


@pytest.mark.parametrize("incomplete_page", [None, {"result": "ok", "total": 101, "data": []}])
def test_fallback_dates_retry_an_incomplete_batch(monkeypatch, incomplete_page):
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(MANGADEX_LANGUAGES="en"))
    retry = False

    def page(number, language, publication, total):
        return {
            "result": "ok",
            "total": total,
            "data": [{"attributes": {"chapter": number, "translatedLanguage": language, "publishAt": publication}}],
        }

    def request(_path, params):
        if params["chapter[]"][0] == "100":
            assert params["offset"] == 0
            return page("100", "en", "2025-01-02", 1)
        assert params["chapter[]"] == ["200"]
        if params["offset"] == 0:
            return page("200", "ru", "2020-01-01", 101)
        assert params["offset"] == 100
        return page("200", "en", "2025-01-01", 101) if retry else incomplete_page

    monkeypatch.setattr(mangadex, "_make_request", request)

    dates = mangadex.get_fallback_chapter_dates(MANGA_ID, map(str, range(100, 201)))
    assert dates == {"100": "2025-01-02"}

    retry = True
    assert mangadex.get_fallback_chapter_dates(MANGA_ID, ["200"]) == {"200": "2025-01-01"}


@pytest.mark.parametrize(
    ("chosen", "asked"),
    [
        ("es", ["es", "es-la"]),
        ("es,en", ["es", "en", "es-la"]),
        ("es-la,es", ["es-la", "es"]),
        ("es-la", ["es-la"]),
        ("PT", ["pt", "pt-br"]),
        ("zh", ["zh"]),
        ("en,ja", ["en", "ja"]),
        ("", ["en"]),
    ],
)
def test_the_american_code_of_a_language_is_asked_for_last(monkeypatch, chosen, asked):
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(MANGADEX_LANGUAGES=chosen))

    assert mangadex.chapters_request(MANGA_ID)[1]["translatedLanguage[]"] == asked


def test_chapters_from_latin_america_only_fill_the_gaps(monkeypatch):
    """Whoever reads Spanish and English keeps the English chapter where there is no Spanish one of Spain."""
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(MANGADEX_LANGUAGES="es,en"))
    listed = [_chapter("1", "es-la", "a"), _chapter("1", "es", "b"), _chapter("2", "es-la", "c")]
    listed += [_chapter("2", "en", "d"), _chapter("3", "es-la", "e")]
    monkeypatch.setattr(mangadex, "get_manga_chapters", lambda *args, **kwargs: {"chapters": listed, "pagination": {}})
    mangadex.clear_cache()

    found = mangadex.get_all_chapters(MANGA_ID, include_unavailable=False)

    assert {chapter["chapter"]: chapter["language"] for chapter in found} == {"1": "es", "2": "en", "3": "es-la"}
