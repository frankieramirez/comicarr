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
def _config(monkeypatch):
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(FOLDER_FORMAT="$Series ($Year)"), raising=False)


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
