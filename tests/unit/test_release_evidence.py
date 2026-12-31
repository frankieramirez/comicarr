#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""When a release name may stand in for a file name, and when the file name has the last word."""

import zipfile

import pytest

from comicarr.app.core import runtime
from comicarr.app.downloads import release_evidence
from tests.fakes import pipeline

BATMAN = {"ComicYear": "2016", "ComicVersion": "v3"}
RELEASE = "Batman.125.2022.Digital.Zone-Empire"
RANDOM = "6f2a9c0be71d4f35a8c1e90b7d264f13"


@pytest.fixture(autouse=True)
def _config(monkeypatch):
    monkeypatch.setattr(runtime.current(), "config", pipeline.default_config(IGNORE_SEARCH_WORDS=[]))


@pytest.mark.parametrize(
    "stem",
    [
        RANDOM,
        "6f2a9c0b-e71d-4f35-a8c1-e90b7d264f13",
        "125",
        "0125",
        "Batman",
        "batman125",
        "Batman 125",
        "Batman #125",
        "Batman 125 (2022)",
        "Batman (2016) 125",
        "Batman v3 125",
        "[01/12] - Batman 125 (2022) (Digital) (Zone-Empire) yEnc",
    ],
)
def test_a_name_with_nothing_against_the_release(stem):
    assert release_evidence.nothing_against("/job/%s.cbz" % stem.replace("/", "-"), RELEASE, BATMAN)


@pytest.mark.parametrize(
    "stem",
    [
        # Another issue.
        "126",
        "12",
        "batman126",
        "batman1250",
        "Batman 126",
        "Batman 125.1",
        "Batman 1",
        # Another series.
        "Superman 125",
        "superman125",
        "Superman",
        "Batman Beyond 125",
        "Batman Annual 125",
        "Absolute Batman 125 (2022)",
        # Another year or volume: a series that starts anew keeps its name and numbers.
        "Batman 125 (2023)",
        "Batman (2011) 125",
        "Batman v2 125",
        # Words that are not the release, however short or glued.
        "btm125-dcp",
        "BATMAN~1",
        "sample",
        "spiderman2099vol3no12",
        "xk7q",
        "abcdefghijklmnopqrstuvwxyz",
        "",
    ],
)
def test_a_name_that_says_something_else(stem):
    assert not release_evidence.nothing_against("/job/%s.cbz" % stem, RELEASE, BATMAN)


@pytest.mark.parametrize(
    ("release", "stem", "agrees"),
    [
        ("Batman.1", "Batman 12", False),
        ("52.017.2006", "52", False),
        ("52.017.2006", "52017", True),
        ("X-Men.97.002.2024", "97", False),
        ("Deadpool.and.Wolverine.002.2024", "Deadpool & Wolverine 002", True),
        # A release that names no issue is no evidence for one.
        ("Batman.2022.Digital", RANDOM, False),
    ],
)
def test_releases_and_series_with_numbers_in_their_names(release, stem, agrees):
    series = {"ComicYear": "2006", "ComicVersion": None}
    assert release_evidence.nothing_against("/job/%s.cbz" % stem, release, series) is agrees


@pytest.mark.parametrize(
    ("tags", "agrees"),
    [
        ("<Series>Batman</Series><Number>125</Number>", True),
        ("<Series>Batman (2016)</Series>", True),
        ("<Title>Nothing to go by</Title>", True),
        ("<Series>Batman</Series><Number>126</Number>", False),
        ("<Series>Superman</Series><Number>125</Number>", False),
        ("not XML <", True),
    ],
)
def test_the_tags_inside_a_comic_have_the_last_word(tmp_path, tags, agrees):
    path = tmp_path / ("%s.cbz" % RANDOM)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("ComicInfo.xml", "<ComicInfo>%s</ComicInfo>" % tags)
    assert release_evidence.nothing_against(str(path), RELEASE, BATMAN) is agrees


@pytest.mark.parametrize(
    ("folder", "files", "found"),
    [
        (RELEASE, ["a.cbz", "a.nfo"], "a.cbz"),
        (RELEASE + ".2", ["a.cbz"], "a.cbz"),
        (RELEASE.replace(".", " "), ["deep/er/a.cbz"], "deep/er/a.cbz"),
        (RELEASE, ["a.cbz", "a-sample.cbz", "a (covers only).cbz"], "a.cbz"),
        (RELEASE, ["a.cbz", "b.cbr"], None),
        (RELEASE, ["sample.cbz"], None),
        (RELEASE, ["a.zip"], None),
        ("complete", ["a.cbz"], None),
    ],
)
def test_only_the_jobs_own_folder_with_one_comic_counts(tmp_path, folder, files, found):
    for file in files:
        path = tmp_path / folder / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    comic = release_evidence.only_comic(RELEASE, str(tmp_path / folder), RELEASE, (".cbz", ".cbr"))
    assert comic == (str(tmp_path / folder / found) if found else None)


# A scene name and the name under which the search reads and records it.
SCENE = "DC-Batman.2016.No.125.2022.HYBRID.COMIC.eBook-GRP"
RECORDED = "Batman.125.2022.HYBRID.COMIC.eBook-GRP"


@pytest.mark.parametrize(
    ("stem", "agrees"),
    [
        (SCENE, True),
        ("DC-Batman.2016.No.125.2022.HYBRID.COMIC-GRP", True),
        ("Batman.No.125.2022.Retail.Comic", True),
        (SCENE.replace("125", "126"), False),
        (SCENE.replace("2016", "2011").replace("2022", "2012"), False),
        ("DC-Superman.2016.No.125.2022.HYBRID.COMIC-GRP", False),
    ],
)
def test_a_scene_name_is_read_as_the_search_read_it(stem, agrees):
    series = {**BATMAN, "ComicName": "Batman"}
    assert release_evidence.nothing_against("/job/%s.pdf" % stem, RECORDED, series) is agrees


def test_the_copy_of_a_torrent_is_the_folder_of_its_job(tmp_path):
    copy = "0123456789abcdef0123456789abcdef01234567.copy"
    for folder in (copy, "another"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "a.pdf").touch()

    def found(folder):
        job = release_evidence.name_of_job(str(tmp_path / folder), RECORDED)
        return release_evidence.only_comic(folder, str(tmp_path / folder), job, (".pdf",))

    assert found(copy) == str(tmp_path / copy / "a.pdf")
    assert found("another") is None
