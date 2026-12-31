#  Copyright (C) 2026 Comicarr contributors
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

"""The library scan reads the title and the year of a series from the usual ways to name its folder."""

import re
import zipfile
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from xml.sax.saxutils import escape

import pytest

from comicarr.app.core import runtime
from comicarr.app.search import mb
from comicarr.app.series import comicsync
from comicarr.app.series.folder_names import read_name

BATMAN = [("Batman", 1940, 715), ("Batman", 2011, 57), ("Batman Annual", 2012, 2), ("Saga", 2012, 66)]


class ComicVine:
    """Finds the volumes that have all words of a search in the name, as ComicVine's list does."""

    def __init__(self):
        self.volumes = {}
        self.searches = []
        self.refuses = False

    def add(self, volumes):
        for name, year, issues in volumes:
            self.volumes[str(len(self.volumes) + 1)] = (name, year, issues)

    def id_of(self, name, year):
        return next(key for key, volume in self.volumes.items() if volume[:2] == (name, year))

    def get(self, url, **_kwargs):
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        field, value = query["filter"][0].split(":", 1)
        if parts.path.rstrip("/").endswith("issues"):
            rows = [
                "<issue><id>%s</id><issue_number>1</issue_number><name>x</name><volume><id>%s</id><name>x</name>"
                "</volume></issue>" % (issue, issue[:-3])
                for issue in value.split("|")
            ]
        else:
            keys = value.split("|")
            if field == "name":
                words = value.lower().split(",name:")
                self.searches.append(" ".join(words))
                keys = [
                    key
                    for key, (name, _year, _issues) in self.volumes.items()
                    if set(words) <= set(re.findall(r"\w+", name.lower()))
                ]
            rows = [
                "<volume><count_of_issues>%d</count_of_issues><id>%s</id><name>%s</name><publisher><id>1</id>"
                "<name>Example Press</name></publisher><site_detail_url>https://comicvine.gamespot.com/x/4050-%s/"
                "</site_detail_url><start_year>%d</start_year></volume>"
                % (self.volumes[key][2], key, escape(self.volumes[key][0]), key, self.volumes[key][1])
                for key in keys
            ]
        offset = int(query.get("offset", ["0"])[0])
        page = rows[offset : offset + int(query.get("limit", ["100"])[0])]
        body = (
            "<response><error>OK</error><number_of_total_results>%d</number_of_total_results><status_code>%d"
            "</status_code><results>%s</results></response>" % (len(rows), 107 if self.refuses else 1, "".join(page))
        )
        return SimpleNamespace(content=body.encode(), text=body, status_code=200)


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


def comics(root, folder, *names):
    (root / folder).mkdir(parents=True, exist_ok=True)
    for name in names:
        (root / folder / (name + ".cbz")).write_bytes(b"")


def scan(folder):
    result = comicsync.comicScan(str(folder))
    assert result["status"] == "completed"
    return {row["series_name"]: row for row in result["scan_results"]}


def matches(folder):
    return {name: (row["match"] or {}).get("comicid") for name, row in scan(folder).items()}


@pytest.mark.parametrize(
    "folder",
    [
        "Batman (2011-2016)",
        "Batman (2011-)",
        "Batman (2011 - Present)",
        "Batman [2011]",
        "Batman (2011) (Digital) (Group)",
        "Batman 001-052 (2011-2016) (Digital)",
        "Batman v2",
        "Batman V2011",
        "Batman v2 (2011)",
        "Batman Vol. 2 (2011)",
        "Batman, Volume 2 (2011)",
        "2011 - Batman",
        "Batman - 2011",
        "Marvel/Batman (2011)",
        "DC Comics/Batman [2011]",
        "B/Batman (2011)",
    ],
)
def test_the_run_of_that_year_is_found(comicvine, tmp_path, folder):
    comicvine.add(BATMAN)
    comics(tmp_path, folder, "Batman 001 (2011)", "Batman 002 (2011)")
    name = folder.split("/")[-1]

    (row,) = scan(tmp_path).values()

    assert (row["series_name"], row["file_count"]) == (name, 2)
    assert row["match"]["comicid"] == comicvine.id_of("Batman", 2011)
    assert row["folder"].endswith(name)
    assert comicvine.searches == ["batman"]


@pytest.mark.parametrize(
    "title",
    ["2000 AD", "Spider-Man 2099", "Batman '89", "V for Vendetta", "Sandman Volume One", "52", "1602", "V", "1985"]
    + ["Blade Runner 2049", "Space - 1999", "Blade Runner - 2019", "2012 - The End", "Hawaii 5-0", "Kick-Ass 2"]
    + ["Wonder Woman - 1984"],
)
def test_a_title_that_looks_like_such_a_name_is_kept(comicvine, tmp_path, title):
    shorter = [("AD", 2000, 5), ("Blade Runner", 1982, 2), ("Space", 1975, 9), ("The End", 2000, 9)]
    comicvine.add(shorter + [("Sandman", 1989, 75), ("Wonder Woman", 1942, 9)])
    comicvine.add([(title, 2019, 9)])
    for folder in (title, title + " (2019)", title + " (2019-2023)"):
        comics(tmp_path, folder, title + " 001 (2019)", title + " 002 (2019)")

    assert set(matches(tmp_path).values()) == {comicvine.id_of(title, 2019)}


@pytest.mark.parametrize("title", ["The Absolute Sandman Vol. 1", "Flight v2"])
def test_a_volume_that_belongs_to_the_title_is_searched_for_after_the_shorter_one(comicvine, tmp_path, title):
    shorter = title.rsplit(" v" if "v2" in title else " Vol", 1)[0]
    comicvine.add([(shorter, 1989, 5), (title, 2019, 9)])
    comics(tmp_path, title + " (2019)", title + " 001 (2019)")

    assert matches(tmp_path) == {title + " (2019)": "2"}
    assert comicvine.searches[0] == shorter.lower()


def test_a_year_in_the_title_counts_in_square_brackets_too(comicvine, tmp_path):
    comicvine.add([("Free Comic Book Day", 2007, 9)] * 9 + [("Free Comic Book Day 2012", 2012, 9)])
    comics(tmp_path, "Free Comic Book Day [2012]", "001")

    assert matches(tmp_path) == {"Free Comic Book Day [2012]": comicvine.id_of("Free Comic Book Day 2012", 2012)}
    assert comicvine.searches[0] == "free comic book day"


@pytest.mark.parametrize(
    ("folder", "files"),
    [
        # No run began in that year, and the others are not offered in its place.
        ("Batman (2015-2018)", ["Batman 040 (2015)"]),
        # Two runs in one folder.
        ("Batman (1940-2016)", ["Batman 001 (1940)", "Batman 001 (2011)"]),
        # Books that collect the series.
        ("Saga v1 (2012)", ["Saga v1 (2012) (Digital)"]),
        ("Saga Vol. 1 (2012)", ["Saga Vol. 1 (2012) (Digital)"]),
        ("Saga [2012]", ["Saga v01 (2012)", "Saga v02 (2013)"]),
        ("Saga (2012) (TPB)", ["Saga 01 (2012)"]),
        # Which run is unknown.
        ("Batman v2", ["Batman 005", "Batman 006"]),
        ("Batman v2", ["Batman 005 (2012)"]),
        # Another word in the title: another series of the year.
        ("Annual [2012]", ["Annual 001 (2012)"]),
    ],
)
def test_no_series_is_offered_on_weak_grounds(comicvine, tmp_path, folder, files):
    comicvine.add(BATMAN)
    comics(tmp_path, folder, *files)
    comics(tmp_path, "Batman (2011-2016)", "Batman 001 (2011)")

    assert matches(tmp_path) == {folder: None, "Batman (2011-2016)": comicvine.id_of("Batman", 2011)}


def test_only_a_publisher_or_a_letter_is_passed_over(comicvine, tmp_path):
    comics(tmp_path, "Hellboy/Seed of Destruction (1994)", "001")
    comics(tmp_path, "Batman/Batman (2011)", "Batman 001")
    comics(tmp_path, "Batman/Batman Annual (2012)", "Batman Annual 001")
    comics(tmp_path, "V/Volume 1 (2009)", "V 001")
    comics(tmp_path, "DC Comics/Batman (2011)/Annuals (2012)", "Batman Annual 001")
    comics(tmp_path, "DC Comics/Robin", "Robin 001")
    comics(tmp_path, "DC Comics/Annuals", "Batman Annual 002")
    comics(tmp_path, "S/Superman", "Superman 001")
    comics(tmp_path, "S/Batman (2011)", "Batman 001")

    assert sorted(comicsync._collect_series_files(str(tmp_path))) == [
        "Batman",
        "DC Comics",
        "DC Comics/Batman (2011)",
        "DC Comics/Robin",
        "Hellboy",
        "S",
        "V",
    ]


def test_a_series_below_a_publisher_needs_no_year(comicvine, tmp_path):
    comicvine.add([("Saga", 2012, 66), *BATMAN[:3]])
    comics(tmp_path, "Image/Saga", "Saga 001", "Saga 002", "cover gallery")
    comics(tmp_path, "Image/Saga/Extras", "Saga Sketchbook")
    comics(tmp_path, "DC Comics", "Batman 001 (1940)")
    comics(tmp_path, "DC Comics/Batman", *("Batman %03d (2011)" % number for number in range(1, 9)))

    rows = scan(tmp_path)

    assert {name: row["file_count"] for name, row in rows.items()} == {"Saga": 4, "Batman": 8, "DC Comics": 1}
    assert rows["Saga"]["match"]["comicid"] == comicvine.id_of("Saga", 2012)
    assert rows["Batman"]["match"]["comicid"] == comicvine.id_of("Batman", 2011)
    assert rows["Batman"]["folder"] == str(tmp_path / "DC Comics/Batman")


@pytest.mark.parametrize(
    "files",
    [
        # Series that are called like a publisher.
        {"Marvel": "Marvel 001 (2020)", "Marvel/Marvel Annual": "Marvel Annual 001 (2021)"},
        {"Vault/Arc One": "Vault 001"},
        {"Titan/Arc One": "001", "Titan/Arc Two": "007"},
        {"Valiant": "Valiant 001", "Valiant/Digital": "Digital 001"},
        # Folders that hold no series, or several.
        {"DC Comics/New 52/Batman": "Batman 001"},
        {"DC Comics/2016": "Batman 001 (2016)"},
        {"DC Comics/Vertigo/Fables": "Fables 001"},
        {"DC Comics/Specials": "Specials 001"},
        {"Image/Volume 1": "Volume 1 001"},
    ],
)
def test_a_folder_below_a_publisher_that_may_be_no_series_stays_with_it(tmp_path, files):
    for folder, name in files.items():
        comics(tmp_path, folder, name)

    assert list(comicsync._collect_series_files(str(tmp_path))) == [next(iter(files)).split("/")[0]]


def test_with_a_publisher_in_the_folder_format_nothing_is_passed_over(comicvine, tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current().config, "FOLDER_FORMAT", "$Publisher/$Series")
    comics(tmp_path, "Image Comics/Titan/Titan Annual", "Titan Annual 001")

    assert list(comicsync._collect_series_files(str(tmp_path))) == ["Image Comics/Titan"]


@pytest.mark.parametrize("folder", ["Batman (2011-2016)", "DC Comics/Batman (2011)"])
@pytest.mark.parametrize("kept", ["here", "elsewhere", "gone"])
def test_a_series_of_the_library_keeps_its_folder(comicvine, tmp_path, monkeypatch, folder, kept):
    comicvine.add(BATMAN)
    comics(tmp_path, folder, "Batman 001 (2011)", "Batman 002 (2011)")
    location = tmp_path / folder if kept == "here" else tmp_path / "Own"
    if kept == "elsewhere":
        comics(tmp_path, "Own")
    series = {"ComicID": "9", "ComicYear": "2011", "ComicLocation": str(location)}
    monkeypatch.setattr(comicsync, "_load_existing_series", lambda: {"batman": [series]})
    moved, rescanned = [], []
    monkeypatch.setattr(comicsync.db, "upsert", lambda _table, values, _keys: moved.append(values["ComicLocation"]))
    monkeypatch.setattr(comicsync, "rescan_series", rescanned.append)

    (row,) = scan(tmp_path).values()

    assert row["already_in_library"] is (kept != "elsewhere")
    assert rescanned == ([] if kept == "elsewhere" else ["9"])
    assert moved == ([str(tmp_path / folder)] if kept == "gone" else [])
    assert not row["matched"] and comicvine.searches == []


@pytest.mark.parametrize("year, linked", [("", False), (" (2011)", True)])
def test_a_series_without_files_takes_no_folder_below_a_publisher_that_may_be_another_run(
    comicvine, tmp_path, monkeypatch, year, linked
):
    """Batman (2011) was just added and has no file yet, and "DC Comics/Batman" may be the run of 1940."""
    comicvine.add(BATMAN)
    comics(tmp_path, "DC Comics/Batman", *("Batman %03d%s" % (number, year) for number in range(1, 9)))
    (tmp_path / "Batman (2011)").mkdir()
    series = {
        "ComicID": comicvine.id_of("Batman", 2011),
        "ComicName": "Batman",
        "ComicYear": "2011",
        "ComicLocation": str(tmp_path / "Batman (2011)"),
    }
    monkeypatch.setattr(comicsync, "_load_existing_series", lambda: {"batman": [series]})
    moved, rescanned = [], []
    monkeypatch.setattr(comicsync.db, "upsert", lambda _table, values, _keys: moved.append(values["ComicLocation"]))
    monkeypatch.setattr(comicsync, "rescan_series", rescanned.append)

    (row,) = scan(tmp_path).values()

    assert row["already_in_library"] is linked
    assert moved == ([str(tmp_path / "DC Comics/Batman")] if linked else [])
    assert rescanned == ([series["ComicID"]] if linked else [])


def test_tagged_files_in_such_folders_need_no_search(comicvine, tmp_path):
    comicvine.add([("Alpha", 2001, 9), ("Beta", 2001, 9), ("Gamma", 2001, 9)])
    for number, folder in enumerate(("Alpha (2001-2005)", "Beta [2001]", "DC/Gamma (2001)"), start=1):
        title = re.search(r"(\w+) [(\[]", folder)[1]
        comics(tmp_path, folder)
        with zipfile.ZipFile(tmp_path / folder / "001.cbz", "w") as archive:
            tags = "<Series>%s</Series><Notes>from Comic Vine [Issue ID %d001]</Notes>" % (title, number)
            archive.writestr("ComicInfo.xml", "<ComicInfo>%s</ComicInfo>" % tags)

    assert matches(tmp_path) == {"Alpha (2001-2005)": "1", "Beta [2001]": "2", "Gamma (2001)": "3"}
    assert comicvine.searches == []


def test_a_refusal_ends_both_searches(comicvine, tmp_path):
    comicvine.refuses = True
    comics(tmp_path, "2011 - Batman", "Batman 001 (2011)")
    comics(tmp_path, "Saga (2012-2018)", "Saga 001 (2012)")

    assert {row["error_code"] for row in scan(tmp_path).values()} == {"comicvine_refused"}
    assert comicvine.searches in (["batman"], ["saga"])


def test_a_year_to_come_is_no_series_year():
    assert read_name("Spider-Man - 2099", ["Spider-Man - 2099 001.cbz"]) == ("Spider-Man - 2099", True)
