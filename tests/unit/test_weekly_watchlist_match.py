#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Characterization tests for the pull-list match (#1461).

They pin what ``upcoming_update`` and ``latest_update`` did in
``comicarr/updater.py`` before the move to ``app/weekly/watchlist_match.py``:
a pulled issue of a watched series becomes Wanted, an issue dated outside the
pull week is reported as an incorrect match, and a pulled issue the series
does not list yet goes to Upcoming. Series refresh and the source re-read are
faked. They describe current behavior, not intended behavior.
"""

import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, select

import comicarr
from comicarr.app.common import configured
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import annuals, comics, issues, metadata, upcoming
from comicarr.app.series import add, refresh
from comicarr.app.weekly import watchlist_match

WEEK = {"weeknumber": "10", "year": "2024"}


@pytest.fixture
def engine(monkeypatch):
    eng = create_engine("sqlite://")
    metadata.create_all(eng)
    monkeypatch.setattr(comicarr.app.core.db, "get_engine", lambda: eng)
    monkeypatch.setattr(runtime.current(), "pullbyfile", False, raising=False)
    monkeypatch.setattr(
        runtime.current(),
        "config",
        SimpleNamespace(
            ALT_PULL=0,
            ANNUALS_ON=False,
            AUTOWANT_UPCOMING=True,
            FAILED_DOWNLOAD_HANDLING=False,
            FAILED_AUTO=False,
        ),
        raising=False,
    )
    monkeypatch.setattr(
        configured,
        "weekly_info",
        lambda weeknumber, year: {"startweek": "March 03, 2024", "endweek": "March 09, 2024"},
    )
    with eng.begin() as conn:
        conn.execute(
            comics.insert(),
            {
                "ComicID": "100",
                "ComicName": "Absolute Batman",
                "ComicYear": "2024",
                "Status": "Active",
                "LastUpdated": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            },
        )
    return eng


@pytest.fixture
def series_refresh(monkeypatch):
    fake = MagicMock(return_value=None)
    monkeypatch.setattr(refresh, "refresh_series_metadata", fake)
    return fake


def _insert_issue(eng, status, release_date, **values):
    with eng.begin() as conn:
        conn.execute(
            issues.insert(),
            {
                "IssueID": "i5",
                "ComicID": "100",
                "ComicName": "Absolute Batman",
                "Issue_Number": "5",
                "Int_IssueNumber": 5000,
                "IssueDate": release_date,
                "ReleaseDate": release_date,
                "Status": status,
                **values,
            },
        )


def _status(eng):
    with eng.connect() as conn:
        return conn.execute(select(issues.c.Status).where(issues.c.IssueID == "i5")).scalar_one()


def test_pulled_skipped_issue_becomes_wanted(engine, series_refresh):
    _insert_issue(engine, "Skipped", "2024-03-06")

    result = watchlist_match.upcoming_update("100", "Absolute Batman", "5", "2024-03-06", weekinfo=WEEK)

    assert result == {"Status": "Wanted", "ComicID": "100", "IssueID": "i5"}
    assert _status(engine) == "Wanted"
    series_refresh.assert_called_once_with(["100"], calledfrom="weekly")


def test_downloaded_issue_keeps_its_status(engine, series_refresh):
    _insert_issue(engine, "Downloaded", "2024-03-06")

    result = watchlist_match.upcoming_update("100", "Absolute Batman", "5", "2024-03-06", weekinfo=WEEK)

    assert result == {"Status": "Downloaded", "ComicID": "100", "IssueID": "i5"}
    assert _status(engine) == "Downloaded"


def test_wanted_issue_dated_outside_the_week_is_an_incorrect_match(engine, series_refresh):
    _insert_issue(engine, "Wanted", "2023-01-04")

    result = watchlist_match.upcoming_update("100", "Absolute Batman", "5", "2024-03-06", weekinfo=WEEK)

    assert result == {"Status": "incorrect_match", "ComicID": "100", "IssueID": "i5"}
    assert _status(engine) == "Wanted", "another date does not mean that nobody wants the issue"
    series_refresh.assert_not_called()


@pytest.mark.parametrize("release_date", ["2024-03-06", "0000-00-00"])
@pytest.mark.parametrize(
    "status, intent, autowant",
    [("Skipped", "skipped", True), ("Ignored", "ignored", True), ("Ignored", None, True), ("Ignored", None, False)],
)
def test_what_a_person_skipped_or_ignored_stays(engine, series_refresh, status, intent, autowant, release_date):
    runtime.current().config.AUTOWANT_UPCOMING = autowant
    _insert_issue(engine, status, release_date, IssueDate="2024-03-06", AcquisitionIntent=intent)

    result = watchlist_match.upcoming_update("100", "Absolute Batman", "5", "2024-03-06", weekinfo=WEEK)

    assert result == {"Status": status, "ComicID": "100", "IssueID": "i5"}, "the pull list shows it too"
    assert _status(engine) == status


@pytest.mark.parametrize(
    "status, cover_date, digital_date, stored",
    [
        ("Wanted", "2024-05-01", None, "2024-03-06"),
        ("Wanted", "2024-02-01", "0000-00-00", "2024-03-06"),
        ("Wanted", "2024-05-01", "2024-05-02", "0000-00-00"),
        ("Wanted", "2019-05-01", None, "0000-00-00"),
        ("Skipped", "2024-05-01", None, "0000-00-00"),
    ],
)
def test_a_wanted_issue_without_a_store_date_gets_the_day_of_the_pull_list(
    engine, series_refresh, status, cover_date, digital_date, stored
):
    """Auto-Search goes by the cover date otherwise, which is up to some months late."""
    _insert_issue(engine, status, "0000-00-00", IssueDate=cover_date, DigitalDate=digital_date)

    watchlist_match.upcoming_update("100", "Absolute Batman", "5", "2024-03-06", weekinfo=WEEK)

    with engine.connect() as conn:
        row = conn.execute(select(issues.c.Status, issues.c.ReleaseDate)).one()
    assert row == (status, stored)


def test_a_wanted_annual_without_a_store_date_stays_wanted(engine, series_refresh):
    runtime.current().config.ANNUALS_ON = True
    with engine.begin() as conn:
        conn.execute(
            annuals.insert(),
            {
                "IssueID": "a1",
                "ComicID": "100",
                "ReleaseComicID": "200",
                "Issue_Number": "1",
                "IssueDate": "2024-05-01",
                "ReleaseDate": "0000-00-00",
                "Status": "Wanted",
            },
        )

    watchlist_match.upcoming_update("200", "Absolute Batman Annual", "1", "2024-03-06", weekinfo=WEEK)

    with engine.connect() as conn:
        assert conn.execute(select(annuals.c.Status, annuals.c.ReleaseDate)).one() == ("Wanted", "2024-03-06")
        assert conn.execute(select(issues)).first() is None


def test_issue_the_series_does_not_list_yet_links_the_pull_entry(engine, series_refresh, monkeypatch):
    reread = MagicMock()
    monkeypatch.setattr(add, "update_issue_data", reread)

    result = watchlist_match.upcoming_update("100", "Absolute Batman", "6", "2024-03-06", weekinfo=WEEK)

    assert result == {"ComicID": "100", "IssueID": None, "Status": None}
    # LastUpdated is recent, so the source is not re-read inside five hours.
    reread.assert_not_called()
    with engine.connect() as conn:
        assert conn.execute(select(upcoming)).first() is None


def test_issue_the_series_does_not_list_yet_rereads_the_source_on_forcecheck(engine, series_refresh, monkeypatch):
    reread = MagicMock()
    monkeypatch.setattr(add, "update_issue_data", reread)

    watchlist_match.upcoming_update("100", "Absolute Batman", "6", "2024-03-06", forcecheck="yes", weekinfo=WEEK)

    reread.assert_called_once_with("100", "Absolute Batman", calledfrom="weeklycheck")


def test_latest_update_records_the_newest_issue_on_the_series(engine):
    watchlist_match.latest_update(ComicID="100", LatestIssue="6", LatestDate="2024-03-06")

    with engine.connect() as conn:
        row = conn.execute(select(comics).where(comics.c.ComicID == "100")).mappings().one()
    assert (row["LatestIssue"], row["intLatestIssue"], row["LatestDate"]) == ("6", 6000, "2024-03-06")


def test_an_odd_issue_on_the_pull_list_does_not_become_the_latest_one(engine):
    watchlist_match.latest_update(ComicID="100", LatestIssue="6", LatestDate="2024-03-06")

    watchlist_match.latest_update(ComicID="100", LatestIssue="FCBD", LatestDate="2024-05-04")

    with engine.connect() as conn:
        row = conn.execute(select(comics).where(comics.c.ComicID == "100")).mappings().one()
    assert (row["LatestIssue"], row["intLatestIssue"], row["LatestDate"]) == ("6", 6000, "2024-05-04")


def test_an_odd_issue_becomes_wanted_when_its_series_was_out_of_step(engine, series_refresh):
    _insert_issue(engine, "Skipped", "2024-03-06")
    with engine.begin() as conn:
        conn.execute(issues.update().values(Issue_Number="FCBD", Int_IssueNumber=configured.NOT_A_NUMBER))
    series_refresh.return_value = True

    result = watchlist_match.upcoming_update("100", "Absolute Batman", "FCBD", "2024-03-06", weekinfo=WEEK)

    assert result == {"Status": "Wanted", "ComicID": "100", "IssueID": "i5"}


MEANWHILE = {
    "skipped": {"Status": "Skipped", "AcquisitionIntent": "skipped"},
    "ignored": {"Status": "Ignored", "AcquisitionIntent": "ignored"},
    "archived": {"Status": "Archived"},
    "grabbed": {"Status": "Snatched"},
    "imported": {"Status": "Downloaded", "Location": "Absolute Batman 005.cbz"},
}


@pytest.mark.parametrize("table", [issues, annuals], ids=["issue", "annual"])
@pytest.mark.parametrize("before", ["Wanted", "Skipped"])
@pytest.mark.parametrize("asked", ["the count is off", "always refreshed", "nothing refreshed"])
@pytest.mark.parametrize("press", MEANWHILE)
def test_what_happens_to_an_issue_during_the_pull_check_stays(
    engine, series_refresh, monkeypatch, press, asked, before, table
):
    """The check writes the status after a refresh, which waits for ComicVine, or at once when there is none."""
    runtime.current().config.ANNUALS_ON = True
    _insert_issue(engine, before, "2024-03-06")
    if table is annuals:
        columns = ("IssueID", "ComicID", "Issue_Number", "IssueDate", "ReleaseDate", "Status")
        with engine.begin() as conn:
            row = conn.execute(issues.select()).mappings().one()
            conn.execute(annuals.insert(), {**{name: row[name] for name in columns}, "ReleaseComicID": "200"})
            conn.execute(issues.delete())
    comicid, name = ("200", "Absolute Batman Annual") if table is annuals else ("100", "Absolute Batman")
    calls = []

    def meanwhile():
        with engine.begin() as conn:
            conn.execute(table.update().values(MEANWHILE[press]))

    def refreshed(_ids, calledfrom=None):
        calls.append(calledfrom)
        if asked == "the count is off" and calledfrom == "weekly":
            return True
        if asked != "nothing refreshed":
            meanwhile()
        return None

    series_refresh.side_effect = refreshed
    if asked == "nothing refreshed":
        write = db.run_transaction
        monkeypatch.setattr(db, "run_transaction", lambda work: (meanwhile(), write(work)))

    watchlist_match.upcoming_update(comicid, name, "5", "2024-03-06", weekinfo=WEEK)

    with engine.connect() as conn:
        stored = conn.execute(table.select()).mappings().one()
    assert {column: stored[column] for column in MEANWHILE[press]} == MEANWHILE[press]
    assert calls == (["weekly", None] if asked == "the count is off" else ["weekly"])


def test_an_issue_its_refresh_removed_is_passed_over(engine, series_refresh):
    _insert_issue(engine, "Wanted", "2024-03-06")

    def refreshed(_ids, calledfrom=None):
        with engine.begin() as conn:
            conn.execute(issues.delete())

    series_refresh.side_effect = refreshed

    assert watchlist_match.upcoming_update("100", "Absolute Batman", "5", "2024-03-06", weekinfo=WEEK) is None
    with engine.connect() as conn:
        assert conn.execute(select(issues)).first() is None
