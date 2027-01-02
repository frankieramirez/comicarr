#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Adding, listing and refreshing series on every supported database.

PostgreSQL and MySQL refuse a grouped SELECT that names an ungrouped column.
SQLite accepts it, so ``_strict_grouping`` applies their rule there too. Set
COMICARR_TEST_DATABASE_URL to run the same statements on a server.
"""

import ast
import datetime
import queue
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.sql import Select, visitors
from sqlalchemy.sql.functions import FunctionElement

import comicarr
from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.ai import query_patterns
from comicarr.app.attention import _reconciliation as band_reconcile
from comicarr.app.common import configured
from comicarr.app.core import db, job_history, runtime
from comicarr.app.core.context import AppContext
from comicarr.app.core.tables import (
    acquisition_search_previews,
    annuals,
    comics,
    exceptions_log,
    issues,
    metadata,
    nzblog,
    snatched,
    storyarcs,
    weekly,
)
from comicarr.app.downloads import snatch_record
from comicarr.app.library.filechecker import FileChecker
from comicarr.app.search import health
from comicarr.app.search import queries as search_queries
from comicarr.app.series import comic_add, folder_rescan, watchlist_refresh
from comicarr.app.series import refresh as series_refresh
from comicarr.app.series import service as series_service
from comicarr.app.storyarcs import queries as storyarc_queries
from comicarr.app.storyarcs import service as storyarc_service
from comicarr.app.weekly import pull_list, watchlist_match
from comicarr.app.weekly import queries as weekly_queries

AGGREGATES = {"avg", "count", "max", "min", "sum"}


def _bare_columns(element):
    if isinstance(element, FunctionElement) and element.name.lower() in AGGREGATES:
        return
    if element.__visit_name__ == "column":
        yield element
    for child in element.get_children():
        yield from _bare_columns(child)


def _strict_grouping(conn, statement, multiparams, params, execution_options):
    for select_ in visitors.iterate(statement):
        if not isinstance(select_, Select) or not select_._group_by_clauses:
            continue
        grouped = {column for clause in select_._group_by_clauses for column in _bare_columns(clause)}
        named = (*select_.selected_columns, *select_._order_by_clauses)
        loose = {str(column) for clause in named for column in _bare_columns(clause) if column not in grouped}
        assert not loose, f"selected or ordered by but not grouped: {sorted(loose)}"


@pytest.fixture
def library(monkeypatch, tmp_path, dialect_url):
    folder = tmp_path / "Harbor Lights (2004)"
    folder.mkdir()
    config = SimpleNamespace(
        ANNUALS_ON=True,
        AUTOWANT_ALL=False,
        AUTOWANT_UPCOMING=False,
        BACKFILL_LENGTH=1,
        DUPECONSTRAINT="filesize",
        ENABLE_TORRENTS=True,
        ENFORCE_PERMS=False,
        IGNORE_HAVETOTAL=False,
        IGNORE_SEARCH_WORDS=[],
        IGNORE_TOTAL=False,
        MULTIPLE_DEST_DIRS=None,
        SNATCHED_HAVETOTAL=False,
    )
    monkeypatch.setattr(runtime.current(), "config", config)
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path / "data"))
    engine = db.get_engine()
    metadata.create_all(engine)

    def series(comic_id, name, **values):
        row = {"ComicID": comic_id, "ComicName": name, "ComicSortName": name, "ComicYear": "2004", "Status": "Active"}
        row |= {"Have": 1, "Total": 2, "LatestDate": "2004-01-01", "ComicPublished": "2004"}
        return row | {"LastUpdated": "2020-01-01 00:00:00", "ComicLocation": str(folder)} | values

    def annual(issue_id, comic_id, release_id):
        row = {"IssueID": issue_id, "ComicID": comic_id, "ReleaseComicID": release_id, "Issue_Number": "1"}
        row["ReleaseComicName"] = "Harbor Lights Annual"
        return row | {"Int_IssueNumber": 1000, "IssueDate": "2004-06-01", "Status": "Skipped", "Deleted": 0}

    with engine.begin() as conn:
        # Two series share a name, stored out of ComicID order.
        for row in (series("20", "Same", MalID="7"), series("10", "Harbor Lights"), series("15", "Same")):
            conn.execute(comics.insert(), row)
        conn.execute(annuals.insert(), annual("a1", "10", "901"))
        conn.execute(annuals.insert(), annual("a2", "10", "900"))

    event.listen(engine, "before_execute", _strict_grouping)
    series_service._havetotals_cache = None
    yield SimpleNamespace(config=config, engine=engine, folder=folder)
    series_service._havetotals_cache = None


@pytest.mark.parametrize("annuals_on", [True, False])
def test_series_already_in_the_library_are_listed(library, annuals_on):
    library.config.ANNUALS_ON = annuals_on

    owned = series_service.listLibrary()
    one = series_service.listLibrary("4050-10")

    assert {"10", "15", "20", "mal-7", "name:harbor lights:2004"} <= set(owned)
    assert owned["name:same:2004"]["comicid"] == "20"
    # One annual series stands for the parent, as it always has.
    assert len({"900", "901"} & set(owned)) == len({"900", "901"} & set(one)) == int(annuals_on)
    assert {"10", "name:harbor lights:2004"} == set(one) - {"900", "901"}
    assert [row["ComicID"] for row in series_service.havetotals()] == ["10", "15", "20"]


def test_one_series_reports_more_files_than_issues(library):
    assert series_service.havetotals(refreshit="10") is False
    with library.engine.begin() as conn:
        conn.execute(comics.update().where(comics.c.ComicID == "10").values(Have=3))
    assert series_service.havetotals(refreshit="10") is True


def test_rescan_matches_a_series_whose_annuals_share_a_number(library):
    with library.engine.begin() as conn:
        conn.execute(
            issues.insert(),
            {"IssueID": "i1", "ComicID": "10", "ComicName": "Harbor Lights", "Issue_Number": "1", "Status": "Wanted"}
            | {"Int_IssueNumber": 1000, "IssueDate": "2004-01-01"},
        )
    with zipfile.ZipFile(library.folder / "Harbor Lights #001 (2004).cbz", "w") as archive:
        archive.writestr("001.jpg", b"page")

    folder_rescan.force_rescan("10")

    with library.engine.connect() as conn:
        assert conn.execute(select(issues.c.Status).where(issues.c.IssueID == "i1")).scalar_one() == "Downloaded"


@pytest.mark.parametrize("deleted", [True, False])
def test_annuals_of_an_added_series_are_stored(library, deleted):
    fields = ("Issue_Number", "IssueDate", "ReleaseDate", "DigitalDate", "IssueName", "ComicName", "ReleaseComicName")
    found = dict.fromkeys(fields, "1") | {"IssueID": "a3", "ComicID": "10", "ReleaseComicID": "902"}

    comic_add.add_manual_annual(annchk=[found | {"Status": "Skipped", "Deleted": deleted}])

    with library.engine.connect() as conn:
        assert conn.execute(select(annuals.c.Deleted).where(annuals.c.IssueID == "a3")).scalar_one() == int(deleted)


def test_an_annual_read_again_keeps_its_status(library):
    fields = ("Issue_Number", "IssueDate", "ReleaseDate", "DigitalDate", "IssueName", "ComicName", "ReleaseComicName")
    found = dict.fromkeys(fields, "1") | {"ComicID": "10", "ReleaseComicID": "901", "Status": "Wanted", "Deleted": 0}
    with library.engine.begin() as conn:
        conn.execute(annuals.update().where(annuals.c.IssueID == "a1").values(Status="Snatched"))

    comic_add.add_manual_annual(annchk=[found | {"IssueID": issue_id} for issue_id in ("a1", "a3")])

    with library.engine.connect() as conn:
        rows = conn.execute(select(annuals.c.IssueID, annuals.c.Status).where(annuals.c.ReleaseComicID == "901"))
        assert sorted(map(tuple, rows)) == [("a1", "Snatched"), ("a3", "Wanted")]


@pytest.mark.parametrize("pressed, stored", [({}, "Wanted"), ({"AcquisitionIntent": "skipped"}, "Skipped")])
def test_the_pull_check_writes_only_over_what_it_read(library, monkeypatch, pressed, stored):
    library.config.WEEKFOLDER_LOC = None
    library.config.WEEKFOLDER_FORMAT = 0
    library.config.DESTINATION_DIR = str(library.folder.parent)
    library.config.ALT_PULL = 2
    library.config.AUTOWANT_UPCOMING = True
    library.config.PULL_REFRESH = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    monkeypatch.setattr(series_refresh, "refresh_series_metadata", Mock(return_value=None))
    in_week = configured.weekly_info(9, 2026)["midweek"]
    issue = {"IssueID": "i3", "ComicID": "10", "ComicName": "Harbor Lights", "Issue_Number": "3"}
    with library.engine.begin() as conn:
        conn.execute(issues.insert(), issue | {"IssueDate": in_week, "ReleaseDate": in_week, "Status": "Skipped"})
    write = db.run_transaction

    def press_first(work):
        with library.engine.begin() as conn:
            conn.execute(issues.update().where(issues.c.IssueID == "i3").values(Status="Skipped", **pressed))
        return write(work)

    monkeypatch.setattr(db, "run_transaction", press_first)

    watchlist_match.upcoming_update("10", "Harbor Lights", "3", in_week, weekinfo={"weeknumber": "9", "year": "2026"})

    with library.engine.connect() as conn:
        assert conn.execute(select(issues.c.Status).where(issues.c.IssueID == "i3")).scalar_one() == stored


def test_a_refresh_keeps_what_changed_after_it_read_the_issues(library):
    issue = {"IssueID": "i1", "ComicID": "10", "ComicName": "Harbor Lights", "Issue_Number": "1"}
    issue |= {"Int_IssueNumber": 1000, "IssueDate": "2004-01-01", "ReleaseDate": "2004-01-01"}
    with library.engine.begin() as conn:
        conn.execute(issues.insert(), issue | {"Status": "Skipped"})
        read = [dict(row) for table in (issues, annuals) for row in conn.execute(select(table)).mappings()]
        imported = {"Status": "Downloaded", "AcquisitionIntent": "wanted", "Location": "one.cbz", "ComicSize": "9"}
        conn.execute(issues.update().values(imported))
        conn.execute(annuals.update().where(annuals.c.IssueID == "a1").values(Status="Snatched"))
    unread = ("IssueName", "DigitalDate", "AltIssueNumber", "ImageURL", "ImageURL_ALT", "ReleaseDate")
    answer = {
        "issuedata": [dict.fromkeys(unread) | issue],
        "anndata": [
            dict.fromkeys(unread) | row | {"ComicName": "Harbor Lights"} for row in read if row["IssueID"] != "i1"
        ],
    }

    def replace(conn):
        return watchlist_refresh._replace_issue_rows(conn, "10", answer, read, "2020-01-01", False)

    db.run_transaction(replace)

    with library.engine.connect() as conn:
        row = conn.execute(select(*(issues.c[name] for name in imported))).mappings().one()
        assert dict(row) == imported
        assert dict(conn.execute(select(annuals.c.IssueID, annuals.c.Status)).all()) == {
            "a1": "Snatched",
            "a2": "Skipped",
        }


@pytest.mark.parametrize("annuals_on", [True, False])
def test_update_check_queues_a_changed_series_once(library, monkeypatch, annuals_on):
    library.config.ANNUALS_ON = annuals_on
    changed = {"comicid": {"id": 10}, "last_updated": "2026-07-10 08:00:00"}
    answer = {"count": 1, "totalcount": 1, "results": [changed]}
    refresh = Mock()
    monkeypatch.setattr(watchlist_refresh.cv, "getComic", lambda **_kwargs: answer)
    monkeypatch.setattr(watchlist_refresh.add, "refresh_series", refresh)
    monkeypatch.setattr(job_history, "job_management", Mock())

    watchlist_refresh.run_scheduled_refresh()

    refresh.assert_called_once_with([{"comicid": 10, "comicname": "Harbor Lights", "seriesyear": "2004"}])


def test_update_check_queues_the_changed_series_beside_the_failed_ones(library, monkeypatch):
    with library.engine.begin() as conn:
        conn.execute(comics.update().where(comics.c.ComicID == "20").values(LastUpdated=None))
    changed = [{"comicid": {"id": key}, "last_updated": "2026-07-10 08:00:00"} for key in (10, 15)]
    answer = {"count": 2, "totalcount": 2, "results": changed}
    refresh = Mock()
    monkeypatch.setattr(watchlist_refresh.cv, "getComic", lambda **_kwargs: answer)
    monkeypatch.setattr(watchlist_refresh.add, "refresh_series", refresh)
    monkeypatch.setattr(job_history, "job_management", Mock())

    watchlist_refresh.run_scheduled_refresh()

    (queued,) = refresh.call_args.args
    assert [series["comicid"] for series in queued] == [10, 15, 20]


def test_story_arcs_are_listed_by_name(library):
    arcs = [("2", "Beta"), ("1", "Beta"), ("3", "Alpha"), ("2", "Beta")]
    with library.engine.begin() as conn:
        conn.execute(
            storyarcs.insert(),
            [
                {"IssueArcID": str(i), "StoryArcID": arc_id, "StoryArc": name, "ComicName": "Hero"}
                for i, (arc_id, name) in enumerate(arcs)
            ],
        )

    assert [(arc["StoryArcID"], arc["Total"]) for arc in storyarc_queries.list_arcs()] == [("3", 1), ("1", 1), ("2", 2)]


def test_processed_torrent_downloads_are_skipped(library):
    done = library.folder / "done.cbz"
    done.write_bytes(b"done")
    (library.folder / "new.cbz").write_bytes(b"new")
    with library.engine.begin() as conn:
        conn.execute(issues.insert(), {"IssueID": "i1", "Status": "Downloaded"})
        conn.execute(
            snatched.insert(),
            [
                {"IssueID": "i1", "Status": status, "Provider": "x", "crc": configured.crc(str(done)), "DateAdded": day}
                for status, day in (("Snatched", "2026-01-01"), ("Post-Processed", "2026-01-02"))
            ],
        )

    found = FileChecker(pp_mode=True).traverse_directories(str(library.folder))

    assert [item["filename"] for item in found] == ["new.cbz"]


def test_raw_sql_finds_columns_with_capitals(library):
    """PostgreSQL reads a name without quotes in lower case, and has no such column."""
    db.raw_execute("UPDATE comics SET ComicName=? WHERE ComicID=?", ["Status = 'Read'", "10"])

    rows = db.raw_select_all("SELECT ComicID, ComicName FROM comics WHERE Status='Active' AND ComicID=?", ["10"])
    joined = db.raw_select_one(
        "SELECT a.ComicYear as SeriesYear, b.IssueID FROM comics as a INNER JOIN annuals as b "
        "on a.ComicID = b.ComicID WHERE b.IssueID=?",
        ["a1"],
    )

    assert rows == [{"ComicID": "10", "ComicName": "Status = 'Read'"}]
    assert joined == {"SeriesYear": "2004", "IssueID": "a1"}


def _raw_statements():
    """Every literal statement the app gives to a raw helper."""
    for path in sorted(Path(comicarr.__file__).parent.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr in {"raw_select_all", "raw_select_one", "raw_execute"} and node.args:
                if isinstance(node.args[0], ast.Constant):
                    yield node.args[0].value


def test_every_raw_statement_runs(library):
    statements = sorted(set(_raw_statements()))
    assert len(statements) > 15
    for sql in statements:
        run = db.raw_execute if sql.startswith(("DELETE", "UPDATE")) else db.raw_select_all
        run(sql, ["1"] * sql.count("?"))


@pytest.mark.parametrize("pattern", sorted(query_patterns.QUERY_PATTERNS))
def test_every_library_question_of_the_chat_runs(library, pattern):
    assert isinstance(query_patterns.execute_pattern(pattern, {"year_start": 1990, "year_end": 2030}), list)


def test_the_chat_lists_the_arcs_that_miss_the_most(library):
    with library.engine.begin() as conn:
        for arc, status, number in (("Full", "Downloaded", 1), ("Short", "Wanted", 2), ("Long", "Wanted", 3)):
            for position in range(number):
                row = {"IssueArcID": "%s%s" % (arc, position), "StoryArcID": arc, "StoryArc": arc, "Status": status}
                conn.execute(storyarcs.insert(), row)

    found = query_patterns.execute_pattern("incomplete_arcs", {})

    assert [(row["StoryArc"], row["total"], row["have"]) for row in found] == [("Long", 3, 0), ("Short", 2, 0)]


def test_the_pull_list_finds_what_belongs_to_the_library(library):
    def release(comic_id, name, **values):
        row = {"ComicID": comic_id, "IssueID": "i-" + name, "COMIC": name, "DynamicName": name.lower(), "ISSUE": "3"}
        return row | {"weeknumber": "9", "year": "2026", "SHIPDATE": "2026-03-04"} | values

    with library.engine.begin() as conn:
        conn.execute(comics.update().where(comics.c.ComicID == "20").values(DynamicComicName="same"))
        for row in (
            release("10", "By id"),
            release("900", "By annual"),
            release("555", "Same"),
            release("556", "Linked", annuallink="15"),
            release("777", "Unknown"),
            release("10", "Other week", weeknumber="10"),
        ):
            conn.execute(weekly.insert(), row)

    found = pull_list._watched_releases("09", 2026)

    assert [(row["ComicName"], row["comicid"], row["SeriesYear"]) for row in found] == [
        ("By annual", "900", None),
        ("By id", "10", "2004"),
        ("Linked", "556", "2004"),
        ("Same", "555", "2004"),
    ]
    assert pull_list._weekly_pull_has_data("09", 2026)
    assert not pull_list._weekly_pull_has_data("11", 2026)


def test_a_release_of_a_watched_series_reaches_the_pull_list_and_the_dashboard(library, monkeypatch):
    library.config.ANNUALS_ON = False
    library.config.AUTO_MASS_ADD = False
    library.config.ALT_PULL = 2
    library.config.PULL_REFRESH = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    monkeypatch.setattr(series_refresh, "refresh_series_metadata", Mock())
    library.config.WEEKFOLDER_LOC = None
    library.config.WEEKFOLDER_FORMAT = 0
    library.config.DESTINATION_DIR = str(library.folder.parent)
    library.config.BIGGIE_PUB = 55
    library.config.INDIE_PUB = 75
    problems = Mock()
    monkeypatch.setattr(configured, "log_that_exception", problems)
    recent = (datetime.date.today() - datetime.timedelta(days=7)).isoformat()
    in_week = configured.weekly_info(9, 2026)["midweek"]
    watched = {"LatestDate": recent, "LatestIssue": "2", "ComicPublished": "2004 - Present", "Type": "Print"}
    issue = {"IssueID": "i3", "ComicID": "10", "ComicName": "Harbor Lights", "Issue_Number": "3"}
    issue |= {"Int_IssueNumber": 3000, "IssueDate": in_week, "ReleaseDate": in_week, "Status": "Wanted"}
    row = {"ComicID": "10", "COMIC": "Harbor Lights", "DynamicName": "harborlights", "ISSUE": "3", "PUBLISHER": "DC"}
    row |= {"weeknumber": "9", "year": "2026", "SHIPDATE": in_week}
    with library.engine.begin() as conn:
        conn.execute(comics.update().where(comics.c.ComicID == "10").values(DynamicComicName="harborlights", **watched))
        conn.execute(issues.insert(), issue)
        conn.execute(weekly.insert(), row)

    pull_list.new_pullcheck(9, "2026")

    assert not problems.called, problems.call_args
    (listed,) = weekly_queries.get_weekly_releases("9", "2026")
    assert (listed["ComicID"], listed["IssueID"], listed["STATUS"]) == ("10", "i3", "Wanted")
    assert [shown["IssueNumber"] for shown in storyarc_queries.get_upcoming("09", "2026")] == ["3"]


def test_one_odd_series_does_not_stop_the_pull_list(library, monkeypatch, tmp_path):
    """Nothing here replaces log_that_exception. It asked every database for SQLite's rowid, which ended the check."""
    library.config.ANNUALS_ON = False
    library.config.AUTO_MASS_ADD = False
    library.config.WEEKFOLDER_LOC = None
    library.config.WEEKFOLDER_FORMAT = 0
    library.config.DESTINATION_DIR = str(library.folder.parent)
    library.config.BIGGIE_PUB = 55
    library.config.INDIE_PUB = 75
    library.config.LOG_DIR = str(tmp_path)
    (tmp_path / "comicarr.log").write_text("the line before it\n")
    checked = Mock(return_value=None)
    monkeypatch.setattr(pull_list.watchlist_match, "upcoming_update", checked)
    today = datetime.date.today().isoformat()
    with library.engine.begin() as conn:
        for number, name in enumerate(("Amber", "Birch", "Cedar", "Dune")):
            ids = {"ComicID": str(100 + number), "DynamicComicName": name.lower(), "ComicName": name}
            series = {"LatestDate": today, "ComicPublished": "2004 - Present", "Type": "Print", "Status": "Active"}
            series |= {"LatestIssue": None if name == "Birch" else "2", "ComicPublisher": "DC"}
            conn.execute(comics.insert(), ids | series)
            row = {"ComicID": ids["ComicID"], "COMIC": name, "DynamicName": name.lower(), "ISSUE": "3"}
            row |= {"weeknumber": "9", "year": "2026", "SHIPDATE": today, "PUBLISHER": "DC", "IssueID": "i%s" % number}
            conn.execute(weekly.insert(), row)

    pull_list.new_pullcheck(9, "2026")

    assert sorted(call.kwargs["ComicName"] for call in checked.call_args_list) == ["Amber", "Cedar", "Dune"]
    with library.engine.connect() as conn:
        (report,) = conn.execute(select(exceptions_log)).mappings()
    assert "NoneType" in report["error"]
    (written,) = tmp_path.glob("specific_*.log")
    # SQLite users keep the name they had, the number of the row.
    number = "1" if library.engine.dialect.name == "sqlite" else "".join(filter(str.isdigit, report["date"]))
    assert written.name == "specific_%s.log" % number
    assert written.read_text().startswith("the line before it\n") and "AttributeError" in written.read_text()


def test_a_series_without_issues_finishes_loading(library):
    """The number that stands for "no issue yet" did not fit into the column of PostgreSQL and MySQL."""
    library.config.SERIES_METADATA_LOCAL = False
    library.config.BIGGIE_PUB = 55
    library.config.INDIE_PUB = 75
    with library.engine.begin() as conn:
        conn.execute(comics.update().where(comics.c.ComicID == "10").values(Status="Loading", LatestIssue=None))

    comic_add.update_issue_data(
        "10", "Harbor Lights", issued={"issuechoice": []}, comicIssues=0, SeriesYear="2004", find_annuals=False
    )

    with library.engine.connect() as conn:
        stored = conn.execute(select(comics).where(comics.c.ComicID == "10")).mappings().one()
    assert (stored["Status"], stored["Total"]) == ("Active", 0)
    sqlite = library.engine.dialect.name == "sqlite"
    assert stored["intLatestIssue"] == (-999999999001 if sqlite else configured.NOT_A_NUMBER)
    assert configured.stored_issue_number("2147483") == 2147483000
    assert configured.stored_issue_number("2147484") == (2147484000 if sqlite else configured.NOT_A_NUMBER)


def test_an_arc_shows_how_much_of_it_is_there(library, tmp_path):
    library.config.CACHE_DIR = str(tmp_path)
    with library.engine.begin() as conn:
        for number, status in enumerate(("Downloaded", "Archived", "Wanted")):
            row = {"IssueArcID": "a%s" % number, "StoryArcID": "a", "StoryArc": "Court", "ComicName": "Batman"}
            conn.execute(storyarcs.insert(), row | {"Status": status})

    (arc,) = storyarc_service.list_arcs()

    assert (arc["Have"], arc["Total"], arc["percent"]) == (2, 3, 66.7)
    assert type(arc["Have"]) is int


def test_search_missing_takes_a_long_series(library, monkeypatch):
    """MySQL's TEXT ends at 64 KB, which about 280 issues fill."""
    count = 400
    monkeypatch.setattr(runtime.current(), "search_queue", queue.Queue(), raising=False)
    health = {"viable_route": True, "routes": {"ddl": {"ready": True}, "nzb": {}, "torrent": {}}}
    monkeypatch.setattr("comicarr.app.search.health.get_search_health", lambda *_args, **_kwargs: health)
    # Reading the schema of PostgreSQL groups by a label, which the check for our own queries does not follow.
    event.remove(library.engine, "before_execute", _strict_grouping)
    assert ensure_acquisition_schema(library.engine).ready
    first = datetime.date(1995, 1, 4)
    rows = []
    for number in range(count):
        day = (first + datetime.timedelta(weeks=number)).isoformat()
        row = {"IssueID": str(400000 + number), "ComicID": "15", "ComicName": "Same", "Issue_Number": str(number)}
        row |= {"Int_IssueNumber": number * 1000, "IssueDate": day, "ReleaseDate": day, "DigitalDate": "0000-00-00"}
        rows.append(row | {"Status": None, "AcquisitionIntent": None})
    with library.engine.begin() as conn:
        conn.execute(issues.insert(), rows)
    ctx = AppContext(config=library.config)

    preview = series_service.preview_search_all_missing(ctx, "15", actor="reader", session_id="browser")
    with library.engine.connect() as conn:
        stored = conn.execute(select(acquisition_search_previews.c.eligible_json)).scalar_one()
    accepted = [
        series_service.search_all_missing(
            ctx,
            "15",
            "reader",
            confirm=True,
            preview_token=preview["preview_token"],
            fingerprint=preview["fingerprint"],
            session_id="browser",
        )
        for _press in range(2)
    ]

    assert preview["eligibleCount"] == count
    assert [(answer["success"], answer["accepted"]) for answer in accepted] == [(True, count)] * 2
    assert accepted[0]["run_id"] == accepted[1]["run_id"]
    if library.engine.dialect.name == "mysql":
        assert stored.startswith("zlib:")
    else:
        assert stored.startswith("[{") and len(stored) > 65535


def test_a_one_off_download_is_stored_as_its_readers_look_for_it(library):
    library.config.HIGHCOUNT = 0

    snatch_record.record_release_link(None, "Odd One 001", "Odd One", provider="indexer", nzb_id="n1", one_off=True)
    snatch_record.record_release_link("i7", "Odd Two 001", "Odd Two", provider="indexer", nzb_id="n2", one_off=True)
    snatch_record.record_release_link("i8", "Known 001", "Known", provider="indexer", nzb_id="n3")

    # The condition of the two lookups in postprocess_match.
    with library.engine.connect() as conn:
        found = conn.execute(select(nzblog.c.IssueID).where(nzblog.c.OneOff == "1").order_by(nzblog.c.IssueID))
        assert found.scalars().all() == ["900000", "i7"]


def test_times_of_jobs_and_pauses_are_read_as_stored(library):
    """MySQL shows six digits of a FLOAT: a pause that was over went on for up to 83 minutes."""
    start = 1798840000
    # One lies just above, one just below and one between the numbers with six digits.
    for now in (start + 400, start + 5200, start + 9600):
        health.record_worker_heartbeat("search", state="idle", timestamp=now - 15)
        health.record_route_outcome("nzb", success=False, error="500", timestamp=now - 400, blocked_until=now - 100)

        assert health.get_worker_health(now=now)["search"]["alive"] is True
        (route,) = search_queries.get_health_history_rows(library.engine, health.ROUTE_PREFIX)
        assert route["next_run_timestamp"] == pytest.approx(now - 100, abs=64)
        assert route["next_run_timestamp"] < now
        job = job_history.read_many(["%ssearch" % health.WORKER_PREFIX])["%ssearch" % health.WORKER_PREFIX]
        assert job["prev_run_timestamp"] == pytest.approx(now - 15, abs=64)


def test_phantom_issue_rows_are_copied_and_deleted(library):
    with library.engine.begin() as conn:
        for issue_id, comic_id in (("a1", None), ("i1", "10")):
            row = {"IssueID": issue_id, "ComicID": comic_id, "Issue_Number": "1", "Status": "Wanted"}
            conn.execute(issues.insert(), row)

    try:
        assert band_reconcile.cleanup_phantom_issue_rows() == {"copied": 1, "deleted": 1}
        assert band_reconcile.cleanup_phantom_issue_rows() == {"copied": 0, "deleted": 0}
        (kept,) = db.raw_select_all("SELECT IssueID, Issue_Number FROM %s" % band_reconcile.PHANTOM_BACKUP_TABLE)
        assert kept == {"IssueID": "a1", "Issue_Number": "1"}
        assert db.select_all(select(issues.c.IssueID)) == [{"IssueID": "i1"}]
    finally:
        with library.engine.begin() as conn:
            conn.execute(text("DROP TABLE IF EXISTS %s" % band_reconcile.PHANTOM_BACKUP_TABLE))
