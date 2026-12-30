#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  Comicarr is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with Comicarr.  If not, see <http://www.gnu.org/licenses/>.

"""Manga releases whose names write the title in another way than MangaDex does."""

import types

import pytest

from comicarr.app.core import runtime
from comicarr.app.manga import mangadex
from comicarr.app.manga.manga_parser import plain_letters, volume_release
from comicarr.app.manga.parse import parse_in_series_context
from comicarr.app.search import engine as search
from tests.unit.test_manga_chapter_releases import ask  # noqa: F401


@pytest.fixture
def config(monkeypatch):
    config = types.SimpleNamespace(MANGADEX_LANGUAGES="en")
    monkeypatch.setattr(runtime.current(), "config", config)
    return config


@pytest.mark.parametrize(
    ("series", "title"),
    [
        ("Spy \u00d7 Family", "Spy x Family 023 (2026)"),
        ("Spy \u00d7 Family", "Spy x Family c023 (2026)"),
        ("SPY\u00d7FAMILY", "Spy x Family c023 (2026)"),
        ("3\u00d73 Eyes", "3x3 Eyes c023 (2026)"),
        ("Pok\u00e9mon Adventures", "Pokemon Adventures 023 (2026)"),
        ("Pok\u00e9mon Adventures", "Pokemon Adventures Ch.23"),
        ("Pokemon Adventures", "Pok\u00e9mon Adventures 023 (2026)"),
        ("Pok\u00e9mon Adventures", "Pok\u00e9mon Adventures c023 (2026)"),
    ],
)
def test_a_chapter_named_in_plain_letters_is_accepted(ask, series, title):  # noqa: F811
    assert ask(title, series=series)[0] == "accepted.issue"
    assert parse_in_series_context("%s.cbz" % title, series_name=series)["chapter_number"] == 23


@pytest.mark.parametrize(
    ("series", "title"),
    [
        ("Spy \u00d7 Family", "Spy x Family Gaiden c023 (2026)"),
        ("Pok\u00e9mon", "Pokemon Adventures c023 (2026)"),
        ("Pok\u00e9mon", "Pokemon Adventures 023 (2026)"),
        ("Pok\u00e9mon Adventures 2", "Pokemon Adventures c023 (2026)"),
    ],
)
def test_plain_letters_do_not_join_two_series(ask, series, title):  # noqa: F811
    assert ask(title, series=series)[0] == "rejected.series_mismatch"


@pytest.mark.parametrize(
    ("series", "title"),
    [
        ("Kaiju No. 8", "Kaiju No. 8 v02 (2022) (Digital) (Group)"),
        ("Boys Over Flowers Season 2", "Boys Over Flowers Season 2 v02 (2018) (Digital)"),
        ("Spy \u00d7 Family", "Spy x Family v02 (2020) (Digital) (Group)"),
        ("Example", "Example - Volume 02"),
        ("Example", "Example [Volume 2]"),
        ("Example", "Example.v02.2019.Digital.Group"),
        ("Example", "Example_v02[Group]"),
        ("Example", "Example v02 - 365 Days Without Her (2018) (Digital)"),
        ("Example & Co", "Example and Co - Vol. 2"),
    ],
)
def test_a_volume_right_after_the_series_name_is_accepted(ask, series, title):  # noqa: F811
    assert ask(title, series=series, number="2", book=True)[0] == "accepted.issue"
    parsed = parse_in_series_context("%s.cbz" % title, series_name=series)
    # A bare "Vol. 2" file is read as the number 2; the import and a rescan know which volume was grabbed.
    expected = (None, 2) if "- Vol" in title else (2, None)
    assert (parsed["volume_number"], parsed["chapter_number"]) == expected


@pytest.mark.parametrize(
    ("series", "title"),
    [
        ("Gantz", "Gantz:G v02 (2019)"),
        ("Gantz", "Gantz - G - Volume 02"),
        ("Gantz:G", "Gantz v02 (2019)"),
        ("Berserk", "Berserk of Gluttony - Volume 02"),
        ("Bleach", "Bleach - Digital Colored Comics v02 (2019)"),
        ("Bleach", "Bleach (Digital Colored) - Volume 02"),
        ("Kaiju No. 8", "Kaiju No. 8 - B-Side v02 (2024)"),
        ("Kaiju No. 8", "Kaiju No. 8 v03 (2022)"),
        ("Kaiju No. 8", "Kaiju No. 8 v02 (Light Novel) (2022)"),
        ("Kaiju No. 8", "Kaiju No. 8 v02 (French)"),
        ("Kaiju No. 8", "Kaiju No. 8 v02 c012"),
        ("Boys Over Flowers", "Boys Over Flowers Season 2 v02 (2018)"),
        ("Example", "Example - Volume 02-05"),
        ("Example", "Example - Volume 02 - Volume 05"),
        ("Example", "Example - Volume 02 005"),
        ("Example", "Example v02.5 (2019)"),
    ],
)
def test_another_book_is_still_refused(ask, series, title):  # noqa: F811
    assert ask(title, series=series, number="2", book=True)[0].startswith("rejected.")


def test_only_accents_on_latin_letters_are_dropped():
    assert plain_letters("Caf\u00e9 Ky\u014d \u00d7 Cafe\u0301") == "Cafe Kyo x Cafe"
    for kept in ("\u304c\u30ac", "\u2161", "\u2122", "\u00bd", "\u041d\u0430\u0439"):
        assert plain_letters(kept) == kept


def test_a_volume_needs_the_name_right_in_front():
    assert volume_release("Example v02 (2019)", "Example") == {"series": "Example", "volume": "02", "year": "2019"}
    assert volume_release("Example (2018) v02", "Example", "2018")["volume"] == "02"
    assert volume_release("Example 2 v02", "Example") is None
    assert volume_release("Other Example v02", "Example") is None


@pytest.mark.parametrize(
    ("name", "query"),
    [
        ("Shino-chan Can't Say Her Name c012", "Shino-chan Say Her Name c012"),
        ("Frieren: Beyond Journey\u2019s End", "Frieren: Beyond End"),
        ("Hell's Paradise", "Hell's Paradise"),
        ("Hell\u2019s Paradise chapter 012", "Hell's Paradise chapter 012"),
        ("The Devil's Line vol 03", "The Devil's Line vol 03"),
        ("Pok\u00e9mon Adventures", "Pokemon Adventures"),
        ("SPY\u00d7FAMILY c012", "SPY x FAMILY c012"),
        ("3\u00d73 Eyes", "3x3 Eyes"),
        ("\u9032\u6483\u306e\u5de8\u4eba", "\u9032\u6483\u306e\u5de8\u4eba"),
        ("Kaiju No. 8", "Kaiju No. 8"),
    ],
)
def test_a_query_leaves_out_what_is_written_in_two_ways(name, query):
    assert search.manga_query(name) == query


def test_alternate_titles_are_english_and_romaji_first(config):
    attributes = {
        "originalLanguage": "ja",
        "altTitles": [
            {"fr": "Titre"},
            {"en": "The Example"},
            {"en": "the example!"},
            {"en": "Example: Second Name"},
            {"en": "Third! Name"},
            {"tr": "Ornek"},
            {"ja": "\u4f8b"},
            {"ja-ro": "Rei!!"},
            {"en": "Series"},
        ],
    }
    titles = mangadex._titles_for_search(attributes, "Series")
    assert titles == ["The Example", "Rei", "Example: Second Name", "Third Name", "\u4f8b"]
    config.MANGADEX_LANGUAGES = "fr,en"
    assert mangadex._titles_for_search(attributes, "Series")[:3] == ["Titre", "The Example", "Rei"]
    # What is stored is split at "!" and "#" again.
    names = [entry["ComicName"] for entry in search.gen_altnames("Series", "##".join(titles), None, "want")]
    assert names == ["Series", *titles]


@pytest.mark.parametrize(
    ("filename", "chapter"),
    [
        ("Example_Tales_172_GRP.cbz", 172),
        ("Example_Tales_02.cbz", 2),
        ("Example_Tales_12.5_[Group].cbz", 12.5),
        ("Example_Tales_2019_GRP.cbz", None),
        ("Example_Tales_12_Extra.cbz", None),
        ("Example_Tales_12_RAW.cbz", None),
        ("Example_Tales_12-15_GRP.cbz", None),
        ("Example_Tales_Two_12_GRP.cbz", None),
        ("Other_Tales_12_GRP.cbz", None),
    ],
)
def test_an_underscored_number_is_the_chapter_that_was_grabbed(filename, chapter):
    parsed = parse_in_series_context(filename, series_name="Example Tales")
    assert (parsed and parsed["chapter_number"]) == chapter


def test_an_underscored_number_is_a_volume_in_a_folder_of_volumes():
    context = {"bare_number_mode": "volumes", "release_names": False}
    parsed = parse_in_series_context("Example_02_GRP.cbz", series_name="Example", context=context)
    assert (parsed["volume_number"], parsed["chapter_number"]) == (2, None)


def test_other_readings_of_a_file_stay():
    for filename, chapter, volume in (("Example 2.cbz", 2, None), ("Example v02 c002.cbz", 2, 2)):
        parsed = parse_in_series_context(filename, series_name="Example")
        assert (parsed["chapter_number"], parsed["volume_number"]) == (chapter, volume)
    assert parse_in_series_context("Example v02.5 (2019).cbz", series_name="Example") is None
