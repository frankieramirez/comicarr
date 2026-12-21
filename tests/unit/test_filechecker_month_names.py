#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A month name in a cover date is not a manga chapter or volume marker (#1655)."""

from types import SimpleNamespace

import pytest

from comicarr.app.core import runtime
from comicarr.app.library import filechecker


@pytest.fixture(autouse=True)
def _filechecker_config(monkeypatch):
    monkeypatch.setattr(
        runtime.current(),
        "config",
        SimpleNamespace(IGNORE_SEARCH_WORDS=[], ANNUALS_ON=False, READ2FILENAME=False, ENABLE_TORRENTS=False),
    )


def _parse(title):
    return filechecker.FileChecker(file=title).listFiles()


@pytest.mark.parametrize(
    "title, number",
    [
        ("Rick and Morty V2015 #012 (March 2016).cbz", "012"),
        ("Rick and Morty V2015 #011 (February 2016).cbz", "011"),
        ("Box Office Poison Color Comics (2017) #003 (March 2017).cbz", "003"),
    ],
)
def test_march_is_not_a_chapter(title, number):
    result = _parse(title)

    assert result["issue_number"] == number
    assert result["booktype"] == "issue"


@pytest.mark.parametrize("month", ["Nov", "November", "Dec", "Mar"])
def test_a_month_ending_in_v_or_c_claims_no_volume(month):
    result = _parse("Saga #012 (%s 2016).cbz" % month)

    assert result["issue_number"] == "012"
    assert result["series_volume"] is None


@pytest.mark.parametrize(
    "title, number, volume",
    [
        ("Berserk v01 ch 5.cbz", "5", "v01"),
        ("Akira Vol.2 Chapter 12.cbz", "12", "v2"),
        ("One Piece c1095 (2023).cbz", "1095", None),
        ("Blame v03c017.cbz", "017", "v03"),
    ],
)
def test_real_chapter_markers_still_parse(title, number, volume):
    result = _parse(title)

    assert result["issue_number"] == number
    assert result["booktype"] == "manga"
    if volume:
        assert result["series_volume"] == volume


@pytest.mark.parametrize("title", ["Scarlet Witch 002 (2024).cbz", "Batman Beyond the Arc 005 (2019).cbz"])
def test_a_title_word_ending_in_ch_or_c_is_not_a_chapter(title):
    result = _parse(title)

    assert result["booktype"] == "issue"
