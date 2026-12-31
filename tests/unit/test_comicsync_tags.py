#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The library scan identifies tagged folders by the ComicVine id in their files."""

import re
import tracemalloc
import zipfile
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from xml.sax.saxutils import escape

import pytest

from comicarr.app.core import runtime
from comicarr.app.metadata import comicinfo
from comicarr.app.search import mb
from comicarr.app.series import comicsync

NOTES = "Tagged with ComicTagger 1.6 using info from Comic Vine on 2024-01-01 10:00:00.  [Issue ID %s]"


class ComicVine:
    """ComicVine's three list answers. ``volumes`` maps an id to (name, year, issue count)."""

    def __init__(self):
        self.volumes = {}
        self.requests = []
        self.refuse_ids = False

    def get(self, url, **_kwargs):
        parts = urlsplit(url)
        field, value = parse_qs(parts.query)["filter"][0].split(":", 1)
        self.requests.append((parts.path.strip("/").split("/")[-1], field, value))
        if field == "id" and self.refuse_ids:
            return self._answer([], status=107, error="Rate limit exceeded")
        if parts.path.rstrip("/").endswith("issues"):
            # Issue n of volume v has the id v * 1000 + n.
            rows = [
                "<issue><id>%s</id><issue_number>1</issue_number><name>Story</name>"
                "<volume><id>%d</id><name>x</name></volume></issue>" % (issue, int(issue) // 1000)
                for issue in value.split("|")
                if int(issue) // 1000 in self.volumes
            ]
        elif field == "id":
            rows = [self._volume(int(volume)) for volume in value.split("|") if int(volume) in self.volumes]
        else:
            words = value.replace(",name:", " ").lower()
            rows = [
                self._volume(volume)
                for volume, (name, _year, _count) in self.volumes.items()
                if " ".join(re.findall(r"\w+", name)).lower() == words
            ]
        return self._answer(rows)

    def _volume(self, volume):
        name, year, count = self.volumes[volume]
        return (
            "<volume><count_of_issues>%d</count_of_issues><id>%d</id><name>%s</name><publisher><id>1</id>"
            "<name>Example Press</name></publisher><site_detail_url>https://comicvine.gamespot.com/x/4050-%d/"
            "</site_detail_url><start_year>%s</start_year></volume>" % (count, volume, escape(name), volume, year)
        )

    @staticmethod
    def _answer(rows, status=1, error="OK"):
        body = (
            "<response><error>%s</error><number_of_total_results>%d</number_of_total_results>"
            "<status_code>%d</status_code><results>%s</results></response>" % (error, len(rows), status, "".join(rows))
        )
        return SimpleNamespace(content=body.encode(), text=body, status_code=200)

    @property
    def searches(self):
        return [value.replace(",name:", " ") for _kind, field, value in self.requests if field == "name"]

    @property
    def lookups(self):
        return [request for request in self.requests if request[1] == "id"]


@pytest.fixture
def comicvine(monkeypatch):
    provider = ComicVine()
    context = runtime.current()
    config = SimpleNamespace(
        COMICVINE_API="key",
        CV_VERIFY=True,
        CV_CACHE_ENABLED=False,
        CV_SKIP_IMPRINT_VALIDATION=False,
        FOLDER_FORMAT="$Series ($Year)",
        IGNORED_PUBLISHERS=[],
        MANGADEX_ENABLED=False,
        USE_METRON_SEARCH=False,
    )
    monkeypatch.setattr(context, "config", config)
    monkeypatch.setattr(context, "cv_url", "https://comicvine.gamespot.com/api/")
    monkeypatch.setattr(context, "cv_session", provider)
    monkeypatch.setattr(context, "cv_rate_limiter", SimpleNamespace(acquire=lambda: None))
    monkeypatch.setattr(mb, "listLibrary", lambda: {})
    monkeypatch.setattr(comicsync, "_load_existing_series", lambda: {})
    return provider


def comic(path, series=None, issue_id=None, notes=NOTES, web="", member="ComicInfo.xml", xml=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("001.jpg", b"page")
        if issue_id is not None:
            notes = notes % issue_id if "%s" in notes else notes
            xml = "<ComicInfo><Series>%s</Series><Notes>%s</Notes><Web>%s</Web></ComicInfo>" % (
                escape(series),
                escape(notes),
                web,
            )
        if xml is not None:
            archive.writestr(member, xml)


@pytest.fixture
def library(comicvine, tmp_path):
    """Three tagged folders, enough for a lookup. A test adds or changes a folder."""
    for volume, name in enumerate(("Alpha", "Beta", "Gamma"), start=1):
        comicvine.volumes[volume] = (name, "2001", 10)
        for number in range(1, 4):
            comic(tmp_path / ("%s (2001)" % name) / ("%s %03d.cbz" % (name, number)), name, volume * 1000 + number)
    return tmp_path


def scan(folder):
    result = comicsync.comicScan(str(folder))
    assert result["status"] == "completed"
    return {row["series_name"]: (row["match"] or {}).get("comicid") for row in result["scan_results"]}


def test_tagged_folders_need_two_requests_per_hundred(comicvine, tmp_path):
    for volume in range(1, 151):
        comicvine.volumes[volume] = ("Series %d" % volume, "2001", 5)
        comic(tmp_path / ("Series %d (2001)" % volume) / "001.cbz", "Series %d" % volume, volume * 1000 + 1)

    assert scan(tmp_path) == {"Series %d (2001)" % volume: str(volume) for volume in range(1, 151)}
    assert [(kind, field) for kind, field, _value in comicvine.requests] == [("issues", "id"), ("volumes", "id")] * 2


def test_the_result_is_the_one_a_search_gives(comicvine, library, monkeypatch):
    tagged = comicsync.comicScan(str(library))
    assert comicvine.searches == []
    monkeypatch.setattr(comicsync, "_tagged_series", lambda *_args: {})
    searched = comicsync.comicScan(str(library))
    assert len(comicvine.searches) == 3
    assert tagged == searched


def test_the_tag_decides_between_volumes_with_the_same_title_and_year(comicvine, library):
    comicvine.volumes[4] = ("Delta", "2001", 10)
    comicvine.volumes[5] = ("Delta", "2001", 10)
    comic(library / "Delta (2001)" / "001.cbz", "Delta", 5001)
    assert scan(library)["Delta (2001)"] == "5"


@pytest.mark.parametrize(
    "tag",
    [
        {"notes": "Tagged by Comicarr using info from Comic Vine on 2026-01-01.  [CVDB%s]"},
        {"notes": "Scraped metadata from ComicVine [CVDB%s]."},
        {"notes": "none", "web": "https://comicvine.gamespot.com/delta-1/4000-4001/"},
        {"web": "https://comicvine.gamespot.com/delta-1/4000-4001/"},
        {"member": "comicinfo.xml"},
    ],
)
def test_ways_the_id_is_written(comicvine, library, tag):
    comicvine.volumes[4] = ("Delta", "2001", 10)
    comic(library / "Delta (2001)" / "001.cbz", "Delta", 4001, **tag)
    assert scan(library)["Delta (2001)"] == "4"
    assert comicvine.searches == []


@pytest.mark.parametrize(
    "tag",
    [
        {"series": "Another Title", "issue_id": 9001},
        {"series": "Delta", "issue_id": 9001},  # ComicVine names another series
        {"series": "Delta", "issue_id": 8001},  # the same title from another year
        {"series": "Delta", "issue_id": 7001},  # a collected edition with fewer issues than the folder has files
        {"series": "Delta", "issue_id": 6001},  # ComicVine does not know the issue
        {"series": "Delta", "issue_id": 9001, "notes": "Tagged with ComicTagger using info from Metron. [Issue ID %s]"},
        {"series": "Delta", "issue_id": 9001, "web": "https://comicvine.gamespot.com/delta-1/4000-4001/"},
        {"series": "Delta", "issue_id": 9001, "notes": "using info from Comic Vine"},
        {"xml": "<ComicInfo><Series>Delta</Series><Notes>Comic Vine [Issue ID 9001]"},
        {},
    ],
)
def test_a_tag_that_does_not_fit_the_folder_is_searched_for(comicvine, library, tag):
    comicvine.volumes.update(
        {
            4: ("Delta", "2001", 10),
            7: ("Delta", "2001", 1),
            8: ("Delta", "1988", 10),
            9: ("Another Title", "2001", 10),
        }
    )
    comic(library / "Delta (2001)" / "001.cbz", **tag)
    comic(library / "Delta (2001)" / "002.cbz", **tag)
    assert scan(library)["Delta (2001)"] == "4"
    assert comicvine.searches == ["Delta"]


@pytest.mark.parametrize(
    "tag",
    [
        {"series": "Another Title"},
        {"series": "Delta", "notes": "Tagged with ComicTagger using info from Metron. [Issue ID %s]"},
        {"series": "Delta", "web": "https://comicvine.gamespot.com/delta-1/4000-4002/"},
    ],
)
def test_an_unusable_tag_costs_no_lookup(comicvine, library, tag):
    comicvine.volumes[4] = ("Delta", "2001", 10)
    comic(library / "Delta (2001)" / "001.cbz", issue_id=4001, **tag)
    assert scan(library)["Delta (2001)"] == "4"
    assert "4001" not in comicvine.lookups[0][2].split("|")
    assert comicvine.searches == ["Delta"]


def test_annuals_beside_the_issues_do_not_decide(comicvine, library):
    comicvine.volumes[4] = ("Delta", "2001", 10)
    comicvine.volumes[5] = ("Delta Annual", "2001", 10)
    for number in (1, 2, 3):
        comic(library / "Delta (2001)" / ("Delta %03d.cbz" % number), "Delta", 4000 + number)
    comic(library / "Delta (2001)" / "Delta Annual 001.cbz", "Delta Annual", 5001)
    assert scan(library)["Delta (2001)"] == "4"
    assert comicvine.searches == []


def test_only_new_folders_with_a_year_are_opened_and_each_once(comicvine, library, monkeypatch):
    comic(library / "Delta" / "001.cbz", "Delta", 4001)
    opened = []
    real = zipfile.ZipFile
    monkeypatch.setattr(
        comicsync, "_find_existing_series", lambda name, _existing: {"ComicID": "1"} if name[0] == "A" else None
    )
    monkeypatch.setattr(comicsync, "_reconcile_existing_series", lambda *_args: None)
    monkeypatch.setattr(comicsync.zipfile, "ZipFile", lambda path: opened.append(path) or real(path))
    scan(library)
    assert sorted(path.rsplit("/", 1)[1] for path in opened) == ["Beta 002.cbz", "Gamma 002.cbz"]


def test_two_tagged_folders_are_searched_for(comicvine, tmp_path):
    """The lookup takes two requests, so it would save none."""
    for volume, name in ((1, "Alpha"), (2, "Beta")):
        comicvine.volumes[volume] = (name, "2001", 10)
        comic(tmp_path / ("%s (2001)" % name) / "001.cbz", name, volume * 1000 + 1)
    assert scan(tmp_path) == {"Alpha (2001)": "1", "Beta (2001)": "2"}
    assert comicvine.lookups == []


def test_a_refused_lookup_is_not_repeated_and_all_are_searched_for(comicvine, tmp_path):
    comicvine.refuse_ids = True
    for volume in range(1, 251):
        comicvine.volumes[volume] = ("Series %d" % volume, "2001", 5)
        comic(tmp_path / ("Series %d (2001)" % volume) / "001.cbz", "Series %d" % volume, volume * 1000 + 1)
    assert None not in scan(tmp_path).values()
    assert len(comicvine.lookups) == 1
    assert len(comicvine.searches) == 250


def test_metron_search_and_a_missing_key_leave_the_tags_alone(comicvine, library, monkeypatch):
    series_map = comicsync._collect_series_files(str(library))
    monkeypatch.setattr(comicsync, "_tagged_issue_id", lambda *_args: pytest.fail("opened a file"))
    monkeypatch.setattr(runtime.current().config, "USE_METRON_SEARCH", True)
    monkeypatch.setattr(runtime.current(), "metron_api", object())
    assert comicsync._tagged_series(series_map, {}) == {}
    monkeypatch.setattr(runtime.current(), "metron_api", None)
    monkeypatch.setattr(runtime.current().config, "COMICVINE_API", None)
    assert comicsync._tagged_series(series_map, {}) == {}
    assert comicvine.requests == []


XML = "<ComicInfo><Series>Delta</Series><Notes>Comic Vine [Issue ID 4001]</Notes>%s</ComicInfo>"
BOMB = (
    "<!DOCTYPE c [<!ENTITY a0 'aaaaaaaaaaaaaaaaaaaa'>%s]>"
    % "".join("<!ENTITY a%d '%s'>" % (level, "&a%d;" % (level - 1) * 10) for level in range(1, 10))
    + XML % "<Summary>&a9;</Summary>"
)


@pytest.mark.parametrize("damage", ["entities", "long", "cut", "not a zip", "empty", "bzip2", "encrypted"])
def test_damaged_and_hostile_files_are_not_used(tmp_path, damage):
    path = tmp_path / "001.cbz"
    if damage == "entities":
        comic(path, xml=BOMB)
    elif damage == "long":
        comic(path, xml=XML % ("<Summary>%s</Summary>" % (" " * 200_000_000)))
    elif damage == "bzip2":
        with zipfile.ZipFile(path, "w", zipfile.ZIP_BZIP2) as archive:
            archive.writestr("ComicInfo.xml", XML % "")
    else:
        comic(path, xml=XML % "")
        content = path.read_bytes()
        if damage == "cut":
            path.write_bytes(content[: len(content) // 2])
        elif damage == "not a zip":
            path.write_bytes(b"Rar!\x1a\x07\x01\x00" + b"x" * 1000)
        elif damage == "empty":
            path.write_bytes(b"")
        else:
            # The flag bit for a password, in both headers.
            content = bytearray(content)
            for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
                for match in re.finditer(re.escape(signature), bytes(content)):
                    content[match.start() + offset] |= 1
            path.write_bytes(bytes(content))
    assert comicsync._tagged_issue_id("Delta", [str(path)]) is None


def test_reading_a_tag_unpacks_at_most_the_limit(tmp_path):
    path = tmp_path / "001.cbz"
    comic(path, xml=XML % ("<Summary>%s</Summary>" % (" " * 100_000_000)))
    tracemalloc.start()
    try:
        comicsync._tagged_issue_id("Delta", [str(path)])
        assert tracemalloc.get_traced_memory()[1] < 10 * comicinfo.MAX_COMICINFO_BYTES
    finally:
        tracemalloc.stop()
