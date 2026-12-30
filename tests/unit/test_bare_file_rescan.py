#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A rescan links files that a series' own folder names by number only, and never a doubtful one."""

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, delete, event, insert, select, update

from comicarr.app.core import db, runtime
from comicarr.app.core.tables import annuals, comics, issues, metadata
from comicarr.app.library import filechecker
from comicarr.app.series import rescan

BATMAN = "91273"


@pytest.fixture
def library(monkeypatch, tmp_path):
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    monkeypatch.setattr(db, "get_engine", lambda: engine)
    config = SimpleNamespace(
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
        DESTINATION_DIR=str(tmp_path),
    )
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)
    yield _Library(engine, tmp_path)
    engine.dispose()


class _Library:
    def __init__(self, engine, root):
        self.engine, self.root = engine, root
        self.folder = root / "Batman (2016)"

    def add(self, numbers=range(1, 21), *, name="Batman", **fields):
        """Batman (2016), monthly from June 2016, every issue Wanted."""
        self.folder.mkdir(exist_ok=True)
        series = {"ComicID": BATMAN, "ComicName": name, "ComicYear": "2016", "ComicLocation": str(self.folder)}
        series.update({"Type": "Print", "Status": "Active", **fields})
        rows = [
            {
                "IssueID": "i%s" % n,
                "ComicID": BATMAN,
                "Issue_Number": str(n),
                "Int_IssueNumber": int(n) * 1000,
                "IssueDate": "%d-%02d-01" % (2016 + (int(n) + 4) // 12, (int(n) + 4) % 12 + 1),
                "Status": "Wanted",
            }
            for n in numbers
        ]
        self.write(insert(comics).values(series), insert(issues).values(rows))

    def write(self, *statements):
        with self.engine.begin() as conn:
            for statement in statements:
                conn.execute(statement)

    def set(self, number, **fields):
        self.write(update(issues).where(issues.c.IssueID == "i%s" % number).values(fields))

    def files(self, *names):
        for name in names:
            path = self.folder / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(name.encode())

    def linked(self):
        """{issue number: file} after a rescan."""
        rescan.rescan_series(BATMAN)
        with self.engine.connect() as conn:
            rows = conn.execute(select(issues).where(issues.c.Status == "Downloaded")).mappings().all()
        return {row["Issue_Number"]: row["Location"] for row in rows}

    def have(self):
        with self.engine.connect() as conn:
            return conn.execute(select(comics.c.Have).where(comics.c.ComicID == BATMAN)).scalar_one()


@pytest.mark.parametrize(
    "name",
    [
        "007.cbz",
        "7.cbz",
        "#007.cbz",
        "Issue 007.cbz",
        "Issue #7.cbz",
        "007 (2016).cbz",
        "007 (2016) (Digital) (Zone-Empire).cbz",
        "007 - The Long Night.cbz",
        "07 (of 20).cbz",
        "Batman Issue 007.cbz",
        "Batman_Issue_007.cbz",
        "Batman (2016) Volume 01 Issue 007.cbz",
    ],
)
def test_a_file_named_by_its_number_is_linked(library, name):
    library.add()
    library.files(name)

    assert library.linked() == {"7": name}
    assert library.have() == 1


@pytest.mark.parametrize(
    ("series", "name"),
    [
        ("The Amazing Spider-Man", "Amazing Spider-Man (2016) Volume 01 Issue 007.cbz"),
        ("Batman: The Killing Joke", "Batman - The Killing Joke Issue 007.cbz"),
        ("Astérix", "Asterix Issue 007.cbz"),
        ("100 Bullets", "100 Bullets Issue 007.cbz"),
        ("52", "007.cbz"),
    ],
)
def test_the_title_in_front_may_be_written_as_files_need_it(library, series, name):
    library.add(name=series)
    library.files(name)

    assert library.linked() == {"7": name}


@pytest.mark.parametrize(
    "name",
    [
        "Superman Issue 007.cbz",
        "Batman Beyond Issue 007.cbz",
        "Annual 007.cbz",
        "Batman Annual Issue 007.cbz",
        "007 (Annual).cbz",
        "007 (Variant Cover).cbz",
        "Batman (2016) Volume 07.cbz",
        "Volume 07.cbz",
        "v07.cbz",
        "07 - I Am Gotham.cbz",
        "07 - Batman 012.cbz",
        "007 - 012.cbz",
        "007-012.cbz",
        "007.5.cbz",
        "-7.cbz",
        "7A.cbz",
        "007 (1).cbz",
        "07 (of 05).cbz",
        "007 (2011).cbz",
        "Batman (2011) Volume 02 Issue 007.cbz",
        "Batman (2017) Volume 02 Issue 010.cbz",
        "2000.cbz",
        "2016.cbz",
        "007.jpg",
        "Annuals/007.cbz",
        "Court of Owls/007.cbz",
    ],
)
def test_a_name_that_may_be_something_else_is_left_alone(library, name):
    library.add([*range(1, 21), 2000, 2016])
    # The rest of the folder is still read: a year alone as a name used to end the whole rescan.
    library.files(name, "003.cbz")

    assert library.linked() == {"3": "003.cbz"}


@pytest.mark.parametrize(
    ("names", "stray"),
    [
        (["001.cbz"], "021.cbz"),  # Another run: it has more issues.
        (["001.cbz"], "01.cbz"),  # Two runs, or a copy.
        (["001 - Court of Owls.cbz"], "001 - I Am Gotham.cbz"),
        (["Volume 01 Issue 001.cbz"], "Volume 02 Issue 002.cbz"),
    ],
)
def test_nothing_is_linked_in_a_folder_that_holds_something_else(library, names, stray):
    library.add()
    library.files(*names, stray)
    assert library.linked() == {}

    (library.folder / stray).unlink()
    assert library.linked() == {"1": names[0]}


def test_a_folder_named_after_another_run_is_left_alone(library):
    library.add(ComicYear="1940")
    library.files("001.cbz")
    assert library.linked() == {}

    library.write(update(comics).values(ComicYear="2016"))
    assert library.linked() == {"1": "001.cbz"}


@pytest.mark.parametrize("folder", ["Batman (2016)", "Batman V2016", "2016 - Batman", "Batman (2016-2020)"])
def test_the_year_of_the_folder_confirms_the_run(library, folder):
    library.folder = library.root / folder
    library.add()
    library.files("001.cbz")

    assert library.linked() == {"1": "001.cbz"}


def test_without_a_year_anywhere_nothing_is_linked(library):
    library.folder = library.root / "Batman"
    library.add(dirlocked=1)  # As a library import leaves it, also when it chose another run called Batman.
    library.files("001.cbz")
    assert library.linked() == {}

    (library.folder / "001.cbz").rename(library.folder / "001 (2016).cbz")
    assert library.linked() == {"1": "001 (2016).cbz"}


@pytest.mark.parametrize("field", ["ComicLocation", "RetainedLocations"])
def test_a_folder_that_another_series_uses_is_left_alone(library, field):
    library.add()
    library.files("001.cbz")
    path = str(library.folder) + "/"
    other = {"ComicID": "42821", "ComicName": "Batman", field: path if field == "ComicLocation" else json.dumps([path])}
    library.write(insert(comics).values(other))
    assert library.linked() == {}

    library.write(delete(comics).where(comics.c.ComicID == "42821"))
    assert library.linked() == {"1": "001.cbz"}


def test_a_library_root_is_not_a_series_folder(library):
    library.add()
    library.files("001.cbz")
    runtime.current().config.DESTINATION_DIR = str(library.folder)
    assert library.linked() == {}

    runtime.current().config.DESTINATION_DIR = str(library.root)
    assert library.linked() == {"1": "001.cbz"}


def test_a_file_that_names_the_series_comes_first(library):
    library.add()
    library.files("001.cbz", "002.cbz", "Batman 001 (2016).cbz")

    assert library.linked() == {"1": "Batman 001 (2016).cbz", "2": "002.cbz"}
    assert library.have() == 2


def test_an_issue_that_has_its_file_keeps_it(library):
    library.add()
    library.files("001.cbz", "Scan_A.cbz", "002.cbz", "003.cbz", "004.cbz")
    library.set(1, Status="Downloaded", Location="Scan_A.cbz")
    library.set(5, Status="Downloaded", Location="002.cbz")
    library.set(3, Status="Downloaded", Location="gone.cbz")
    library.set(6, Status="Downloaded", Location="004.cbz", forced_file=1)

    # Whether issues 1 and 5 stay Downloaded is not decided here. The files stay theirs.
    for _ in range(2):
        linked = library.linked()
        assert (linked["3"], linked["6"]) == ("003.cbz", "004.cbz")
        with library.engine.connect() as conn:
            rows = dict(conn.execute(select(issues.c.IssueID, issues.c.Location)).all())
        assert (rows["i1"], rows["i5"], rows["i2"], rows["i4"]) == ("Scan_A.cbz", "002.cbz", None, None)


def test_a_download_on_its_way_is_not_disturbed(library):
    library.add()
    library.files("001.cbz", "002.cbz")
    library.set(1, Status="Snatched")
    assert library.linked() == {"2": "002.cbz"}

    library.set(1, Status="Wanted")
    assert library.linked() == {"1": "001.cbz", "2": "002.cbz"}


def test_kapowarr_folders_of_two_runs_are_told_apart(library):
    library.folder = library.root / "Batman"
    library.add()
    ours = "Batman (2016) Volume 02 Issue 003.cbz"
    library.files("Volume 02 (2016)/" + ours)
    library.files("Volume 01 (2011)/Batman (2011) Volume 01 Issue 003.cbz", "Volume 01 (2011)/004.cbz")

    for _ in range(2):
        assert library.linked() == {"3": ours}


def test_an_issue_archived_with_its_file_in_place_is_downloaded_again(library):
    library.add()
    library.files("001.cbz")
    library.set(1, Status="Archived", Location="001.cbz")

    assert library.linked() == {"1": "001.cbz"}


def test_an_annual_keeps_its_file(library):
    library.add()
    runtime.current().config.ANNUALS_ON = True
    library.files("001.cbz", "002.cbz")
    annual = {"IssueID": "a1", "ComicID": BATMAN, "Issue_Number": "1", "Int_IssueNumber": 1000, "Deleted": 0}
    annual.update({"ReleaseComicID": "9", "ReleaseComicName": "Batman Annual", "IssueDate": "2016-11-01"})
    library.write(insert(annuals).values({**annual, "Status": "Downloaded", "Location": "001.cbz"}))

    assert library.linked() == {"2": "002.cbz"}


def test_the_same_issue_in_two_formats_is_one_issue(library):
    library.add()
    library.files("001.cbr", "001.cbz")

    assert list(library.linked()) == ["1"]
    assert library.have() == 1


@pytest.mark.parametrize("booktype", ["TPB", "GN", "HC", "One-Shot"])
def test_books_keep_their_own_rules(library, booktype):
    library.add(range(1, 4), Type=booktype)
    library.files("001.cbz")
    assert library.linked() == {}

    library.write(update(comics).values(Type="Print"))
    assert library.linked() == {"1": "001.cbz"}


@pytest.mark.parametrize("status", ["Active", "Paused"])
def test_a_later_rescan_changes_nothing(library, status):
    library.add(Status=status)
    library.files("001.cbz", "002.cbz")
    first = library.linked()
    writes = []

    @event.listens_for(library.engine, "before_cursor_execute")
    def seen(conn, cursor, statement, *args):
        if statement.startswith("UPDATE issues"):
            writes.append(statement)

    assert library.linked() == first == {"1": "001.cbz", "2": "002.cbz"}
    assert library.have() == 2
    assert not writes

    # A stray file that puts the folder in doubt later does not take the links back.
    library.files("099.cbz")
    assert library.linked() == first
    assert library.have() == 2


def test_a_year_alone_can_be_read_as_a_name(library):
    library.folder.mkdir()
    library.files("2000.cbz", "2000 AD 1234.cbz", "2000 A D 1235.cbz")

    found = filechecker.FileChecker(dir=str(library.folder), watchcomic="2000 AD").listFiles()["comiclist"]

    assert sorted(entry["JusttheDigits"] for entry in found) == ["1234", "1235"]
