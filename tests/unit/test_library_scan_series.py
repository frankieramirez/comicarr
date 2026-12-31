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


"""The library scan finds the series that a folder holds among those of the same name, and says when it is not certain."""

from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from comicarr.app.core import runtime
from comicarr.app.imports.scanutil import scanned_folders
from comicarr.app.metadata import cv
from comicarr.app.search import mb
from comicarr.app.series import comicsync
from comicarr.app.series.library_match import FolderClues

BOOKS = "Trade paperbacks collecting the series."


def series(comicid, year, issues, name="Batman", description="An ongoing series.", last=None):
    return {
        "comicid": str(comicid),
        "name": name,
        "comicyear": str(year),
        "issues": str(issues),
        "lastissue": str(last or issues),
        "description": description,
        "deck": None,
        "publisher": "Example Press",
    }


def certain(folder, files, rows, is_all=True):
    title, year = comicsync._split_trailing_year(folder)
    match = FolderClues(title, year, ["/c/%s/%s.cbz" % (folder, name) for name in files]).certain_match(rows, is_all)
    return match and match["comicid"]


RUNS = [series(1, 1940, 715), series(2, 2011, 57), series(3, 2016, 170), series(4, 2016, 28, description=BOOKS)]


@pytest.mark.parametrize(
    "folder, files, is_all, expected",
    [
        ("Batman (2016)", ["Batman 001 (2016)"], True, "3"),
        ("Batman (2016)", ["Batman 001 (2016)"], False, "3"),
        ("Batman (2016)", ["001"], True, "3"),
        ("Batman (2016)", ["Batman (2016) Volume 01 Issue 101"], True, "3"),
        ("Batman (2016)", ["Batman v01 (2017)", "Batman v02 (2017)"], True, None),
        # No year in the folder: the first issue has it, or the numbers fit one run only.
        ("Batman", ["Batman 001 (2016)", "Batman 002 (2016)"], False, "3"),
        ("Batman", ["Batman 300", "Batman 301"], True, "1"),
        ("Batman", ["Batman 300", "Batman 301"], False, None),
        ("Batman", ["Batman 001", "Batman 002"], True, None),
        # Several runs in one folder.
        ("Batman", ["Batman 001 (2011)", "Batman 001 (2016)"], True, None),
        ("Batman", ["Batman 001 (2016)", "Batman 040 (2012)"], True, None),
        # The files are older than the series that the folder names.
        ("Batman (2016)", ["Batman 001 (2011)", "Batman 002 (2011)"], True, None),
        # One year beside a run, and beside none.
        ("Batman (2017)", ["Batman 001"], True, "3"),
        ("Batman (2017)", ["Batman 001"], False, None),
        ("Batman (2005)", ["Batman 001"], True, None),
        # More issues on disk than the only run of that year has.
        ("Batman (2011)", ["Batman 099"], True, None),
    ],
)
def test_the_year_and_the_numbers_decide(folder, files, is_all, expected):
    assert certain(folder, files, RUNS, is_all) == expected


def test_a_relaunch_that_keeps_the_old_numbers():
    rows = [
        series(1, 1937, 881, "Detective Comics"),
        series(2, 2011, 52, "Detective Comics"),
        series(3, 2016, 160, "Detective Comics", last=1093),
    ]
    assert certain("Detective Comics (2016)", ["Detective Comics 0934 (2016)"], rows) == "3"
    assert certain("Detective Comics", ["Detective Comics 0934"], rows) == "3"


def test_the_first_issue_of_the_series_before_a_relaunch():
    rows = [series(1, 2014, 19, "Ms. Marvel"), series(2, 2015, 38, "Ms. Marvel")]
    assert certain("Ms. Marvel (2015)", ["Ms. Marvel 001 (2014)"], rows) is None
    assert certain("Ms. Marvel (2015)", ["Ms. Marvel 001 (2015)"], rows) == "2"


@pytest.mark.parametrize(
    "folder, name",
    [
        ("Amazing Spider-Man (2018)", "The Amazing Spider-Man"),
        ("Sandman, The (2018)", "The Sandman"),
        ("Batman and Robin (2018)", "Batman & Robin"),
        ("Asterix (2018)", "Astérix"),
        ("Batman - Year One (2018)", "Batman: Year One"),
    ],
)
def test_spellings_of_one_title(folder, name):
    assert certain(folder, ["001"], [series(1, 2018, 9, name)]) == "1"


def test_books_are_not_the_issues_they_collect():
    files = ["Paper Girls v01", "Paper Girls v02"]
    run, books = series(1, 2015, 30, "Paper Girls"), series(2, 2016, 6, "Paper Girls", BOOKS)
    assert certain("Paper Girls (2015)", files, [run, books]) is None
    assert certain("Paper Girls (2016)", files, [run, books]) == "2"
    assert certain("Paper Girls (2016)", ["Paper Girls 001"], [run, books]) is None


def test_volumes_of_a_manga():
    files = ["Naruto v01", "Naruto v02"]
    rows = [series(1, 1999, 72, "Naruto"), series(2, 2003, 72, "Naruto")]
    assert certain("Naruto (2003)", files, rows) == "2"
    assert certain("Naruto (2003)", files, rows, is_all=False) is None
    assert certain("Naruto", files, rows) is None
    assert certain("Naruto", files, rows[1:]) == "2"


def test_another_title_is_offered_and_not_certain():
    rows = [series(1, 2016, 9, "Batman Annual")]
    clues = FolderClues("Batman", "2016", ["/c/Batman (2016)/001.cbz"])
    assert clues.certain_match(rows, True) is None
    match, confidence = clues.likely_match(rows)
    assert (match["comicid"], confidence < 80) == ("1", True)


class ComicVine:
    """Answers searches with ``names``: title -> [(id, name, year, issues, description[, last number])], in the order of the ids."""

    def __init__(self):
        self.names, self.requests, self.allowed = {}, [], 200

    def get(self, url, **_kwargs):
        query = {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}
        title = query["filter"].replace("name:", "").replace(",", " ")
        offset, limit = int(query["offset"]), int(query["limit"])
        self.requests.append((title, offset, limit, query.get("sort")))
        if len(self.requests) > self.allowed:
            return SimpleNamespace(content=b"<html>", status_code=420)
        rows = self.names.get(title, [])
        body = (
            "<response><error>OK</error><number_of_total_results>%d</number_of_total_results><status_code>1"
            "</status_code><results>%s</results></response>"
        ) % (
            len(rows),
            "".join(
                "<volume><count_of_issues>%d</count_of_issues><description>%s</description><first_issue><id>1</id>"
                "<name>a</name><issue_number>1</issue_number></first_issue><id>%d</id><last_issue><id>2</id><name>b"
                "</name><issue_number>%d</issue_number></last_issue><name>%s</name><publisher><id>1</id><name>DC Comics"
                "</name></publisher><site_detail_url>u</site_detail_url><start_year>%d</start_year></volume>"
                % (issues, description, comicid, last[0] if last else issues, name, year)
                for comicid, name, year, issues, description, *last in rows[offset : offset + limit]
            ),
        )
        return SimpleNamespace(content=body.encode(), status_code=200)


@pytest.fixture
def comicvine(monkeypatch):
    provider, context = ComicVine(), runtime.current()
    config = SimpleNamespace(
        COMICVINE_API="key",
        CV_VERIFY=True,
        CV_SKIP_IMPRINT_VALIDATION=False,
        FOLDER_FORMAT="$Series ($Year)",
        IGNORED_PUBLISHERS=[],
        USE_METRON_SEARCH=False,
    )
    for name, value in (
        ("config", config),
        ("cv_url", "https://comicvine.gamespot.com/api/"),
        ("cv_session", provider),
        ("cv_rate_limiter", SimpleNamespace(acquire=lambda: None)),
        ("metron_api", None),
    ):
        monkeypatch.setattr(context, name, value)
    monkeypatch.setattr(mb, "listLibrary", lambda: {})
    monkeypatch.setattr(comicsync, "_load_existing_series", lambda: {})
    monkeypatch.setattr(comicsync, "_SEARCHED_BEFORE", {}, raising=False)
    return provider


def well_known(title, wanted_year):
    """3,000 results, 50 a year from 1966. The run that began in ``wanted_year`` comes among those of its year."""
    rows = [(number, "%s %d" % (title, number), 1966 + number // 50, 5, "Words.") for number in range(1, 3001)]
    place = (wanted_year - 1966) * 50 + 25
    rows[place] = (place + 1, title, wanted_year, 170, "An ongoing series.")
    rows[3] = (4, title, 1966, 715, "An ongoing series.")
    return rows


def library(root, *folders):
    for folder in folders:
        (root / folder).mkdir()
        for number in (1, 2):
            (root / folder / ("%03d.cbz" % number)).write_bytes(b"x")


def scan(root):
    result = comicsync.comicScan(str(root))
    assert result["status"] == "completed"
    return {row["series_name"]: row for row in result["scan_results"]}


def test_the_right_run_is_found_beyond_the_first_results(comicvine, tmp_path):
    comicvine.names["Batman"] = [(n, "Batman Tales", 1950, 9, "Words.") for n in range(1, 7)] + [
        (7, "Batman", 1940, 715, "An ongoing series."),
        (8, "Batman", 2016, 170, "An ongoing series."),
    ]
    library(tmp_path, "Batman (2016)")

    match = scan(tmp_path)["Batman (2016)"]["match"]

    assert (match["comicid"], match["year"], match["confidence"]) == ("8", "2016", 100)
    assert "unsure" not in match
    assert comicvine.requests == [("Batman", 0, 100, None)]


def test_the_imprint_of_the_results_is_not_asked_for(comicvine, tmp_path, monkeypatch):
    """That can take a request for each of 100 results."""
    read, asked = cv.get_imprint_volume_and_booktype, []
    monkeypatch.setattr(
        cv,
        "get_imprint_volume_and_booktype",
        lambda series, *args, **kw: asked.append(series) or read(series, *args, **kw),
    )
    comicvine.names["Batman"] = [(8, "Batman", 2016, 170, "Words.")]
    library(tmp_path, "Batman (2016)")
    scan(tmp_path)
    assert True not in asked


def test_the_scan_knows_the_last_number_of_a_relaunch(comicvine, tmp_path):
    comicvine.names["Detective Comics"] = [(1, "Detective Comics", 2016, 160, "Words.", 1093)]
    (tmp_path / "Detective Comics (2016)").mkdir()
    (tmp_path / "Detective Comics (2016)" / "934.cbz").write_bytes(b"x")

    assert "unsure" not in scan(tmp_path)["Detective Comics (2016)"]["match"]


@pytest.mark.parametrize("year", [1966, 1987, 2016, 2025])
def test_a_well_known_title_takes_a_few_requests(comicvine, tmp_path, year):
    comicvine.names["Batman"] = well_known("Batman", year) if year != 1966 else well_known("Batman", 1990)
    library(tmp_path, "Batman (%d)" % year)

    match = scan(tmp_path)["Batman (%d)" % year]["match"]

    assert (match["name"], match["year"], match.get("unsure")) == ("Batman", str(year), None)
    assert len(comicvine.requests) <= 6


def test_every_folder_is_searched_for_before_reading_on(comicvine, tmp_path):
    comicvine.names["Aaa"] = well_known("Aaa", 2016)
    comicvine.names["Bbb"] = [(9001, "Bbb", 2016, 9, "Words.")]
    comicvine.allowed = 2
    library(tmp_path, "Aaa (2016)", "Bbb (2016)")

    rows = scan(tmp_path)

    assert rows["Bbb (2016)"]["match"]["comicid"] == "9001"
    # Refused while reading on: what the first search gave stays, and is no error.
    assert rows["Aaa (2016)"]["match"]["unsure"] is True
    assert "error" not in rows["Aaa (2016)"]
    assert comicsync.COMIC_SCAN_PROGRESS["errors"] == []


def test_uncertain_folders_do_not_keep_the_next_scan_from_the_others(comicvine, tmp_path):
    names = ["Aaa", "Bbb", "Ccc", "Ddd"]
    comicvine.names = {name: [(comicid, name, 1990, 9, "Words.")] for comicid, name in enumerate(names)}
    library(tmp_path, *("%s (2016)" % name for name in names))
    comicvine.allowed = 2

    first = scan(tmp_path)
    comicvine.allowed += len(comicvine.requests)
    second = scan(tmp_path)

    for rows in (first, second):
        assert sum(row.get("error_code") == "comicvine_refused" for row in rows.values()) == 2
    # The refused requests were for the third folder of each scan.
    asked = [title for title, *_ in comicvine.requests]
    assert sorted(asked[:2] + asked[3:5]) == names


def test_a_title_without_a_year_is_offered_and_not_ticked(comicvine, tmp_path):
    comicvine.names["Batman"] = [(1, "Batman", 1940, 715, "Words."), (2, "Batman", 2016, 170, "Words.")]
    library(tmp_path, "Batman")

    row = scan(tmp_path)["Batman"]

    assert row["match"]["unsure"] is True
    assert row["match"]["confidence"] < 80
    # It can be imported when the person ticks it.
    assert row["folder"] == str(tmp_path / "Batman")


def test_metron_answers_with_every_result_and_without_covers(comicvine, tmp_path, monkeypatch):
    from comicarr.app.metadata import metron

    listed = [
        SimpleNamespace(id=n, display_name="Batman (%d)" % n, year_began=n, issue_count=9) for n in range(1800, 2020)
    ]
    context = runtime.current()
    monkeypatch.setattr(context.config, "USE_METRON_SEARCH", True)
    monkeypatch.setattr(context, "metron_api", SimpleNamespace(series_list=lambda _query: listed))
    monkeypatch.setattr(metron, "listLibrary", lambda: {})
    monkeypatch.setattr(metron, "get_series_image", lambda _id: pytest.fail("a request for a cover"))
    library(tmp_path, "Batman (2016)")

    match = scan(tmp_path)["Batman (2016)"]["match"]

    assert (match["year"], match.get("unsure")) == ("2016", None)


def test_a_certain_folder_goes_before_one_with_more_files():
    match = {"comicid": "7"}
    results = [
        {"matched": True, "match": match, "file_count": 8, "folder": "/c/Batman (2016)"},
        {"matched": True, "match": dict(match, unsure=True), "file_count": 90, "folder": "/c/Batman"},
    ]
    assert scanned_folders(results) == {"7": "/c/Batman (2016)"}


def test_a_person_chooses_among_the_series_of_the_name(comicvine, tmp_path, monkeypatch):
    from comicarr.app.series import service

    words = "Words."
    comicvine.names["Batman"] = [(1, "Batman", 1940, 715, words), (2, "Batman", 2016, 170, words)]
    library(tmp_path, "Batman", "Batman (1940)")
    rows = scan(tmp_path)
    row = rows["Batman"]
    assert row["match"]["comicid"] == row["choices"][0]["comicid"] == "1"
    assert [(choice["comicid"], choice["year"]) for choice in row["choices"]] == [("1", "1940"), ("2", "2016")]
    assert "choices" not in rows["Batman (1940)"]
    queued = []
    monkeypatch.setattr(comicsync, "queue_library_import", queued.extend)
    scan_id = comicsync.COMIC_SCAN_ID

    # Only what the scan offered for that folder.
    for folders in ({"2": str(tmp_path / "Batman (1940)")}, {"3": row["folder"]}):
        refused = service.comic_scan_confirm(None, ["1", *folders], scan_id, folders)
        assert refused["success"] is False
        assert queued == []

    assert service.comic_scan_confirm(None, ["1", "2"], scan_id, {"2": row["folder"]})["queued"] == 2
    assert [(item["comicid"], item["seriesyear"], item["folder"]) for item in queued] == [
        ("1", "1940", str(tmp_path / "Batman (1940)")),
        ("2", "2016", str(tmp_path / "Batman")),
    ]


def test_the_choices_go_when_reading_on_settles_the_folder(comicvine, tmp_path):
    comicvine.names["Batman"] = well_known("Batman", 2016)
    comicvine.names["Batman"][5] = (6, "Batman", 1970, 9, "Words.")
    library(tmp_path, "Batman (2016)")

    row = scan(tmp_path)["Batman (2016)"]

    assert row["match"]["year"] == "2016"
    assert "choices" not in row


def test_a_series_with_more_editions_elsewhere_is_not_certain():
    ours, translated = series(1, 2015, 30), series(2, 2016, 30, description="Words.")
    translated["publisher"] = "Example Verlag"
    rows = [ours, series(3, 2015, 5, description=BOOKS), translated]
    assert certain("Batman (2016)", ["Batman 001 (2016)"], rows) is None
    assert certain("Batman (2015)", ["Batman 001 (2015)"], rows) == "1"
    # As many from each is no sign.
    assert certain("Batman (2016)", ["Batman 001 (2016)"], [ours, translated]) == "2"


def put(root, folder, *names):
    (root / folder).mkdir(parents=True, exist_ok=True)
    for name in names:
        (root / folder / (name + ".cbz")).write_bytes(b"x")


@pytest.fixture
def owned(comicvine, monkeypatch):
    """Adds series to the library. ``owned.moves`` and ``owned.rescans`` say what the scan did with them."""
    comicvine.names["Batman"] = [(1, "Batman", 1940, 715, "Words."), (2, "Batman", 2016, 170, "Words.")]
    rows, moves, rescans = [], [], []

    def add(comicid, year, location):
        rows.append({"ComicID": comicid, "ComicYear": year, "ComicLocation": str(location)})

    def upsert(_table, values, keys):
        moves.append((keys["ComicID"], values["ComicLocation"]))
        next(row for row in rows if row["ComicID"] == keys["ComicID"]).update(values)

    monkeypatch.setattr(comicsync, "_load_existing_series", lambda: {"batman": [dict(row) for row in rows]})
    monkeypatch.setattr(comicsync.db, "upsert", upsert)
    monkeypatch.setattr(comicsync, "rescan_series", lambda comicid, archive=None: rescans.append((comicid, archive)))
    return SimpleNamespace(add=add, moves=moves, rescans=rescans)


@pytest.mark.parametrize("last", ["Batman", "Batman (2016)"])
@pytest.mark.parametrize(
    "files, is_certain", [(["Batman 001 (1940)", "Batman 002 (1940)"], True), (["001", "002"], False)]
)
def test_a_series_stays_out_of_the_folder_of_another_run(
    comicvine, owned, tmp_path, monkeypatch, last, files, is_certain
):
    put(tmp_path, "Batman (2016)", "Batman 001 (2016)")
    put(tmp_path, "Batman", *files)
    owned.add("2", "2016", tmp_path / "Batman (2016)")
    monkeypatch.setattr(comicsync, "_SEARCHED_BEFORE", {last: 1})

    for _ in range(2):
        row = scan(tmp_path)["Batman"]
        assert (row["match"]["comicid"], "unsure" in row["match"]) == ("1", not is_certain)
        assert "choices" not in row and not row["already_in_library"]
    assert owned.moves == []
    assert owned.rescans == [("2", None)] * 2
    assert len(comicvine.requests) == 2


@pytest.mark.parametrize("last", ["Batman", "Batman (2016)"])
def test_a_second_folder_of_the_same_run_does_not_take_the_series(owned, tmp_path, monkeypatch, last):
    put(tmp_path, "Batman (2016)", "Batman 001 (2016)")
    put(tmp_path, "Batman", "Batman 001 (2016)", "Batman 002 (2016)")
    owned.add("2", "2016", tmp_path / "Batman (2016)")
    monkeypatch.setattr(comicsync, "_SEARCHED_BEFORE", {last: 1})

    assert all(row["reconciled"] for row in scan(tmp_path).values())
    assert owned.moves == []
    # The issues that are only in the second folder count, and its own folder has the last word.
    second = str(tmp_path / "Batman")
    assert owned.rescans[owned.rescans.index(("2", second)) + 1] == ("2", None)
    assert owned.rescans.count(("2", second)) == 1


def test_two_folders_of_one_name_and_year(owned, tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current().config, "FOLDER_FORMAT", "$Publisher/$Series ($Year)")
    for publisher in ("Old", "New"):
        put(tmp_path, publisher + "/Batman (2016)", "Batman 001 (2016)")
    owned.add("2", "2016", tmp_path / "Old" / "Batman (2016)")

    for _ in range(3):
        scan(tmp_path)
    assert owned.moves == []


@pytest.mark.parametrize("name", ["Batman", "Batman (2016)"])
@pytest.mark.parametrize("old", ["gone", "empty"])
def test_a_folder_that_moved_on_disk_is_found(comicvine, owned, tmp_path, name, old):
    put(tmp_path, name, "001", "002")
    if old == "empty":
        put(tmp_path, "Batman 2016 old")
        (tmp_path / "Batman 2016 old" / "folder.jpg").write_bytes(b"x")
    owned.add("2", "2016", tmp_path / "Batman 2016 old")

    assert scan(tmp_path)[name]["reconciled"]
    assert owned.moves == [("2", str(tmp_path / name))]
    assert comicvine.requests == []


@pytest.mark.parametrize("last", ["Batman", "Batman (2016)"])
def test_of_two_new_places_the_one_with_the_year_is_taken(owned, tmp_path, monkeypatch, last):
    put(tmp_path, "Batman (2016)", "001")
    put(tmp_path, "Batman", "001")
    owned.add("2", "2016", tmp_path / "Gone")
    monkeypatch.setattr(comicsync, "_SEARCHED_BEFORE", {last: 1})

    for _ in range(3):
        scan(tmp_path)
    assert owned.moves[-1] == ("2", str(tmp_path / "Batman (2016)"))
    assert len(owned.moves) == (1 if last == "Batman" else 2)


@pytest.mark.parametrize("name", ["Batman", "Batman (2016)"])
def test_a_series_in_a_part_of_its_folder_gets_the_whole(owned, tmp_path, name):
    put(tmp_path, name + "/Part 1", "Batman 001 (2016)")
    put(tmp_path, name + "/Part 2", "Batman 013 (2017)")
    owned.add("2", "2016", tmp_path / name / "Part 1")

    scan(tmp_path)
    assert owned.moves == [("2", str(tmp_path / name))]


def test_reading_on_does_not_offer_a_series_of_the_library(comicvine, owned, tmp_path):
    comicvine.names["Batman"] = well_known("Batman", 2016)
    ours = next(row for row in comicvine.names["Batman"] if row[1:3] == ("Batman", 2016))
    put(tmp_path, "Batman (2016)", "Batman 001 (2016)")
    put(tmp_path, "Batman", "Batman 001 (2016)")
    owned.add(str(ours[0]), "2016", tmp_path / "Batman (2016)")

    for _ in range(2):
        match = scan(tmp_path)["Batman"]["match"]
        assert match["unsure"] and match["comicid"] != str(ours[0])
    assert owned.moves == []


@pytest.mark.parametrize("last", ["Batman", "Batman (2016)"])
def test_a_series_in_the_folder_of_another_run_comes_back(owned, tmp_path, monkeypatch, last):
    put(tmp_path, "Batman (2016)", "Batman 001 (2016)")
    put(tmp_path, "Batman", "Batman 001 (1940)")
    owned.add("2", "2016", tmp_path / "Batman")
    monkeypatch.setattr(comicsync, "_SEARCHED_BEFORE", {last: 1})

    for _ in range(3):
        scan(tmp_path)
    assert owned.moves == [("2", str(tmp_path / "Batman (2016)"))]


@pytest.mark.parametrize("name, files", [("Batman (2016)", ["001"]), ("Batman", ["Batman 001 (2016)"])])
def test_a_copied_library_is_followed(owned, tmp_path, name, files):
    for disk in ("old", "new"):
        put(tmp_path / disk, name, *files)
    owned.add("2", "2016", tmp_path / "old" / name)

    scan(tmp_path / "new")
    assert owned.moves == [("2", str(tmp_path / "new" / name))]


def test_a_new_series_without_files_does_not_take_an_older_run(owned, tmp_path):
    put(tmp_path, "Batman", "Batman 001 (1940)", "Batman 002 (1940)")
    owned.add("2", "2016", tmp_path / "Batman (2016)")

    assert scan(tmp_path)["Batman"]["match"]["comicid"] == "1"
    assert owned.moves == owned.rescans == []


def test_both_runs_in_the_library_are_not_offered_again(comicvine, owned, tmp_path):
    put(tmp_path, "Batman (2016)", "Batman 001 (2016)")
    put(tmp_path, "Batman", "Batman 001 (1940)")
    owned.add("2", "2016", tmp_path / "Batman (2016)")
    owned.add("1", "1940", tmp_path / "Batman")

    assert not any(row["matched"] for row in scan(tmp_path).values())
    assert sorted(owned.rescans) == [("1", None), ("2", None)]
    assert owned.moves == comicvine.requests == []


def test_a_refused_search_moves_nothing(comicvine, owned, tmp_path):
    put(tmp_path, "Batman (2016)", "Batman 001 (2016)")
    put(tmp_path, "Batman", "Batman 001 (1940)")
    owned.add("2", "2016", tmp_path / "Batman (2016)")
    comicvine.allowed = 0

    rows = scan(tmp_path)
    assert rows["Batman"]["error_code"] == "comicvine_refused"
    assert rows["Batman (2016)"]["reconciled"]
    assert owned.moves == []


def test_the_folder_of_a_series_has_two_paths(comicvine, owned, tmp_path):
    put(tmp_path / "disk", "Batman", "001", "002")
    (tmp_path / "comics").symlink_to(tmp_path / "disk")
    owned.add("2", "2016", tmp_path / "disk" / "Batman")

    assert scan(tmp_path / "comics")["Batman"]["reconciled"]
    assert comicvine.requests == []


def test_a_series_of_the_library_is_known_among_the_results_of_metron(owned, tmp_path, monkeypatch):
    put(tmp_path, "Batman (2016)", "Batman 001 (2016)")
    put(tmp_path, "Batman", "Batman 002 (2016)", "Batman 001 (2016)")
    owned.add("2", "2016", tmp_path / "Batman (2016)")
    rows = [dict(series("metron-7", 1940, 715)), dict(series("metron-8", 2016, 170))]
    monkeypatch.setattr(mb, "findComic", lambda *_args, **_kwargs: {"results": rows})

    assert scan(tmp_path)["Batman"]["reconciled"]
    assert owned.moves == []
