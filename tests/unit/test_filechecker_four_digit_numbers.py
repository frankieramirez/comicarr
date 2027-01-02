#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A four-digit number too early to be a year is an issue or chapter number."""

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
        ("Moon Garden 1195.cbz", "1195"),
        ("Moon Garden 1190 (Digital).cbz", "1190"),
        ("Moon Garden 1099.cbz", "1099"),
    ],
)
def test_a_four_digit_chapter_before_1900_is_the_issue_number(title, number):
    parsed = _parse(title)

    assert parsed["series_name"] == "Moon Garden"
    assert parsed["issue_number"] == number
    assert parsed["issue_year"] is None


@pytest.mark.parametrize(
    "title, number, year",
    [
        ("Sky Patrol 1 (1940).cbz", "1", "1940"),
        ("Sky Patrol 1050 (2023).cbz", "1050", "2023"),
        ("Sky Patrol 001 (2012).cbz", "001", "2012"),
    ],
)
def test_real_years_are_still_years(title, number, year):
    parsed = _parse(title)

    assert parsed["issue_number"] == number
    assert parsed["issue_year"] == year


@pytest.mark.parametrize(
    "title, number, year",
    [
        ("Sky Patrol 2099 (2014) 007 (2015).cbz", "007", "2015"),
        ("Sky Patrol 2099 (2020) (2021).cbz", "2099", "2020"),
    ],
)
def test_a_future_year_in_the_series_name_and_two_more_years_is_read(title, number, year):
    """One such name ended the whole search, or the scan of the whole folder."""
    parsed = _parse(title)

    assert parsed["issue_number"] == number
    assert parsed["issue_year"] == year


@pytest.mark.parametrize(
    "title, series, number, year",
    [
        ("Sky.Patrol.01.of.05.2024.Digital.cbz", "Sky Patrol", "01", "2024"),
        ("Sky.Patrol.1.Of.5.2024.Digital.cbz", "Sky Patrol", "1", "2024"),
        ("Sky_Patrol_001_of_012_2024.cbz", "Sky Patrol", "001", "2024"),
        ("Sky.Patrol.89.01.of.06.2021.Digital.cbz", "Sky Patrol 89", "01", "2021"),
        ("Hall.of.Sky.01.of.04.2023.Digital.cbz", "Hall of Sky", "01", "2023"),
        ("52.03.of.52.2006.Digital.cbz", "52", "03", "2006"),
        # These were right before.
        ("Sky.Patrol.01.of.05.(2024).(Digital).cbz", "Sky Patrol", "01", "2024"),
        ("Sky Patrol 01 (of 05) (2024) (Digital).cbz", "Sky Patrol", "01", "2024"),
        ("Sky.Patrol.01.of.05.cbz", "Sky Patrol", "01", None),
        ("One.of.Us.003.2024.Digital.cbz", "One of Us", "003", "2024"),
    ],
)
def test_the_length_of_a_mini_series_is_not_part_of_its_title(title, series, number, year):
    """ "01.of.05.2024" was read as number 2024 of "Sky Patrol 01 of", and the search refused the release."""
    parsed = _parse(title)

    assert (parsed["series_name"], parsed["issue_number"], parsed["issue_year"]) == (series, number, year)
