#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Characterization tests for the series rescan seam (#1205).

They pin what ``folder_rescan.force_rescan`` does today when ``comicarr/app/`` calls it
through ``comicarr.app.series.rescan``. The real FileChecker reads a temp folder;
nothing touches the network.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, event, select, text

from comicarr.app.core import db, runtime
from comicarr.app.core.tables import annuals, comics, issues, metadata, snatched
from comicarr.app.series import folder_rescan, rescan
from tests.query_count import count_statements


def _config():
    return SimpleNamespace(
        ANNUALS_ON=False,
        MULTIPLE_DEST_DIRS=None,
        DUPECONSTRAINT="filesize",
        IGNORE_HAVETOTAL=False,
        IGNORE_TOTAL=False,
        SNATCHED_HAVETOTAL=False,
        ENFORCE_PERMS=False,
        AUTOWANT_ALL=False,
        CHGROUP=None,
        CHMOD_DIR="0777",
        CHMOD_FILE="0660",
        CHOWNER=None,
        ENABLE_TORRENTS=False,
        IGNORE_SEARCH_WORDS=[],
        READ2FILENAME=False,
    )


@pytest.fixture
def engine(monkeypatch):
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    monkeypatch.setattr(db, "get_engine", lambda: engine)
    monkeypatch.setattr(runtime.current(), "config", _config(), raising=False)
    yield engine
    engine.dispose()


def _seed_comic(engine, folder, *, status="Active", issue_rows=()):
    with engine.begin() as conn:
        conn.execute(
            comics.insert(),
            {
                "ComicID": "4050",
                "ComicName": "Wizard",
                "ComicPublisher": "Wizard Press",
                "ComicYear": "1991",
                "ComicLocation": str(folder),
                "Type": "Print",
                "Status": status,
                "Total": len(issue_rows),
            },
        )
        for issue_id, number, issue_status, location in issue_rows:
            conn.execute(
                issues.insert(),
                {
                    "IssueID": issue_id,
                    "ComicID": "4050",
                    "ComicName": "Wizard",
                    "Issue_Number": number,
                    "Int_IssueNumber": int(number) * 1000,
                    "IssueDate": "1991-0%s-01" % number,
                    "Status": issue_status,
                    "Location": location,
                },
            )


def _issue_rows(engine, table=issues):
    with engine.connect() as conn:
        return {row["IssueID"]: row for row in conn.execute(select(table)).mappings()}


def _have(engine):
    with engine.connect() as conn:
        return conn.execute(select(comics.c.Have).where(comics.c.ComicID == "4050")).scalar_one()


def _stub_listing(monkeypatch, folder, files):
    entries = [
        dict(
            ComicFilename=name,
            ComicLocation=str(folder),
            ComicSize=size,
            JusttheDigits=digits,
            AnnualComicID=annual_id,
        )
        for name, size, digits, annual_id in files
    ]
    checker = MagicMock()
    checker.listFiles.return_value = {"comiccount": len(entries), "comiclist": entries}
    monkeypatch.setattr(folder_rescan.filechecker, "FileChecker", lambda **kwargs: checker)


def test_a_file_that_appears_marks_its_wanted_issue_downloaded(engine, tmp_path):
    folder = tmp_path / "Wizard (1991)"
    folder.mkdir()
    (folder / "Wizard 001 (1991).cbz").write_bytes(b"issue one")
    _seed_comic(engine, folder, issue_rows=[("wiz-1", "1", "Wanted", None), ("wiz-2", "2", "Wanted", None)])

    rescan.rescan_series("4050")

    rows = _issue_rows(engine)
    assert rows["wiz-1"]["Status"] == "Downloaded"
    assert rows["wiz-1"]["Location"] == "Wizard 001 (1991).cbz"
    assert rows["wiz-1"]["ComicSize"] == str(len(b"issue one"))
    assert rows["wiz-2"]["Status"] == "Wanted"
    assert _have(engine) == 1


def test_a_second_scan_writes_only_the_issue_whose_file_changed(engine, tmp_path):
    folder = tmp_path / "Wizard (1991)"
    folder.mkdir()
    for number in (1, 2, 3):
        (folder / f"Wizard 00{number} (1991).cbz").write_bytes(b"issue")
    _seed_comic(engine, folder, issue_rows=[(f"wiz-{n}", str(n), "Wanted", None) for n in (1, 2, 3)])
    rescan.rescan_series("4050")
    first = _issue_rows(engine)
    updated = []

    @event.listens_for(engine, "before_cursor_execute")
    def record(_conn, _cursor, statement, parameters, _context, executemany):
        if statement.startswith("UPDATE issues"):
            updated.append(len(parameters) if executemany else 1)

    rescan.rescan_series("4050")
    assert updated == []
    assert _issue_rows(engine) == first
    assert _have(engine) == 3

    (folder / "Wizard 002 (1991).cbz").write_bytes(b"a better copy")
    rescan.rescan_series("4050")
    assert updated == [1]
    assert _issue_rows(engine)["wiz-2"]["ComicSize"] == str(len(b"a better copy"))


def test_a_rescan_never_reads_the_issues_of_other_series_by_status(engine, tmp_path):
    folder = tmp_path / "Wizard (1991)"
    folder.mkdir()
    (folder / "Wizard 001 (1991).cbz").write_bytes(b"issue one")
    _seed_comic(engine, folder, issue_rows=[("wiz-1", "1", "Wanted", None), ("wiz-2", "2", "Downloaded", "gone.cbz")])
    runtime.current().config.IGNORE_HAVETOTAL = True
    runtime.current().config.IGNORE_TOTAL = True
    runtime.current().config.SNATCHED_HAVETOTAL = True
    # SQLite breaks a tie between indexes by their age, and the order in which a
    # new database gets them is random. Make the status index the one it prefers.
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX issues_status"))
        conn.execute(text("CREATE INDEX issues_status ON issues (Status)"))
    plans = []

    @event.listens_for(engine, "before_cursor_execute")
    def explain(conn, _cursor, statement, parameters, _context, executemany):
        if "FROM issues" in statement and not executemany:
            rows = conn.connection.cursor().execute("EXPLAIN QUERY PLAN " + statement, parameters)
            plans.extend(row[3] for row in rows)

    rescan.rescan_series("4050")

    assert plans
    assert [plan for plan in plans if "ComicID=?" not in plan and "IssueID=?" not in plan] == []


def test_an_issue_changed_while_its_folder_is_read_is_set_to_the_file_found(engine, tmp_path, monkeypatch):
    folder = tmp_path / "Wizard (1991)"
    folder.mkdir()
    (folder / "Wizard 001 (1991).cbz").write_bytes(b"issue")
    _seed_comic(engine, folder, issue_rows=[("wiz-1", "1", "Wanted", None)])
    rescan.rescan_series("4050")
    first = _issue_rows(engine)
    match = folder_rescan.configured.issuedigits

    def change_then_match(number):
        with engine.begin() as conn:
            conn.execute(issues.update().values(Status="Wanted", Location="gone.cbz"))
        return match(number)

    monkeypatch.setattr(folder_rescan.configured, "issuedigits", change_then_match)
    rescan.rescan_series("4050")

    assert _issue_rows(engine) == first


@pytest.mark.parametrize(
    ("number", "missing_number", "forced", "matched"),
    [("1", False, False, "new"), ("0", False, False, "new"), ("1", True, False, "old"), ("1", False, True, "old")],
)
def test_duplicate_numbers_match_by_year_unless_missing_or_forced(
    engine, tmp_path, number, missing_number, forced, matched
):
    folder = tmp_path / "Wizard (1991)"
    folder.mkdir()
    filename = f"Wizard {int(number):03} (1992).cbz"
    (folder / filename).write_bytes(b"issue")
    _seed_comic(engine, folder, issue_rows=[("old", number, "Wanted", None), ("new", number, "Wanted", None)])
    with engine.begin() as conn:
        conn.execute(
            issues.update().where(issues.c.IssueID == "old").values(IssueDate="1991-01-01", forced_file=forced)
        )
        conn.execute(issues.update().where(issues.c.IssueID == "new").values(IssueDate="1992-01-01"))
        if missing_number:
            # SQL COUNT(Int_IssueNumber) did not treat repeated NULLs as duplicates.
            conn.execute(issues.update().values(Int_IssueNumber=None))

    rescan.rescan_series("4050")

    rows = _issue_rows(engine)
    assert rows[matched]["Location"] == filename
    assert rows[matched]["Status"] == "Downloaded"
    assert rows["old" if matched == "new" else "new"]["Status"] == "Wanted"


def test_forced_path_preserves_year_matching_for_other_issues_with_the_same_number(engine, tmp_path):
    folder = tmp_path / "Wizard (1991)"
    folder.mkdir()
    manual = "Wizard 009 (1991).cbz"
    (folder / manual).write_bytes(b"forced")
    (folder / "Wizard 001 (1991).cbz").write_bytes(b"another copy")
    _seed_comic(engine, folder, issue_rows=[("old", "1", "Downloaded", manual), ("new", "1", "Wanted", None)])
    with engine.begin() as conn:
        conn.execute(issues.update().where(issues.c.IssueID == "old").values(forced_file=1))
        conn.execute(issues.update().where(issues.c.IssueID == "new").values(IssueDate="1992-01-01"))

    rescan.rescan_series("4050")

    assert _issue_rows(engine)["new"]["Status"] == "Wanted"
    assert _have(engine) == 1


@pytest.mark.parametrize("location", [None, "missing.cbz"])
def test_forced_issue_without_a_file_cannot_claim_another_number(engine, tmp_path, location):
    folder = tmp_path / "Wizard (1991)"
    folder.mkdir()
    filename = "Wizard 002 (1991).cbz"
    (folder / filename).write_bytes(b"issue two")
    _seed_comic(engine, folder, issue_rows=[("one", "1", "Wanted", location), ("two", "2", "Wanted", None)])
    with engine.begin() as conn:
        conn.execute(issues.update().where(issues.c.IssueID == "one").values(forced_file=1))

    rescan.rescan_series("4050")

    rows = _issue_rows(engine)
    assert rows["one"]["Location"] == location
    assert rows["one"]["Status"] == "Wanted"
    assert rows["two"]["Location"] == filename
    assert _have(engine) == 1


@pytest.mark.parametrize("copies", [1, 2])
def test_rescan_reads_the_issue_roster_once_before_matching(engine, tmp_path, copies):
    folder = tmp_path / "Wizard (1991)"
    folder.mkdir()
    (folder / "Wizard 001 (1991).cbz").write_bytes(b"issue")
    issue_rows = [(f"{n}-{i}", str(n), "Wanted", None) for n in range(1, 5) for i in range(copies)]
    _seed_comic(engine, folder, issue_rows=issue_rows)

    with count_statements(engine) as counter:
        rescan.rescan_series("4050")

    # Filename normalization and matching share the same roster. The files on record are read
    # once after matching, to find which rows differ from the files.
    first_update = next(i for i, sql in enumerate(counter.statements) if sql.startswith("UPDATE issues"))
    reads = [sql for sql in counter.statements[:first_update] if "FROM issues" in sql]
    assert sum("Issue_Number" in sql for sql in reads) == 1
    assert len(reads) == 2


def test_a_file_found_in_an_archive_folder_is_marked_archived(engine, tmp_path):
    folder = tmp_path / "Wizard (1991)"
    folder.mkdir()
    archive = tmp_path / "inbox"
    archive.mkdir()
    (archive / "Wizard 002 (1991).cbz").write_bytes(b"issue two")
    _seed_comic(engine, folder, issue_rows=[("wiz-1", "1", "Wanted", None), ("wiz-2", "2", "Wanted", None)])

    rescan.rescan_series("4050", archive=str(archive))

    rows = _issue_rows(engine)
    assert rows["wiz-2"]["Status"] == "Archived"
    assert rows["wiz-2"]["Location"] == "Wizard 002 (1991).cbz"
    assert rows["wiz-1"]["Status"] == "Wanted"


def test_a_file_that_disappears_moves_its_downloaded_issue_to_archived(engine, tmp_path):
    folder = tmp_path / "Wizard (1991)"
    folder.mkdir()
    (folder / "Wizard 001 (1991).cbz").write_bytes(b"issue one")
    _seed_comic(
        engine,
        folder,
        issue_rows=[
            ("wiz-1", "1", "Downloaded", "Wizard 001 (1991).cbz"),
            ("wiz-2", "2", "Downloaded", "Wizard 002 (1991).cbz"),
            ("wiz-3", "3", "Wanted", None),
        ],
    )

    rescan.rescan_series("4050")

    rows = _issue_rows(engine)
    assert rows["wiz-1"]["Status"] == "Downloaded"
    assert rows["wiz-2"]["Status"] == "Archived"
    # The location of the vanished file is kept, not cleared.
    assert rows["wiz-2"]["Location"] == "Wizard 002 (1991).cbz"
    # Only Downloaded issues move; a Wanted issue without a file stays Wanted.
    assert rows["wiz-3"]["Status"] == "Wanted"
    # Archived issues still count toward Have.
    assert _have(engine) == 2


@pytest.mark.parametrize("name", ["6f2a9c0be71d4f35a8c1e90b7d264f13.cbz", "001.cbz", "Wizard.cbz"])
def test_a_file_on_record_keeps_its_issue_when_its_name_does_not_say_which(engine, tmp_path, name):
    folder = tmp_path / "Wizard (1991)"
    folder.mkdir()
    (folder / name).write_bytes(b"issue two")
    (folder / "Wizard 003 (1991).cbz").write_bytes(b"issue three")
    issue_rows = [("wiz-1", "1", "Skipped", None), ("wiz-2", "2", "Downloaded", name), ("wiz-3", "3", "Wanted", None)]
    _seed_comic(engine, folder, issue_rows=issue_rows)

    for _ in range(2):
        rescan.rescan_series("4050")
        rows = _issue_rows(engine)
        assert {key: row["Status"] for key, row in rows.items()} == {
            "wiz-1": "Skipped",
            "wiz-2": "Downloaded",
            "wiz-3": "Downloaded",
        }
        assert rows["wiz-2"]["Location"] == name
        assert _have(engine) == 2

    (folder / name).unlink()
    rescan.rescan_series("4050")
    assert _issue_rows(engine)["wiz-2"]["Status"] == "Archived"


def test_a_file_on_record_is_not_kept_by_two_issues(engine, tmp_path):
    folder = tmp_path / "Wizard (1991)"
    folder.mkdir()
    for name in ("Wizard 001 (1991).cbz", "random.cbz"):
        (folder / name).write_bytes(b"issue")
    issue_rows = [
        ("wiz-1", "1", "Wanted", None),
        ("wiz-2", "2", "Downloaded", "Wizard 001 (1991).cbz"),
        ("wiz-3", "3", "Downloaded", "random.cbz"),
    ]
    _seed_comic(engine, folder, issue_rows=issue_rows)

    rescan.rescan_series("4050")

    statuses = {key: row["Status"] for key, row in _issue_rows(engine).items()}
    assert statuses == {"wiz-1": "Downloaded", "wiz-2": "Archived", "wiz-3": "Downloaded"}


def test_a_paused_series_keeps_the_status_of_an_issue_whose_file_disappeared(engine, tmp_path):
    folder = tmp_path / "Wizard (1991)"
    folder.mkdir()
    (folder / "Wizard 001 (1991).cbz").write_bytes(b"issue one")
    _seed_comic(
        engine,
        folder,
        status="Paused",
        issue_rows=[
            ("wiz-1", "1", "Downloaded", "Wizard 001 (1991).cbz"),
            ("wiz-2", "2", "Downloaded", "Wizard 002 (1991).cbz"),
        ],
    )

    rescan.rescan_series("4050")

    rows = _issue_rows(engine)
    assert rows["wiz-1"]["Status"] == "Downloaded"
    assert rows["wiz-2"]["Status"] == "Downloaded"


@pytest.mark.parametrize("absolute", [False, True])
@pytest.mark.parametrize("where", ["primary", "secondary", "subfolder"])
def test_a_forced_file_claims_only_its_recorded_location_and_counts_once(engine, tmp_path, absolute, where):
    # The forced book looks like issue 3, whose ordinary row comes first.
    # Issue 2 must still match even though its row comes after the forced row.
    folder = tmp_path / "Wizard (1991)"
    folder.mkdir()
    forced_dir = folder
    if where == "secondary":
        runtime.current().config.MULTIPLE_DEST_DIRS = str(tmp_path / "secondary")
        forced_dir = tmp_path / "secondary" / folder.name
        forced_dir.mkdir(parents=True)
    elif where == "subfolder":
        forced_dir = folder / "2024"
        forced_dir.mkdir()
    forced = forced_dir / "Wizard 003 (1991).cbz"
    forced.write_bytes(b"manually linked")
    other = folder / "Wizard 002 (1991).cbz"
    other.write_bytes(b"issue two")
    location = str(forced) if absolute else forced.name
    _seed_comic(
        engine,
        folder,
        issue_rows=[
            ("wiz-3", "3", "Wanted", None),
            ("wiz-1", "1", "Downloaded", location),
            ("wiz-2", "2", "Wanted", None),
        ],
    )
    with engine.begin() as conn:
        conn.execute(issues.update().where(issues.c.IssueID == "wiz-1").values(forced_file=1))

    rescan.rescan_series("4050")

    rows = _issue_rows(engine)
    assert rows["wiz-1"]["Location"] == location
    assert rows["wiz-1"]["ComicSize"] == str(forced.stat().st_size)
    assert rows["wiz-2"]["Location"] == other.name
    assert rows["wiz-2"]["Status"] == "Downloaded"
    assert rows["wiz-3"]["Status"] == "Wanted"
    assert _have(engine) == 2


def test_exact_assignment_beats_a_bare_name_for_the_same_file(engine, tmp_path):
    folder = tmp_path / "Wizard (1991)"
    book = folder / "2024" / "Wizard 003 (1991).cbz"
    book.parent.mkdir(parents=True)
    book.write_bytes(b"issue")
    _seed_comic(engine, folder, issue_rows=[("one", "1", "Wanted", book.name), ("two", "2", "Wanted", str(book))])
    with engine.begin() as conn:
        conn.execute(issues.update().values(forced_file=1))

    rescan.rescan_series("4050")

    rows = _issue_rows(engine)
    assert rows["one"]["Status"] == "Wanted"
    assert rows["two"]["Status"] == "Downloaded"
    assert _have(engine) == 1


@pytest.mark.parametrize("primary_exists", [False, True])
def test_forced_basename_prefers_primary_and_does_not_guess_between_subfolders(engine, tmp_path, primary_exists):
    folder = tmp_path / "Wizard (1991)"
    name = "Wizard 003 (1991).cbz"
    for sub, contents in (("a", b"small"), ("b", b"larger")):
        (folder / sub).mkdir(parents=True)
        (folder / sub / name).write_bytes(contents)
    if primary_exists:
        (folder / name).write_bytes(b"primary")
    _seed_comic(engine, folder, issue_rows=[("wiz-1", "1", "Downloaded", name)])
    with engine.begin() as conn:
        conn.execute(issues.update().values(forced_file=1, ComicSize="99"))

    rescan.rescan_series("4050")

    row = _issue_rows(engine)["wiz-1"]
    assert row["ComicSize"] == (str(len(b"primary")) if primary_exists else "99")
    assert row["Location"] == name


@pytest.mark.parametrize("count", [199, 200])
def test_rescan_never_uses_a_matched_id_as_the_series_id(engine, tmp_path, monkeypatch, count):
    runtime.current().config.ANNUALS_ON = True
    # The 200th match in each table is also the ID of an unrelated series.
    # The scanned series has a missing book whose ID equals its own series ID.
    _seed_comic(engine, tmp_path, issue_rows=[("4050", "201", "Downloaded", "missing.cbz")])
    other = tmp_path / "Other"
    other.mkdir()
    (other / "other.cbz").write_bytes(b"other series")
    batch = [
        dict(
            ComicID="4050",
            IssueID=str(10000 + i),
            Issue_Number=str(i),
            Int_IssueNumber=i * 1000,
            Status="Downloaded",
            Location=f"{i}.cbz",
        )
        for i in range(1, count + 1)
    ]
    for row in batch:
        (tmp_path / row["Location"]).touch()
    with engine.begin() as conn:
        conn.execute(comics.insert().values(ComicID="10200", ComicLocation=str(other), ComicName="Other"))
        conn.execute(issues.insert(), [dict(row, forced_file=1) for row in batch])
        conn.execute(
            annuals.insert(),
            [
                dict(row, Status="Wanted", ReleaseComicName="Wizard Annual", ReleaseComicID=row["IssueID"])
                for row in batch
            ],
        )
        conn.execute(
            annuals.insert().values(
                ComicID="4050",
                IssueID="missing",
                Issue_Number="201",
                Status="Downloaded",
                ReleaseComicName="Wizard Annual",
                ReleaseComicID="annual",
            )
        )
        for table in (issues, annuals):
            conn.execute(
                table.insert().values(ComicID="10200", IssueID="other", Status="Downloaded", Location="other.cbz")
            )
    _stub_listing(
        monkeypatch,
        tmp_path,
        [(f"Annual {i}.cbz", 123, f"Annual {i}", str(10000 + i)) for i in range(1, count + 1)],
    )

    rescan.rescan_series("4050")

    for table, missing in ((issues, "4050"), (annuals, "missing")):
        rows = _issue_rows(engine, table)
        assert rows["other"]["Status"] == "Downloaded"
        assert rows[missing]["Status"] == "Archived"
        assert all(rows[row["IssueID"]]["Status"] == "Downloaded" for row in batch)
    assert _have(engine) == 2 * (count + 1)


def test_an_imported_annual_with_its_year_in_the_title_stays_downloaded(engine, tmp_path):
    runtime.current().config.ANNUALS_ON = True
    _seed_comic(engine, tmp_path, issue_rows=[("wiz-1", "1", "Wanted", None)])
    name = "Wizard Annual 2015 001 (2015).cbz"
    row = {"ComicID": "4050", "Issue_Number": "1", "Int_IssueNumber": 1000, "ReleaseComicID": "annual"}
    row.update({"ReleaseComicName": "Wizard Annual", "Deleted": 0})
    with engine.begin() as conn:
        conn.execute(
            annuals.insert(),
            [
                {**row, "IssueID": "annual-2015", "IssueDate": "2015-06-01", "Status": "Downloaded", "Location": name},
                {**row, "IssueID": "annual-2014", "IssueDate": "2014-06-01", "Status": "Wanted", "Location": None},
            ],
        )
    (tmp_path / name).write_bytes(b"annual one")

    rescan.rescan_series("4050")

    assert {key: value["Status"] for key, value in _issue_rows(engine, annuals).items()} == {
        "annual-2015": "Downloaded",
        "annual-2014": "Wanted",
    }


def test_rejecting_an_annual_duplicate_does_not_redirect_the_next_issue_update(engine, tmp_path, monkeypatch):
    runtime.current().config.ANNUALS_ON = True
    _seed_comic(engine, tmp_path, issue_rows=[("wiz-1", "1", "Wanted", None)])
    with engine.begin() as conn:
        conn.execute(
            annuals.insert().values(
                ComicID="4050",
                IssueID="annual-1",
                Issue_Number="1",
                Int_IssueNumber=1000,
                Status="Wanted",
                ReleaseComicName="Wizard Annual",
                ReleaseComicID="annual",
            )
        )
    _stub_listing(
        monkeypatch,
        tmp_path,
        [
            ("Annual.cbz", 100, "Annual 1", "annual"),
            ("Smaller.cbz", 50, "Annual 1", "annual"),
            ("Wizard 001.cbz", 20, "1", None),
        ],
    )

    rescan.rescan_series("4050")

    assert _issue_rows(engine, annuals)["annual-1"]["Location"] == "Annual.cbz"
    assert _issue_rows(engine)["wiz-1"]["Location"] == "Wizard 001.cbz"
    assert _have(engine) == 2


@pytest.mark.parametrize("paused", [False, True])
def test_missing_annuals_respect_pause_retained_files_and_deletions(engine, tmp_path, paused):
    runtime.current().config.ANNUALS_ON = True
    folder = tmp_path / "Wizard"
    folder.mkdir()
    old = tmp_path / "Previous"
    old.mkdir()
    retained = old / "Wizard Annual 001.cbz"
    retained.write_bytes(b"annual")
    _seed_comic(engine, folder, status="Paused" if paused else "Active")
    with engine.begin() as conn:
        conn.execute(comics.update().values(RetainedLocations=json.dumps([str(old)])))
        for number, location in enumerate((str(retained), "gone.cbz", None, "deleted.cbz"), start=1):
            conn.execute(
                annuals.insert().values(
                    ComicID="4050",
                    IssueID=f"annual-{number}",
                    Issue_Number=str(number),
                    Int_IssueNumber=number * 1000,
                    Status="Downloaded",
                    ReleaseComicName="Wizard Annual",
                    ReleaseComicID="annual",
                    Location=location,
                    Deleted=int(number == 4),
                )
            )

    rescan.rescan_series("4050")

    rows = _issue_rows(engine, annuals)
    assert rows["annual-1"]["Status"] == rows["annual-4"]["Status"] == "Downloaded"
    assert rows["annual-2"]["Status"] == rows["annual-3"]["Status"] == ("Downloaded" if paused else "Archived")


def _add_annual(engine, number, status="Skipped", location=None):
    """An add stores the annuals of a series whether annuals are on or off."""
    with engine.begin() as conn:
        conn.execute(
            annuals.insert().values(
                ComicID="4050",
                IssueID=f"annual-{number}",
                Issue_Number=str(number),
                Int_IssueNumber=number * 1000,
                Status=status,
                Location=location,
                ReleaseComicName="Wizard Annual",
                ReleaseComicID="4051",
                Deleted=0,
            )
        )


@pytest.mark.parametrize(
    "annual",
    ["Wizard Annual 002 (1993).cbz", "Wizard.Annual.002.1993.cbz", "Wizard - Annual 2 (1993).cbz"],
)
@pytest.mark.parametrize("own", [None, "Wizard 002 (1991).cbz"])
def test_with_annuals_off_an_annual_is_not_the_issue_of_its_number(engine, tmp_path, annual, own):
    folder = tmp_path / "Wizard (1991)"
    folder.mkdir()
    (folder / "Wizard 001 (1991).cbz").write_bytes(b"issue")
    (folder / annual).write_bytes(b"a much bigger file")
    if own:
        (folder / own).write_bytes(b"issue")
    _seed_comic(engine, folder, issue_rows=[("wiz-1", "1", "Wanted", None), ("wiz-2", "2", "Wanted", None)])
    _add_annual(engine, 2)

    rescan.rescan_series("4050")

    issue = _issue_rows(engine)["wiz-2"]
    assert (issue["Status"], issue["Location"]) == (("Downloaded", own) if own else ("Wanted", None))
    assert _issue_rows(engine)["wiz-1"]["Status"] == "Downloaded"
    assert _have(engine) == (2 if own else 1)
    assert (folder / annual).exists()


@pytest.mark.parametrize("only_the_annual", [False, True])
@pytest.mark.parametrize("sub", ["", "Annuals"])
def test_an_issue_that_an_annual_was_counted_for_is_missing_again(engine, tmp_path, only_the_annual, sub):
    annual = "Wizard Annual 002 (1993).cbz"
    folder = tmp_path / "Wizard (1991)"
    (folder / sub).mkdir(parents=True)
    (folder / sub / annual).write_bytes(b"annual")
    if not only_the_annual:
        (folder / "Wizard 001 (1991).cbz").write_bytes(b"issue")
    _seed_comic(engine, folder, issue_rows=[("wiz-1", "1", "Wanted", None), ("wiz-2", "2", "Downloaded", annual)])
    _add_annual(engine, 2)

    rescan.rescan_series("4050")

    issue = _issue_rows(engine)["wiz-2"]
    assert (issue["Status"], issue["Location"], issue["ComicSize"]) == ("Skipped", None, None)
    assert _have(engine) == (0 if only_the_annual else 1)
    assert (folder / sub / annual).exists()


@pytest.mark.parametrize("kept_by", ["download", "assignment", "pause"])
def test_a_file_named_annual_stays_when_it_was_downloaded_or_assigned_for_its_issue(engine, tmp_path, kept_by):
    annual = "Wizard Annual 002 (1993).cbz"
    folder = tmp_path / "Wizard (1991)"
    folder.mkdir()
    (folder / annual).write_bytes(b"annual")
    _seed_comic(
        engine,
        folder,
        status="Paused" if kept_by == "pause" else "Active",
        issue_rows=[("wiz-1", "1", "Wanted", None), ("wiz-2", "2", "Downloaded", annual)],
    )
    _add_annual(engine, 2)
    with engine.begin() as conn:
        if kept_by == "download":
            conn.execute(snatched.insert().values(IssueID="wiz-2", Status="Post-Processed", Provider="x"))
        if kept_by == "assignment":
            conn.execute(issues.update().where(issues.c.IssueID == "wiz-2").values(forced_file=1))

    rescan.rescan_series("4050")

    issue = _issue_rows(engine)["wiz-2"]
    assert (issue["Status"], issue["Location"]) == ("Downloaded", annual)


def test_an_annual_downloaded_before_annuals_were_turned_off_keeps_its_file(engine, tmp_path):
    annual = "Wizard Annual 002 (1993).cbz"
    folder = tmp_path / "Wizard (1991)"
    folder.mkdir()
    (folder / annual).write_bytes(b"annual")
    for number in (1, 2):
        (folder / f"Wizard 00{number} (1991).cbz").write_bytes(b"issue number")
    _seed_comic(engine, folder, issue_rows=[(f"wiz-{n}", str(n), "Wanted", None) for n in (1, 2)])
    _add_annual(engine, 2, "Downloaded", annual)

    rescan.rescan_series("4050")

    row = _issue_rows(engine, annuals)["annual-2"]
    assert (row["Status"], row["Location"]) == ("Downloaded", annual)
    # The total leaves annuals out, so the count does too.
    assert _have(engine) == 2


@pytest.mark.parametrize(
    "column, name", [("ComicName", "Wizard Annual"), ("AlternateSearch", "Wizard Annual"), (None, None)]
)
def test_a_series_that_is_called_annual_keeps_its_files_with_annuals_off(engine, tmp_path, column, name):
    file = "Wizard Annual 001 (1991).cbz" if name else "Wizard 001 - The Annual Feast (1991).cbz"
    folder = tmp_path / "Wizard"
    folder.mkdir()
    (folder / file).write_bytes(b"issue one")
    _seed_comic(engine, folder, issue_rows=[("wiz-1", "1", "Wanted", None)])
    if name:
        with engine.begin() as conn:
            conn.execute(comics.update().values({column: name}))

    rescan.rescan_series("4050")

    assert _issue_rows(engine)["wiz-1"]["Location"] == file


def test_a_manga_series_is_rematched_by_the_manga_rescan_not_filechecker(engine, tmp_path, monkeypatch):
    (tmp_path / "Naruto 12.cbz").write_bytes(b"volume twelve")
    with engine.begin() as conn:
        conn.execute(
            comics.insert(),
            {
                "ComicID": "md-naruto",
                "ComicName": "Naruto",
                "ComicPublisher": "Shueisha",
                "ComicYear": "1999",
                "ComicLocation": str(tmp_path),
                "Type": "Print",
                "Status": "Active",
                "ContentType": "manga",
                "BareNumberMode": "volumes",
            },
        )
        conn.execute(
            issues.insert(),
            {
                "IssueID": "md-naruto-ch100",
                "ComicID": "md-naruto",
                "Issue_Number": "100",
                "Int_IssueNumber": 100000,
                "ChapterNumber": "100",
                "VolumeNumber": "12",
                "IssueDate": "2001-01-01",
                "Status": "Wanted",
            },
        )
    monkeypatch.setattr(
        folder_rescan.filechecker,
        "FileChecker",
        MagicMock(side_effect=AssertionError("manga rescan must not use FileChecker")),
    )

    rescan.rescan_series("md-naruto")

    from comicarr.app.core.tables import manga_volumes

    with engine.connect() as conn:
        volume = conn.execute(select(manga_volumes)).mappings().one()
    # The manga parser read the bare number as volume 12 and recorded the
    # volume (ADR-0004); FileChecker would have matched it as an issue.
    assert volume["VolumeNumber"] == "12"
    assert volume["Status"] == "Downloaded"
    assert volume["Location"] == "Naruto 12.cbz"


def test_the_seam_passes_archive_and_its_files_only_when_given(monkeypatch):
    calls = []
    monkeypatch.setattr(folder_rescan, "force_rescan", lambda *args, **kwargs: calls.append((args, kwargs)))

    rescan.rescan_series("4050")
    rescan.rescan_series("4050", archive="/inbox")
    rescan.rescan_series("4050", archive="/inbox", files=["/inbox/1.cbz"])

    assert calls == [
        (("4050",), {}),
        (("4050",), {"archive": "/inbox", "files": None}),
        (("4050",), {"archive": "/inbox", "files": ["/inbox/1.cbz"]}),
    ]


def test_the_seam_lets_a_rescan_failure_propagate(monkeypatch):
    monkeypatch.setattr(folder_rescan, "force_rescan", MagicMock(side_effect=RuntimeError("disk gone")))

    with pytest.raises(RuntimeError, match="disk gone"):
        rescan.rescan_series("4050")
