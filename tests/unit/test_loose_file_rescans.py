#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Each loose inbox file is still followed by a rescan, without reading every library file name again."""

from collections import Counter
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from comicarr.app.common import configured, placement
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import annuals, comics, importresults, issues, metadata
from comicarr.app.imports import importinbox
from comicarr.app.imports.finalization import finalize_manual_match
from comicarr.app.library import filechecker
from comicarr.app.series import folder_rescan
from comicarr.app.series import queries as series_queries

SERIES = "4050"


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/test.db")
    db.shutdown_engine()
    metadata.create_all(db.get_engine())
    inbox = tmp_path / "inbox"
    folder = tmp_path / "Wizard (1991)"
    inbox.mkdir()
    folder.mkdir()
    monkeypatch.setattr(
        runtime.current(),
        "config",
        SimpleNamespace(
            ANNUALS_ON=False,
            MULTIPLE_DEST_DIRS=None,
            DUPECONSTRAINT="filesize",
            IGNORE_HAVETOTAL=False,
            IGNORE_TOTAL=False,
            SNATCHED_HAVETOTAL=False,
            ENFORCE_PERMS=False,
            ENABLE_TORRENTS=False,
            IGNORE_SEARCH_WORDS=[],
            READ2FILENAME=False,
            IMPORT_DIR=str(inbox),
            IMP_MOVE=True,
            IMP_RENAME=False,
            FILE_OPTS="move",
            IMP_FILE_OPTS=None,
            AUTO_IMPORT_ENABLED=True,
            AUTO_IMPORT_CONFIDENCE=80,
        ),
    )
    yield SimpleNamespace(inbox=inbox, folder=folder)
    db.shutdown_engine()


def _name(number):
    return "Wizard %s (1991).cbz" % str(number).zfill(3)


def _seed(library, numbers, *, owned=()):
    with db.get_engine().begin() as conn:
        conn.execute(
            comics.insert(),
            {
                "ComicID": SERIES,
                "ComicName": "Wizard",
                "ComicPublisher": "Wizard Press",
                "ComicYear": "1991",
                "ComicLocation": str(library.folder),
                "Type": "Print",
                "Status": "Active",
            },
        )
        conn.execute(
            issues.insert(),
            [
                {
                    "IssueID": "wiz-%s" % number,
                    "ComicID": SERIES,
                    "Issue_Number": str(number),
                    "IssueDate": "1991-01-01",
                    "Status": "Downloaded" if number in owned else "Wanted",
                    "Location": _name(number) if number in owned else None,
                }
                for number in numbers
            ],
        )
    for number in owned:
        (library.folder / _name(number)).write_bytes(b"owned")


def _rows(table, key):
    with db.get_engine().connect() as conn:
        return {row[key]: dict(row) for row in conn.execute(select(table)).mappings()}


def _downloaded():
    return {key for key, row in _rows(issues, "IssueID").items() if row["Status"] == "Downloaded"}


@pytest.fixture
def names_read(monkeypatch):
    read = Counter()
    parseit = filechecker.FileChecker.parseit

    def counted(self, path, filename, subpath=None):
        read[filename] += 1
        return parseit(self, path, filename, subpath)

    monkeypatch.setattr(filechecker.FileChecker, "parseit", counted)
    return read


@pytest.mark.usefixtures("files_have_settled")
def test_a_scan_reads_each_library_file_name_once(library, names_read):
    _seed(library, range(1, 21), owned=range(1, 11))
    for number in range(11, 21):
        (library.inbox / _name(number)).write_bytes(b"new")

    assert importinbox.inboxScan()["auto_imported"] == 10

    assert names_read == Counter({_name(number): 1 for number in range(1, 21)})
    assert _downloaded() == {"wiz-%s" % number for number in range(1, 21)}
    assert _rows(comics, "ComicID")[SERIES]["Have"] == 20
    assert not list(library.inbox.iterdir())


def test_a_comic_that_lands_while_its_folder_is_read_is_not_missing(library, monkeypatch):
    runtime.current().config.ANNUALS_ON = True
    _seed(library, range(1, 6), owned=[1, 2])
    (library.folder / _name(2)).unlink()
    annual = {"IssueID": "ann-1", "ComicID": SERIES, "Issue_Number": "1", "Status": "Snatched", "Deleted": 0}
    with db.get_engine().begin() as conn:
        conn.execute(annuals.insert(), annual | {"ReleaseComicID": "4051", "ReleaseComicName": "Wizard Annual"})
    read_folder = filechecker.FileChecker.listFiles

    def import_meanwhile(self):
        found = read_folder(self)
        for issue_id, name in (("wiz-3", _name(3)), ("ann-1", "Wizard Annual 001 (1991).cbz")):
            (library.folder / name).write_bytes(b"new")
            series_queries.mark_issue_downloaded(issue_id, name, annual=issue_id == "ann-1")
        series_queries.mark_issue_downloaded("wiz-4", "gone again.cbz")
        return found

    monkeypatch.setattr(filechecker.FileChecker, "listFiles", import_meanwhile)

    folder_rescan.force_rescan(SERIES)

    status = {key: row["Status"] for key, row in _rows(issues, "IssueID").items()}
    expected = {"wiz-1": "Downloaded", "wiz-2": "Archived", "wiz-3": "Downloaded", "wiz-4": "Archived"}
    assert status == {**expected, "wiz-5": "Wanted"}
    assert _rows(annuals, "IssueID")["ann-1"]["Status"] == "Downloaded"
    assert _rows(comics, "ComicID")[SERIES]["Have"] == 5, "three files and two in an Archived state"


def test_loose_files_of_one_title_follow_each_other():
    found = {
        "file:1": "Wizard",
        "file:2": "Batman",
        "file:3": "Wizard",
        "file:4": "Batman",
        "folder:1": "Zot",
        "folder:2": "Akira",
    }
    groups = {key: {"group_name": name, "files": []} for key, name in found.items()}

    order = [key for key, _group in importinbox._titles_together(groups)]

    assert order == ["file:2", "file:4", "file:1", "file:3", "folder:1", "folder:2"]


@pytest.mark.usefixtures("files_have_settled")
def test_every_file_is_on_record_before_the_next_one_moves(library, monkeypatch):
    _seed(library, range(1, 7), owned=(1,))
    for number in range(2, 7):
        (library.inbox / _name(number)).write_bytes(b"new")
    place = placement.place
    moved = []

    def checked(source, *args, **kwargs):
        assert _downloaded() == {"wiz-1", *moved}
        assert _rows(comics, "ComicID")[SERIES]["Have"] == (1 + len(moved) if moved else None)
        imported = [row for row in _rows(importresults, "impID").values() if row["Status"] == "Imported"]
        assert len(imported) == len(moved)
        number = int(source.rsplit("Wizard ", 1)[1][:3])
        if number == 4:
            raise placement.PlacementError("no room")
        result = place(source, *args, **kwargs)
        moved.append("wiz-%s" % number)
        return result

    monkeypatch.setattr(placement, "place", checked)

    results = importinbox.inboxScan()

    assert (results["auto_imported"], results["queued_for_review"]) == (4, 1)
    assert [path.name for path in library.inbox.iterdir()] == [_name(4)]
    assert _downloaded() == {"wiz-1", "wiz-2", "wiz-3", "wiz-5", "wiz-6"}


def test_remembered_names_still_show_what_changed_in_the_folder(library, names_read):
    _seed(library, range(1, 5), owned=(1, 2))
    with filechecker.remembered_names():
        folder_rescan.force_rescan(SERIES)
        (library.folder / _name(1)).unlink()
        (library.folder / _name(2)).write_bytes(b"a larger file than before")
        (library.folder / _name(3)).write_bytes(b"three")
        folder_rescan.force_rescan(SERIES)

    rows = _rows(issues, "IssueID")
    assert {key: row["Status"] for key, row in rows.items()} == {
        "wiz-1": "Archived",
        "wiz-2": "Downloaded",
        "wiz-3": "Downloaded",
        "wiz-4": "Wanted",
    }
    assert rows["wiz-2"]["ComicSize"] == str(len(b"a larger file than before"))
    assert names_read == Counter([_name(1), _name(2), _name(3)])


def test_names_are_read_again_for_other_settings_and_after_the_scan(library, names_read):
    (library.folder / "Magician 001 (1991).cbz").write_bytes(b"one")

    def matches(**kwargs):
        checker = filechecker.FileChecker(dir=str(library.folder), watchcomic="Wizard", **kwargs)
        return checker.listFiles()["comiccount"]

    with filechecker.remembered_names():
        assert matches() == 0
        assert matches(AlternateSearch="Magician") == 1
        assert matches() == 0
        assert names_read.total() == 2
    assert matches() == 0
    assert names_read.total() == 3


def test_a_name_the_ai_parser_may_answer_is_not_remembered(library, monkeypatch):
    (library.folder / "Wizard 001 (1991).cbz").write_bytes(b"one")
    answers = iter(("failure", "success"))

    def parseit(self, path, filename, subpath=None):
        fields = ("sub", "comicfilename", "comiclocation", "series_name", "series_volume", "alt_series", "alt_issue")
        fields += ("issue_year", "issue_number", "justthedigits", "annual_comicid", "issueid", "scangroup", "booktype")
        return {**dict.fromkeys(fields), "parse_status": next(answers)}

    monkeypatch.setattr(filechecker.FileChecker, "parseit", parseit)
    with filechecker.remembered_names():
        checked = [
            filechecker.FileChecker(dir=str(library.folder), watchcomic="Wizard").listFiles()["comiccount"]
            for _ in range(2)
        ]

    assert checked == [0, 1]


def test_a_rescan_works_out_each_number_a_fixed_number_of_times(library, monkeypatch):
    _seed(library, range(1, 61), owned=range(21, 61))
    calls = []
    issuedigits = configured.issuedigits
    monkeypatch.setattr(configured, "issuedigits", lambda number: calls.append(number) or issuedigits(number))

    folder_rescan.force_rescan(SERIES)

    # Once per issue, and twice per file: its own number and that of its issue.
    assert len(calls) == 60 + 2 * 40


def test_an_unreadable_issue_number_stops_no_file(library):
    _seed(library, ["FCBD", "1.A", "HC", "2"])
    for number in ("#1.A", "002", "#HC", "#Ashcan"):
        (library.folder / ("Wizard %s (2024).cbz" % number)).write_bytes(b"one")

    folder_rescan.force_rescan(SERIES)

    assert _downloaded() == {"wiz-1.A", "wiz-2", "wiz-HC"}, "a file goes to the issue that says the same"


def test_a_file_that_says_no_number_stays_with_its_issue(library):
    _seed(library, ["1", "FCBD"], owned=["1", "FCBD"])
    folder_rescan.force_rescan(SERIES)
    assert _downloaded() == {"wiz-1", "wiz-FCBD"}

    (library.folder / _name("FCBD")).unlink()
    folder_rescan.force_rescan(SERIES)
    assert _downloaded() == {"wiz-1"}


def test_a_comic_that_is_still_being_copied_stays_in_the_inbox(library):
    """Taking it would file the part that is there, delete the original and call the issue Downloaded."""
    _seed(library, [1])
    incoming = library.inbox / _name(1)
    incoming.write_bytes(b"the first third")
    told = []

    result = importinbox.inboxScan(tell_arriving=told.append)

    assert (result["arriving"], result["auto_imported"], result["queued_for_review"]) == (1, 0, 0)
    assert told == [1]
    assert incoming.exists() and not list(library.folder.iterdir())
    assert not _downloaded() and not _rows(importresults, "impID")


def test_a_comic_that_has_landed_is_filed(library, files_have_settled):
    _seed(library, [1])
    (library.inbox / _name(1)).write_bytes(b"whole")
    told = []

    assert importinbox.inboxScan(tell_arriving=told.append)["auto_imported"] == 1
    assert told == [0]
    assert _downloaded() == {"wiz-1"}


def _leave_in_inbox(library, *numbers):
    _seed(library, numbers)
    for number in numbers:
        (library.inbox / _name(number)).write_bytes(b"comic")
    runtime.current().config.IMP_MOVE = False
    assert importinbox.inboxScan()["auto_imported"] == len(numbers)
    assert not list(library.folder.iterdir())


def _filed(library):
    return sorted(path.name for path in library.folder.iterdir())


@pytest.mark.parametrize("operation", ("move", "copy"))
def test_files_that_stayed_are_filed_once_the_person_asks_for_it(library, files_have_settled, operation):
    _leave_in_inbox(library, 1, 2)
    config = runtime.current().config

    config.IMP_MOVE, config.IMP_FILE_OPTS = True, operation
    first, second = importinbox.inboxScan(), importinbox.inboxScan()

    assert _filed(library) == [_name(1), _name(2)]
    assert _downloaded() == {"wiz-1", "wiz-2"}
    assert (first["auto_imported"], second["auto_imported"]) == (2, 0)

    # The person removed a copy from the library: it does not come back.
    (library.folder / _name(1)).unlink()
    folder_rescan.force_rescan(SERIES)
    assert importinbox.inboxScan()["auto_imported"] == 0


@pytest.mark.parametrize("operation, filed", (("move", 1), ("copy", 0)))
def test_a_file_that_stayed_before_the_update_is_filed_where_that_is_certain(
    library, files_have_settled, operation, filed
):
    """Such a record has no mark. A copy in the import folder may be of a comic that the person deleted."""
    _leave_in_inbox(library, 1)
    with db.get_engine().begin() as conn:
        conn.execute(importresults.update().values(implog=None))
    config = runtime.current().config

    config.IMP_MOVE, config.IMP_FILE_OPTS = True, operation

    assert importinbox.inboxScan()["auto_imported"] == filed
    assert len(_filed(library)) == filed


def test_a_file_matched_by_hand_keeps_its_issue_when_it_is_filed(library, files_have_settled):
    _seed(library, [1, 2])
    odd = library.inbox / "scan from the attic 002.cbz"
    odd.write_bytes(b"comic")
    config = runtime.current().config
    config.IMP_MOVE = False
    assert importinbox.inboxScan()["queued_for_review"] == 1
    [import_id] = _rows(importresults, "impID")
    finalize_manual_match(runtime.current(), [import_id], SERIES, fallback_issue_id="wiz-2")

    config.IMP_MOVE = True
    result = importinbox.inboxScan()

    assert (result["auto_imported"], result["queued_for_review"]) == (1, 0)
    assert _filed(library) == [odd.name]
    assert _rows(importresults, "impID")[import_id]["IssueID"] == "wiz-2"


def test_a_file_that_stayed_is_not_filed_beside_a_newer_one(library, files_have_settled):
    _leave_in_inbox(library, 1)
    (library.folder / "Wizard 001 (1991) (better).cbz").write_bytes(b"a better comic")
    folder_rescan.force_rescan(SERIES)

    runtime.current().config.IMP_MOVE = True
    result = importinbox.inboxScan()

    assert (result["auto_imported"], result["queued_for_review"]) == (0, 0)
    assert len(_filed(library)) == 1 and (library.inbox / _name(1)).exists()


def test_a_file_that_stayed_and_cannot_be_filed_waits_on_the_import_page(library, files_have_settled, monkeypatch):
    _leave_in_inbox(library, 1)
    runtime.current().config.IMP_MOVE = True

    def full(*args, **kwargs):
        raise OSError("No space left on device")

    with monkeypatch.context() as patched:
        patched.setattr(placement, "place", full)
        assert importinbox.inboxScan()["auto_imported"] == 0
    assert [row["Status"] for row in _rows(importresults, "impID").values()] == ["Not Imported"]
    assert (library.inbox / _name(1)).exists()

    assert importinbox.inboxScan()["auto_imported"] == 1
    assert _filed(library) == [_name(1)]
