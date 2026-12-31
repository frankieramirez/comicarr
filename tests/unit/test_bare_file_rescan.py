#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A rescan links files that a series' own folder names by number only, and never a doubtful one."""

import io
import json
import os
import zipfile
from types import SimpleNamespace
from xml.sax.saxutils import escape

import pytest
import rarfile
from sqlalchemy import create_engine, delete, event, func, insert, select, update

from comicarr.app.core import db, runtime
from comicarr.app.core.tables import annuals, comics, issues, metadata
from comicarr.app.library import filechecker
from comicarr.app.series import bare_files, rescan
from tests.fakes.rar import rar_archive

BATMAN = "91273"


def comic(comment="", pages=22, **tags):
    """The bytes of a CBZ. ``comment`` makes files differ in size."""
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for page in range(pages):
            archive.writestr("%03d.jpg" % page, b"")
        if tags:
            xml = "".join("<%s>%s</%s>" % (name, escape(str(value)), name) for name, value in tags.items())
            archive.writestr("ComicInfo.xml", "<ComicInfo>%s</ComicInfo>" % xml)
        archive.comment = comment.encode()
    return data.getvalue()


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
        self.engine, self.root, self.config = engine, root, runtime.current().config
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
            path.write_bytes(comic(name))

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


BY_COMICVINE = "Tagged with ComicTagger using info from Comic Vine on 2024-01-01.  [Issue ID %s]"
RIGHT = {"Series": "Batman", "Number": 7, "Year": 2016}


@pytest.fixture
def opened(monkeypatch):
    """The names of the files that the rescan opens, in order."""
    names = []

    def recorded(path, *args):
        names.append(os.path.basename(path))
        return open(path, *args)

    monkeypatch.setattr(bare_files, "open", recorded, raising=False)
    return names


@pytest.mark.parametrize(
    "tags",
    [
        {**RIGHT, "Series": "Superman"},
        {**RIGHT, "Series": "Batwoman"},
        {**RIGHT, "Series": "Batman: I Am Gotham"},
        {**RIGHT, "Number": 8},
        {**RIGHT, "Number": "7.5"},
        {**RIGHT, "Year": 2012},
        {**RIGHT, "Volume": 2011},
        {**RIGHT, "Format": "TPB"},
        {**RIGHT, "Format": "Trade Paper Back"},
        {**RIGHT, "Notes": BY_COMICVINE % 999},
    ],
)
def test_a_file_whose_tags_name_another_comic_is_left_alone(library, tags):
    library.add()
    library.write(update(issues).values(IssueID=func.replace(issues.c.IssueID, "i", "5300")))
    library.files("003.cbz")
    (library.folder / "003.cbz").write_bytes(comic(**{**RIGHT, "Number": 3}))
    (library.folder / "007.cbz").write_bytes(comic(**tags))

    assert library.linked() == {"3": "003.cbz"}


@pytest.mark.parametrize(
    ("name", "tags"),
    [
        ("Batman", {**RIGHT, "Series": "The Batman"}),
        ("Batman", {**RIGHT, "Series": "BATMAN (2016)"}),
        ("Batman", {**RIGHT, "Series": "Batman Vol. 3", "Volume": 3}),
        ("Batman & Robin", {**RIGHT, "Series": "Batman and Robin"}),
        ("Astérix", {**RIGHT, "Series": "Asterix"}),
        ("Batman", {**RIGHT, "Series": "Der dunkle Ritter"}),  # An alternate name of the series.
        ("Batman", {**RIGHT, "Number": "007", "Year": 2017}),
        ("Batman", {**RIGHT, "Year": 2019, "Volume": 2016}),
        ("Batman", {"Series": "Dark Knight", "Number": 1, "Year": 1999, "Notes": BY_COMICVINE % 53007}),
        ("Batman", {**RIGHT, "Notes": "Tagged with ComicTagger using info from Metron.  [Issue ID 999]"}),
        ("Batman", {"Summary": "Nothing that tells."}),
    ],
)
def test_tags_that_say_the_same_in_another_way_do_not_matter(library, name, tags):
    library.add(name=name, AlternateSearch="Der dunkle Ritter##Batman Rebirth!!77")
    library.write(update(issues).values(IssueID="53007").where(issues.c.IssueID == "i7"))
    library.files("001.cbz", "002.cbz")
    (library.folder / "007.cbz").write_bytes(comic(**tags))
    (library.folder / "008.cbz").write_bytes(comic(**{**RIGHT, "Series": "Superman", "Number": 8}))

    # Two issues are linked first: files without tags are left alone beside one of another comic.
    (library.folder / "008.cbz").rename(library.folder / "008.part")
    assert library.linked() == {"1": "001.cbz", "2": "002.cbz", "7": "007.cbz"}
    (library.folder / "008.part").rename(library.folder / "008.cbz")
    assert library.linked() == {"1": "001.cbz", "2": "002.cbz", "7": "007.cbz"}


def test_files_without_tags_are_left_alone_beside_more_of_another_run(library):
    library.add()
    for number in range(1, 5):
        (library.folder / ("%03d.cbz" % number)).write_bytes(comic(Series="Batman", Number=number, Year=2011))
    library.files("005.cbz", "006.cbz")

    for _ in range(2):
        assert library.linked() == {}


def test_one_stray_file_does_not_hold_back_the_rest(library):
    library.add()
    names = ["001.cbz", "002.cbz", "003.cbz"]
    library.files(*names)
    (library.folder / "004.cbz").write_bytes(comic(Series="Superman", Number=4))

    for _ in range(2):
        assert sorted(library.linked().values()) == names


def test_books_are_not_issues(library):
    library.add()
    names = ["%02d.cbz" % number for number in range(1, 6)]
    for name in names:
        (library.folder / name).write_bytes(comic(name, pages=140))
    for _ in range(2):
        assert library.linked() == {}

    # With only five issues known, five books would be one for each issue. So these are long issues.
    library.write(delete(issues).where(issues.c.Int_IssueNumber > 5000))
    assert sorted(library.linked().values()) == names


@pytest.mark.parametrize("linked_before", [True, False])
def test_one_long_issue_among_others_is_linked(library, linked_before):
    library.add()
    (library.folder / "001.cbz").write_bytes(comic(pages=100))
    assert library.linked() == {}

    names = ["%03d.cbz" % number for number in range(2, 7)]
    if linked_before:
        (library.folder / "001.cbz").rename(library.folder / "001.part")
        library.files(*names)
        assert sorted(library.linked().values()) == names
        (library.folder / "001.part").rename(library.folder / "001.cbz")
    library.files(*names)
    assert sorted(library.linked().values()) == ["001.cbz", *names]


def test_the_pages_of_a_rar_are_counted_without_an_unrar_tool(library, monkeypatch):
    monkeypatch.setattr(rarfile, "tool_setup", lambda *_args, **_options: pytest.fail("ran a tool"))
    library.add()
    path = library.folder / "001.cbr"
    path.write_bytes(rar_archive({"%03d.jpg" % page: b"x" for page in range(140)}))
    assert library.linked() == {}

    path.write_bytes(rar_archive({"%03d.jpg" % page: b"x" for page in range(22)}))
    assert library.linked() == {"1": "001.cbr"}


@pytest.mark.parametrize("name", ["001.cbz", "001.cbr", "001.cb7", "001.pdf"])
def test_a_file_whose_pages_cannot_be_counted_goes_with_the_others(library, name):
    library.add()
    (library.folder / name).write_bytes(b"cut off")
    assert library.linked() == {}

    others = ["%03d.cbz" % number for number in range(2, 7)]
    library.files(*others)
    assert sorted(library.linked().values()) == [name, *others]


def test_a_file_that_cannot_be_read_now_is_linked_later(library, monkeypatch):
    library.add()
    library.files("001.cbz", "015.cbz")

    def locked(path, *args):
        if path.endswith("015.cbz"):
            raise PermissionError(13, "in use", path)
        return open(path, *args)

    monkeypatch.setattr(bare_files, "open", locked, raising=False)
    assert library.linked() == {"1": "001.cbz"}

    monkeypatch.undo()
    monkeypatch.setattr(db, "get_engine", lambda: library.engine)
    monkeypatch.setattr(runtime.current(), "config", library.config, raising=False)
    assert library.linked() == {"1": "001.cbz", "15": "015.cbz"}


def test_a_file_is_opened_once(library, opened):
    library.add()
    (library.folder / "011.cbz").write_bytes(comic(Series="Batman", Number=11))
    (library.folder / "012.cbz").write_bytes(comic(Series="Superman", Number=12))
    assert library.linked() == {"11": "011.cbz"}
    assert sorted(opened) == ["011.cbz", "012.cbz"]

    library.linked()
    assert len(opened) == 2

    (library.folder / "012.cbz").write_bytes(comic(Series="Batman", Number=12))
    assert library.linked() == {"11": "011.cbz", "12": "012.cbz"}
    assert opened[2:] == ["012.cbz"]


def test_a_file_in_a_folder_inside_is_looked_into(library):
    library.add()
    names = ["Batman (2016) Volume 01 Issue %03d.cbz" % number for number in (1, 2, 3)]
    library.files(*("Volume 01 (2016)/" + name for name in names))
    path = library.folder / "Volume 01 (2016)" / "Batman (2016) Volume 01 Issue 004.cbz"
    path.write_bytes(comic(Series="Superman", Number=4))

    assert sorted(library.linked().values()) == names
