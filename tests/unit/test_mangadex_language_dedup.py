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
        from comicarr.app.manga import mangadex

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
        from comicarr.app.manga import mangadex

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


def test_chapters_request_includes_unavailable_when_enabled(monkeypatch):
    monkeypatch.setattr(
        runtime.current(),
        "config",
        SimpleNamespace(MANGADEX_LANGUAGES="en", MANGADEX_INCLUDE_UNAVAILABLE=False),
    )
    assert "includeUnavailable" not in mangadex.chapters_request(MANGA_ID)[1]

    monkeypatch.setattr(
        runtime.current(),
        "config",
        SimpleNamespace(MANGADEX_LANGUAGES="en", MANGADEX_INCLUDE_UNAVAILABLE=True),
    )
    assert mangadex.chapters_request(MANGA_ID)[1]["includeUnavailable"] == "1"


def test_dedup_prefers_available_entry_within_same_language(monkeypatch):
    monkeypatch.setattr(
        runtime.current(),
        "config",
        SimpleNamespace(MANGADEX_LANGUAGES="en,de", MANGADEX_INCLUDE_UNAVAILABLE=True),
    )
    listed = [
        {**_chapter("1", "en", "Unavailable EN"), "is_unavailable": True},
        {**_chapter("1", "en", "Available EN"), "is_unavailable": False},
        {**_chapter("2", "en", "Unavailable EN 2"), "is_unavailable": True},
        {**_chapter("2", "de", "Available DE 2"), "is_unavailable": False},
        {**_chapter("3", "en", "Only Unavailable EN 3"), "is_unavailable": True},
    ]
    monkeypatch.setattr(mangadex, "get_manga_chapters", lambda *args, **kwargs: {"chapters": listed, "pagination": {}})
    mangadex.clear_cache()

    found = {ch["chapter"]: ch for ch in mangadex.get_all_chapters(MANGA_ID, include_unavailable=False)}

    assert found["1"]["title"] == "Available EN"
    assert found["2"]["language"] == "en"
    assert found["2"]["title"] == "Unavailable EN 2"
    assert found["3"]["title"] == "Only Unavailable EN 3"
