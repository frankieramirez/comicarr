#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A manga Series added over an existing plain-title folder uses that folder."""

from types import SimpleNamespace

import pytest

from comicarr.app.core import runtime
from comicarr.app.manga import add as manga_add


@pytest.fixture(autouse=True)
def held(monkeypatch):
    """The folders that series in the library have."""
    folders = []
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(FOLDER_FORMAT="$Series ($Year)"), raising=False)
    monkeypatch.setattr(manga_add.db, "select_all", lambda _stmt: [{"ComicLocation": str(path)} for path in folders])
    return folders


def test_an_existing_plain_title_folder_is_reused(tmp_path):
    (tmp_path / "Moon Garden").mkdir()

    assert manga_add._manga_series_folder(str(tmp_path), "Moon Garden", "2019") == str(tmp_path / "Moon Garden")


def test_the_formatted_folder_is_used_when_nothing_exists(tmp_path):
    assert manga_add._manga_series_folder(str(tmp_path), "Moon Garden", "2019") == str(tmp_path / "Moon Garden (2019)")


def test_an_existing_formatted_folder_wins_over_a_plain_one(tmp_path):
    (tmp_path / "Moon Garden").mkdir()
    (tmp_path / "Moon Garden (2019)").mkdir()

    assert manga_add._manga_series_folder(str(tmp_path), "Moon Garden", "2019") == str(tmp_path / "Moon Garden (2019)")


def test_a_title_that_climbs_out_of_the_destination_is_not_reused(tmp_path):
    dest = tmp_path / "manga"
    dest.mkdir()
    (tmp_path / "outside").mkdir()

    assert manga_add._manga_series_folder(str(dest), "../outside", "2019").startswith(str(dest))


def test_two_titles_without_latin_letters_get_their_own_folders(tmp_path):
    folders = [manga_add._manga_series_folder(str(tmp_path), name, 2016) for name in ("鬼滅の刃", "약속의 네버랜드")]

    assert folders == [str(tmp_path / "鬼滅の刃 (2016)"), str(tmp_path / "약속의 네버랜드 (2016)")]


def test_a_mostly_japanese_title_keeps_its_letters_and_an_english_one_is_unchanged(tmp_path):
    def name(title):
        return manga_add._manga_series_folder(str(tmp_path), title, 2016)[len(str(tmp_path)) + 1 :]

    assert name("ドラゴンボールZ") == "ドラゴンボールZ (2016)"
    assert name("Æon Pokémon: ×2!") == "on Pokemon 2 (2016)"


def test_a_folder_made_by_hand_for_a_japanese_title_is_reused(tmp_path):
    (tmp_path / "鬼滅の刃").mkdir()

    assert manga_add._manga_series_folder(str(tmp_path), "鬼滅の刃", 2016) == str(tmp_path / "鬼滅の刃")


def test_a_long_japanese_title_can_be_created_and_no_name_is_refused_by_windows(tmp_path):
    folder = manga_add._manga_series_folder(str(tmp_path), "本好きの下剋上?/|<*>" * 12, 2016)

    name = folder[len(str(tmp_path)) + 1 :]
    assert name.startswith("本好きの下剋上---本好き") and name.endswith(" (2016)")
    assert len(name.encode()) < 143
    assert not set(name) & set('<>:"/\\|?*')


def test_a_system_that_cannot_write_the_title_gets_the_old_name(monkeypatch, tmp_path):
    def refuse(name):
        raise UnicodeEncodeError("ascii", name, 0, 1, "ordinal not in range")

    monkeypatch.setattr("comicarr.app.common.strings.os.fsencode", refuse)

    assert manga_add._manga_series_folder(str(tmp_path), "鬼滅の刃", 2016) == str(tmp_path / "(2016)")


@pytest.mark.parametrize(
    "folder_format, year, author, folder",
    [
        ("$Publisher/$Series ($Year)", 2019, "Aki Mori", "Aki Mori/Moon Garden (2019)"),
        ("$Publisher\\$Series", 2019, "Aki Mori, Ren Ito", "Aki Mori Ren Ito/Moon Garden"),
        ("$publisher/$series ($Year)", 2019, "Aki Mori", "aki mori/moon garden (2019)"),
        ("$Publisher/$Imprint/$Series $VolumeN ($Year) [$Type]", 2019, "森 あき", "森 あき/Moon Garden (2019)"),
        ("Manga - $Series $VolumeY", 2019, "Aki Mori", "Manga - Moon Garden V2019"),
        ("/$Publisher/$Series", 2019, "../..", "-/Moon Garden"),
        ("$Publisher/$Series", 2019, None, "Unknown/Moon Garden"),
        # MangaDex often has no year.
        ("$Series ($Year)", "0000", "Aki Mori", "Moon Garden"),
        ("$Year - $Series", "0000", "Aki Mori", "Moon Garden"),
        ("$Series [$Year] $VolumeY", "0000", "Aki Mori", "Moon Garden"),
        ("$Year/$Series", "0000", "Aki Mori", "Moon Garden"),
        ("($Year)", "0000", "Aki Mori", "(0000)"),
    ],
)
def test_the_whole_folder_format_is_used(monkeypatch, tmp_path, folder_format, year, author, folder):
    monkeypatch.setattr(runtime.current().config, "FOLDER_FORMAT", folder_format)

    assert manga_add._manga_series_folder(str(tmp_path), "Moon Garden", year, author) == str(tmp_path / folder)


def test_spaces_are_replaced_when_the_setting_is_on(monkeypatch, tmp_path):
    config = SimpleNamespace(FOLDER_FORMAT="$Publisher/$Series ($Year)", REPLACE_SPACES=True, REPLACE_CHAR=None)
    monkeypatch.setattr(runtime.current(), "config", config)

    folder = manga_add._manga_series_folder(str(tmp_path), "Moon Garden", 2019, "Aki Mori")

    assert folder == str(tmp_path / "Aki_Mori" / "Moon_Garden_(2019)")


@pytest.mark.parametrize(
    "folder_format, year, folder",
    [
        ("$Publisher/$Series ($Year)", 2019, "$Publisher-Moon Garden (2019)"),
        ("$Publisher/$Series ($Year)", 2019, "Moon Garden"),
        ("$Series ($Year)", "0000", "Moon Garden (0000)"),
    ],
)
def test_an_existing_folder_of_the_old_name_is_used_again(monkeypatch, tmp_path, folder_format, year, folder):
    monkeypatch.setattr(runtime.current().config, "FOLDER_FORMAT", folder_format)
    (tmp_path / folder).mkdir()

    assert manga_add._manga_series_folder(str(tmp_path), "Moon Garden", year, "Aki Mori") == str(tmp_path / folder)


def test_the_folder_of_another_series_is_not_used(tmp_path, held):
    """An undated manga has the plain title, and one of the same name and year has the same folder."""
    found = []
    for year in ("0000", 2019, 2019, 2019, "0000"):
        held.append(manga_add._manga_series_folder(str(tmp_path), "Moon Garden", year, "Aki Mori"))
        (tmp_path / held[-1]).mkdir()
        found.append(held[-1][len(str(tmp_path)) + 1 :])

    assert found == [
        "Moon Garden",
        "Moon Garden (2019)",
        "Moon Garden (2019) (2)",
        "Moon Garden (2019) (3)",
        "Moon Garden (2)",
    ]


def test_a_folder_that_holds_another_series_is_not_used(monkeypatch, tmp_path, held):
    monkeypatch.setattr(runtime.current().config, "FOLDER_FORMAT", "$Series/$Year")
    (tmp_path / "Moon Garden" / "2005").mkdir(parents=True)
    held.append(tmp_path / "Moon Garden" / "2005")

    assert manga_add._manga_series_folder(str(tmp_path), "Moon Garden", 2019) == str(tmp_path / "Moon Garden" / "2019")
