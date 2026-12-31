#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A followed series on the pull list must not crash the weekly job.

When ``new_pullcheck`` matched a pull row to a followed series, it saved the
match with keys that are not ``weekly`` columns (``Status``, ``WEEKNUMBER``,
``YEAR``). SQLite's raw SQL ignores column-name case, but since the SQLAlchemy
Core upsert (#45) the write raised ``CompileError: Unconsumed column names``,
so any week with a followed series in it failed the whole pull-list run.
"""

import datetime
import queue
from unittest.mock import MagicMock

import pytest
from sqlalchemy import insert, select

from comicarr.app.common import configured as configured
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import comics, issues, metadata, weekly
from comicarr.app.search import service as search_service
from comicarr.app.series import service as series_service
from comicarr.app.weekly import pull_list as weeklypull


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


def _seed(engine, recent, pull_comicid="160294", pull_issue="24"):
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
        conn.execute(
            insert(weekly).values(
                COMIC="Absolute Batman",
                ISSUE=pull_issue,
                PUBLISHER="DC Comics",
                SHIPDATE="2026-09-23",
                STATUS=None,
                ComicID=pull_comicid,
                IssueID=None,
                DynamicName="absolutebatman",
                weeknumber="38",
                year="2026",
            )
        )


def _patch_pull_job(monkeypatch, upcoming):
    config = MagicMock()
    config.ANNUALS_ON = False
    config.BIGGIE_PUB = 55
    config.INDIE_PUB = 75
    config.AUTOWANT_UPCOMING = False
    monkeypatch.setattr(runtime.current(), "config", config)
    monkeypatch.setattr(series_service, "listPull", lambda week, year: ["160294"])
    monkeypatch.setattr(search_service, "LoadAlternateSearchNames", lambda *_args: None)
    monkeypatch.setattr(weeklypull.watchlist_match, "upcoming_update", MagicMock(return_value=upcoming), raising=False)
    monkeypatch.setattr(weeklypull.watchlist_match, "latest_update", MagicMock(), raising=False)
    # new_pullcheck logs and swallows per-row errors; surface them instead.
    swallowed = MagicMock()
    monkeypatch.setattr(configured, "log_that_exception", swallowed)
    return swallowed


def _pull_row():
    return db.select_one(select(weekly).where((weekly.c.weeknumber == "38") & (weekly.c.year == "2026")))


def test_a_matched_series_is_saved_on_its_pull_row(pull_db, monkeypatch):
    recent = (datetime.date.today() - datetime.timedelta(days=7)).isoformat()
    _seed(pull_db, recent)
    swallowed = _patch_pull_job(monkeypatch, {"Status": "Skipped", "ComicID": "160294", "IssueID": "1194150"})

    weeklypull.new_pullcheck(38, "2026")

    assert not swallowed.called, swallowed.call_args

    row = _pull_row()
    assert row["ComicID"] == "160294"
    assert row["IssueID"] == "1194150"
    assert row["STATUS"] == "Skipped"


@pytest.mark.parametrize("intent, status", [(None, "Wanted"), ("skipped", "Skipped")])
def test_an_issue_a_person_skipped_is_not_wanted_by_its_id(pull_db, monkeypatch, intent, status):
    """A series named Annual or Special is judged here when annuals are not integrated."""
    recent = (datetime.date.today() - datetime.timedelta(days=7)).isoformat()
    _seed(pull_db, recent)
    with pull_db.begin() as conn:
        conn.execute(weekly.update().values(IssueID="1194150"))
        conn.execute(issues.update().values(AcquisitionIntent=intent))
    swallowed = _patch_pull_job(monkeypatch, None)
    runtime.current().config.AUTOWANT_UPCOMING = True

    weeklypull.new_pullcheck(38, "2026")

    assert not swallowed.called, swallowed.call_args
    assert db.select_one(select(issues.c.Status))["Status"] == status


def test_a_name_match_too_far_ahead_is_skipped_without_error(pull_db, monkeypatch):
    # No ComicID on the pull row, so only the name matches, and #30 is too far
    # past the series' latest #23 to count. The skip used to log week["Issue"],
    # which new_pullcheck's lowercase rows do not have.
    recent = (datetime.date.today() - datetime.timedelta(days=7)).isoformat()
    _seed(pull_db, recent, pull_comicid=None, pull_issue="30")
    swallowed = _patch_pull_job(monkeypatch, None)

    weeklypull.new_pullcheck(38, "2026")

    assert not swallowed.called, swallowed.call_args
    row = _pull_row()
    assert row["ComicID"] is None
    assert row["STATUS"] is None


@pytest.mark.parametrize(
    "waiting, queued",
    [
        ([], True),
        ([{"comicid": "160294", "comicname": "Absolute Batman", "seriesyear": "2024", "run_id": "r"}], False),
        ([{"comicid": "160294", "r_mode": "updateissuedata", "calledfrom": "weeklycheck"}], False),
        ([{"comicid": "160294", "r_mode": "manualannual", "manual_comicid": "777"}], True),
        ([{"comicid": "999", "comicname": "Absolute Batman"}], True),
    ],
)
def test_a_series_that_waits_for_a_refresh_is_not_queued_again(pull_db, monkeypatch, waiting, queued):
    recent = (datetime.date.today() - datetime.timedelta(days=7)).isoformat()
    _seed(pull_db, recent)
    with pull_db.begin() as conn:
        conn.execute(weekly.update().values(IssueID="1194999", ISSUE="25"))
    _patch_pull_job(monkeypatch, None)
    refresh_queue = queue.Queue()
    for item in waiting:
        refresh_queue.put(item)
    monkeypatch.setattr(runtime.current(), "refresh_queue", refresh_queue)
    refresh = MagicMock()
    monkeypatch.setattr(weeklypull.add_workers, "queue_refreshes", refresh)

    weeklypull.new_pullcheck(38, "2026")

    assert refresh.called is queued


def test_adding_a_publisher_queues_each_new_series_once(pull_db, monkeypatch):
    with pull_db.begin() as conn:
        for comicid, issue in [("1", "1"), ("1", "2"), ("2", "1"), ("3", "1")]:
            conn.execute(
                insert(weekly).values(
                    COMIC="Series %s" % comicid,
                    ISSUE=issue,
                    PUBLISHER="Example Press",
                    ComicID=comicid,
                    weeknumber="38",
                    year="2026",
                )
            )
    config = MagicMock(IGNORED_PUBLISHERS=[], AUTO_MASS_ADD=False)
    monkeypatch.setattr(runtime.current(), "config", config)
    add_list = queue.Queue()
    add_list.put({"comicid": "4050-2", "comicname": "Series 2", "seriesyear": "2026"})
    monkeypatch.setattr(runtime.current(), "add_list", add_list)
    monkeypatch.setattr(runtime.current(), "series_being_added", "3")
    adds = MagicMock()
    monkeypatch.setattr(weeklypull.add_workers, "queue_series_adds", adds)

    result = weeklypull.mass_publishers(["Example Press"], "38", "2026")

    assert [item["comicid"] for item in adds.call_args.args[0]] == ["1"]
    assert result["series_count"] == 1


def test_a_new_series_is_matched_to_the_week_it_is_now(monkeypatch):
    from comicarr.app.weekly import pull

    monkeypatch.setattr(runtime.current(), "config", MagicMock(ALT_PULL=2))
    monkeypatch.setattr(runtime.current(), "pullbyfile", False)
    check = MagicMock()
    monkeypatch.setattr(weeklypull, "new_pullcheck", check)

    for week, stored in [(("38", "2026"), "38"), (("05", "2027"), "5")]:
        monkeypatch.setattr(pull.common_dates, "current_week", lambda now=week: now)
        pull.match_new_series("Absolute Batman", "160294")
        assert (check.call_args.kwargs["weeknumber"], check.call_args.kwargs["pullyear"]) == (stored, week[1])
