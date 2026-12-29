#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Characterization tests for the weekly pull (#1203).

They pin what ``pull_runner`` and ``pull_list`` do: the scheduled job, fetching the pull list, matching a
stored week against the library (one row that marks an issue Wanted, one that
matches nothing), and the future-release check. Providers are faked.
"""

import datetime
from unittest.mock import MagicMock, call

import pytest
from sqlalchemy import insert, select

from comicarr.app.common import configured as configured
from comicarr.app.common import dates as common_dates
from comicarr.app.core import db, job_history, runtime
from comicarr.app.core.tables import comics, issues, metadata, weekly
from comicarr.app.search import service as search_service
from comicarr.app.series import service as series_service
from comicarr.app.weekly import pull_list as weeklypull
from comicarr.app.weekly import pull_runner as weeklypullit


@pytest.fixture
def pull_db(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(runtime.current(), "config", None, raising=False)
    db.shutdown_engine()
    engine = db.get_engine()
    metadata.create_all(engine)
    yield engine
    db.shutdown_engine()


def _seed_library(engine):
    recent = (datetime.date.today() - datetime.timedelta(days=7)).isoformat()
    with engine.begin() as conn:
        conn.execute(
            insert(comics).values(
                ComicID="160294",
                ComicName="Absolute Batman",
                ComicName_Filesafe="Absolute Batman",
                ComicYear="2024",
                ComicPublisher="DC Comics",
                ComicPublished="October 2024 - Present",
                LatestDate=recent,
                LatestIssue="23",
                Status="Active",
                DynamicComicName="absolutebatman",
                Type="Print",
                ForceContinuing=0,
            )
        )
        conn.execute(
            insert(issues).values(
                IssueID="1194150",
                ComicID="160294",
                ComicName="Absolute Batman",
                Issue_Number="24",
                Int_IssueNumber=24000,
                IssueDate="2026-11-01",
                ReleaseDate="2026-09-23",
                Status="Skipped",
            )
        )


def _seed_pull_row(engine, **row):
    values = {
        "PUBLISHER": "DC Comics",
        "SHIPDATE": "2026-09-23",
        "STATUS": None,
        "weeknumber": "38",
        "year": "2026",
    }
    values.update(row)
    with engine.begin() as conn:
        conn.execute(insert(weekly).values(**values))


def _patch_match(monkeypatch, *, autowant, listed):
    config = MagicMock()
    config.ANNUALS_ON = False
    config.BIGGIE_PUB = 55
    config.INDIE_PUB = 75
    config.AUTOWANT_UPCOMING = autowant
    config.AUTO_MASS_ADD = False
    monkeypatch.setattr(runtime.current(), "config", config)
    monkeypatch.setattr(series_service, "listPull", lambda week, year: listed)
    monkeypatch.setattr(search_service, "LoadAlternateSearchNames", lambda *_args: None)
    upcoming_update = MagicMock(return_value=None)
    monkeypatch.setattr(weeklypull.watchlist_match, "upcoming_update", upcoming_update, raising=False)
    monkeypatch.setattr(weeklypull.watchlist_match, "latest_update", MagicMock(), raising=False)
    refresh_thread = MagicMock()
    monkeypatch.setattr(weeklypull.add_workers, "queue_refreshes", refresh_thread)
    # new_pullcheck logs and swallows per-row errors; surface them instead.
    swallowed = MagicMock()
    monkeypatch.setattr(configured, "log_that_exception", swallowed)
    return upcoming_update, refresh_thread, swallowed


def _pull_row(comic):
    return db.select_one(select(weekly).where(weekly.c.COMIC == comic))


def _issue_status():
    return db.select_one(select(issues.c.Status).where(issues.c.IssueID == "1194150"))["Status"]


def test_a_pull_row_for_a_followed_series_marks_its_issue_wanted(pull_db, monkeypatch):
    _seed_library(pull_db)
    _seed_pull_row(
        pull_db,
        COMIC="Absolute Batman",
        ISSUE="24",
        ComicID="160294",
        IssueID="1194150",
        DynamicName="absolutebatman",
    )
    upcoming_update, refresh_thread, swallowed = _patch_match(monkeypatch, autowant=True, listed=["160294"])

    assert weeklypull.new_pullcheck(38, "2026") is None

    assert not swallowed.called, swallowed.call_args
    upcoming_update.assert_called_once()
    assert upcoming_update.call_args.kwargs["ComicID"] == "160294"
    assert upcoming_update.call_args.kwargs["IssueNumber"] == "24"
    assert upcoming_update.call_args.kwargs["weekinfo"] == {"weeknumber": 38, "year": "2026"}
    row = _pull_row("Absolute Batman")
    assert (row["ComicID"], row["IssueID"], row["STATUS"]) == ("160294", "1194150", "Wanted")
    assert (row["weeknumber"], row["year"]) == ("38", "2026")
    assert _issue_status() == "Wanted"
    # The issue is already in the library, so no series refresh is queued.
    refresh_thread.assert_not_called()


def test_a_followed_series_without_autowant_is_left_skipped(pull_db, monkeypatch):
    _seed_library(pull_db)
    _seed_pull_row(
        pull_db,
        COMIC="Absolute Batman",
        ISSUE="24",
        ComicID="160294",
        IssueID="1194150",
        DynamicName="absolutebatman",
    )
    _, _, swallowed = _patch_match(monkeypatch, autowant=False, listed=["160294"])

    weeklypull.new_pullcheck(38, "2026")

    assert not swallowed.called, swallowed.call_args
    assert _pull_row("Absolute Batman")["STATUS"] == "Skipped"
    assert _issue_status() == "Skipped"


def test_a_pull_row_that_matches_nothing_in_the_library_changes_nothing(pull_db, monkeypatch):
    _seed_library(pull_db)
    _seed_pull_row(
        pull_db,
        COMIC="Some Other Book",
        ISSUE="1",
        ComicID="999999",
        IssueID="888888",
        DynamicName="someotherbook",
    )
    upcoming_update, refresh_thread, swallowed = _patch_match(monkeypatch, autowant=True, listed=[])

    weeklypull.new_pullcheck(38, "2026")

    assert not swallowed.called, swallowed.call_args
    upcoming_update.assert_not_called()
    refresh_thread.assert_not_called()
    row = _pull_row("Some Other Book")
    assert (row["ComicID"], row["IssueID"], row["STATUS"]) == ("999999", "888888", None)
    assert _issue_status() == "Skipped"


def test_fetch_pull_list_loads_both_weeks_from_walksoftly_and_matches_each(monkeypatch):
    config = MagicMock()
    config.ALT_PULL = 2
    config.CACHE_DIR = "/tmp"
    monkeypatch.setattr(runtime.current(), "config", config)
    monkeypatch.setattr(
        configured,
        "weekly_info",
        lambda: {"weeknumber": 33, "year": 2026, "prev_weeknumber": 32, "prev_year": 2026},
    )
    locg_calls = []

    def fake_locg(**kwargs):
        locg_calls.append(kwargs)
        return {"status": "success", "count": 3, **kwargs}

    monkeypatch.setattr(weeklypull.locg, "locg", fake_locg)
    monkeypatch.setattr(weeklypull.db, "select_one", lambda _stmt: {"SHIPDATE": "20260813"})
    monkeypatch.setattr(weeklypull.time, "sleep", lambda *_args: None)
    new_pullcheck = MagicMock()
    monkeypatch.setattr(weeklypull, "new_pullcheck", new_pullcheck)

    result = weeklypull.pullit()

    assert result == {"status": "success"}
    assert locg_calls == [{"weeknumber": 32, "year": 2026}, {"weeknumber": 33, "year": 2026}]
    assert new_pullcheck.call_args_list == [call(32, 2026), call(33, 2026)]


def test_fetch_pull_list_reports_an_out_of_date_client_as_failure(monkeypatch):
    config = MagicMock()
    config.ALT_PULL = 2
    config.CACHE_DIR = "/tmp"
    monkeypatch.setattr(runtime.current(), "config", config)
    monkeypatch.setattr(
        configured,
        "weekly_info",
        lambda: {"weeknumber": 33, "year": 2026, "prev_weeknumber": 32, "prev_year": 2026},
    )
    monkeypatch.setattr(weeklypull.locg, "locg", lambda **kwargs: {"status": "update_required"})
    monkeypatch.setattr(weeklypull.db, "select_one", lambda _stmt: {"SHIPDATE": "20260813"})
    new_pullcheck = MagicMock()
    monkeypatch.setattr(weeklypull, "new_pullcheck", new_pullcheck)

    assert weeklypull.pullit() == {"status": "failure"}
    new_pullcheck.assert_not_called()


def test_check_future_releases_with_no_new_series_searches_nothing(pull_db, monkeypatch):
    find_comic = MagicMock()
    monkeypatch.setattr(weeklypull.mb, "findComic", find_comic)

    assert weeklypull.future_check() is None
    find_comic.assert_not_called()


def test_weekly_job_fetches_then_checks_future_releases(monkeypatch):
    order = []
    monkeypatch.setattr(job_history, "job_management", MagicMock())
    monkeypatch.setattr(common_dates, "utctimestamp", lambda: 123.0)
    monkeypatch.setattr(weeklypullit.pull_list, "pullit", lambda: order.append("pullit") or {"status": "success"})
    monkeypatch.setattr(weeklypullit.pull_list, "future_check", lambda: order.append("future_check"))
    monkeypatch.setattr(runtime.current(), "weekly_status", "Queued")
    monkeypatch.setattr(runtime.current(), "ai_client", None, raising=False)

    assert weeklypullit.Weekly().run() is None

    assert order == ["pullit", "future_check"]
    assert runtime.current().weekly_status == "Waiting"


def test_weekly_job_reraises_a_reported_pull_failure(monkeypatch):
    future_check = MagicMock()
    monkeypatch.setattr(job_history, "job_management", MagicMock())
    monkeypatch.setattr(common_dates, "utctimestamp", lambda: 123.0)
    monkeypatch.setattr(weeklypullit.pull_list, "pullit", lambda: {"status": "failure", "cause": "down"})
    monkeypatch.setattr(weeklypullit.pull_list, "future_check", future_check)
    monkeypatch.setattr(runtime.current(), "weekly_status", "Queued")

    with pytest.raises(RuntimeError, match="down"):
        weeklypullit.Weekly().run()

    future_check.assert_not_called()
    assert runtime.current().weekly_status == "Error"


@pytest.mark.parametrize("enabled", [False, True])
def test_annual_lookups_and_matching_share_the_pull_setting(pull_db, monkeypatch, enabled):
    from comicarr.app.core.tables import annuals
    from tests.query_count import count_statements

    _seed_library(pull_db)
    with pull_db.begin() as conn:
        conn.execute(
            insert(annuals).values(
                ComicID="160294",
                IssueID="222",
                ReleaseComicID="333",
                ReleaseComicName="Absolute Batman Annual",
                Status="Skipped",
            )
        )
    _seed_pull_row(
        pull_db, COMIC="Absolute Batman Annual", ISSUE="1", ComicID="333", IssueID="222", DynamicName="batmanannual"
    )
    upcoming, refresh, swallowed = _patch_match(monkeypatch, autowant=True, listed=[])
    config = runtime.current().config
    config.ANNUALS_ON = enabled

    # A settings change during matching takes effect on the next pass.
    def change_setting(**kwargs):
        config.ANNUALS_ON = not enabled

    upcoming.side_effect = change_setting
    with count_statements(pull_db) as sql:
        weeklypull.new_pullcheck(38, "2026")

    assert not swallowed.called, swallowed.call_args
    refresh.assert_not_called()
    assert upcoming.call_count == int(enabled)
    if not enabled:
        assert not any("FROM annuals" in statement for statement in sql.statements)
    row = db.select_one(select(annuals.c.Status).where(annuals.c.IssueID == "222"))
    assert row["Status"] == ("Wanted" if enabled else "Skipped")


def _follow(engine, **series):
    with engine.begin() as conn:
        conn.execute(insert(comics).values(Status="Active", LatestIssue="1", AlternateSearch=None, **series))


def test_a_followed_manga_does_not_stop_the_comics_from_matching(pull_db, monkeypatch):
    """A manga id is not a number. It made every pull row fail, and then the job."""
    _seed_library(pull_db)
    _follow(
        pull_db,
        ComicID="md-7c1a2f3e",
        ComicName="Night Harbor",
        DynamicComicName="nightharbor",
        ComicPublisher="Harbor",
        ComicPublished="Present",
        LatestDate=datetime.date.today().isoformat(),
        ForceContinuing=1,
    )
    _seed_pull_row(
        pull_db,
        COMIC="Absolute Batman",
        ISSUE="24",
        ComicID="160294",
        IssueID="1194150",
        DynamicName="absolutebatman",
    )
    _, _, swallowed = _patch_match(monkeypatch, autowant=True, listed=["160294"])

    weeklypull.new_pullcheck(38, "2026")

    assert not swallowed.called, swallowed.call_args
    assert _issue_status() == "Wanted"


def test_a_series_without_a_publisher_does_not_stop_the_comics_from_matching(pull_db, monkeypatch):
    _seed_library(pull_db)
    _follow(
        pull_db,
        ComicID="170001",
        ComicName="Night Harbor",
        DynamicComicName="nightharbor",
        ComicPublisher=None,
        ComicPublished="2024 - Present",
        LatestDate=datetime.date.today().isoformat(),
        ForceContinuing=0,
    )
    _seed_pull_row(
        pull_db,
        COMIC="Absolute Batman",
        ISSUE="24",
        ComicID="160294",
        IssueID="1194150",
        DynamicName="absolutebatman",
    )
    _, _, swallowed = _patch_match(monkeypatch, autowant=True, listed=["160294"])

    weeklypull.new_pullcheck(38, "2026")

    assert not swallowed.called, swallowed.call_args
    assert _issue_status() == "Wanted"


def test_an_annual_without_an_id_does_not_stop_the_comics_from_matching(pull_db, monkeypatch):
    from comicarr.app.core.tables import annuals

    _seed_library(pull_db)
    with pull_db.begin() as conn:
        conn.execute(insert(annuals).values(ComicID="160294", IssueID="222", ReleaseComicID=None, Deleted=0))
    _seed_pull_row(
        pull_db,
        COMIC="Absolute Batman",
        ISSUE="24",
        ComicID="160294",
        IssueID="1194150",
        DynamicName="absolutebatman",
    )
    _, _, swallowed = _patch_match(monkeypatch, autowant=True, listed=["160294"])
    runtime.current().config.ANNUALS_ON = True

    weeklypull.new_pullcheck(38, "2026")

    assert not swallowed.called, swallowed.call_args
    assert _issue_status() == "Wanted"


def test_one_unreadable_pull_row_is_logged_and_the_rest_still_match(pull_db, monkeypatch):
    _seed_library(pull_db)
    _seed_pull_row(pull_db, COMIC="Aaa Broken", ISSUE="1", ComicID="not-an-id", IssueID="7", DynamicName="aaabroken")
    _seed_pull_row(
        pull_db,
        COMIC="Absolute Batman",
        ISSUE="24",
        ComicID="160294",
        IssueID="1194150",
        DynamicName="absolutebatman",
    )
    _seed_pull_row(pull_db, COMIC="Zzz Broken", ISSUE="9", ComicID="nor-this", IssueID="8", DynamicName="zzzbroken")
    # The broken rows reach the matching loop because the library follows their names.
    for comic_id, name in (("11", "aaabroken"), ("12", "zzzbroken")):
        _follow(pull_db, ComicID=comic_id, ComicName=name, DynamicComicName=name, ComicPublished="2001")
    _, _, swallowed = _patch_match(monkeypatch, autowant=True, listed=["160294"])

    weeklypull.new_pullcheck(38, "2026")

    reported = [args[0][0] for args in swallowed.call_args_list]
    # A row that fails early is not reported under the previous row's name.
    assert [(e["issuenumber"], e["comicname"], e["comicid"], e["issueid"]) for e in reported] == [
        ("1", None, None, None),
        ("9", None, None, None),
    ]
    assert _issue_status() == "Wanted"


def test_a_new_series_is_matched_against_the_week_it_is_added_in(monkeypatch):
    from types import SimpleNamespace

    from comicarr.app.weekly import pull

    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(ALT_PULL=2), raising=False)
    monkeypatch.setattr(runtime.current(), "pullbyfile", False)
    check = MagicMock()
    monkeypatch.setattr(weeklypull, "new_pullcheck", check)
    for week in ("46", "2026"), ("47", "2026"):
        monkeypatch.setattr(pull, "pull_week", lambda week=week: week)
        pull.match_new_series("Saga", "101")
    assert [(c.kwargs["weeknumber"], c.kwargs["pullyear"]) for c in check.call_args_list] == [
        ("46", "2026"),
        ("47", "2026"),
    ]
