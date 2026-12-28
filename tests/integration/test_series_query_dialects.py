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

import zipfile
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import event, select
from sqlalchemy.sql import Select, visitors
from sqlalchemy.sql.functions import FunctionElement

from comicarr.app.common import configured
from comicarr.app.core import db, job_history, runtime
from comicarr.app.core.tables import annuals, comics, issues, metadata, snatched, storyarcs
from comicarr.app.library.filechecker import FileChecker
from comicarr.app.series import comic_add, folder_rescan, watchlist_refresh
from comicarr.app.series import service as series_service
from comicarr.app.storyarcs import queries as storyarc_queries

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
