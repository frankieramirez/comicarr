#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Stored server times leave the server with their UTC offset, so a browser in any zone reads them right."""

import datetime
import time

import pytest

from comicarr.app.common.dates import with_utc_offset
from comicarr.app.core import db
from comicarr.app.core.tables import acquisition_run_items, ddl_info, pipeline_journal, snatched
from tests.unit.test_activity_read_apis import _journal, activity_db  # noqa: F401


@pytest.fixture
def server_zone(monkeypatch):
    """Set the zone of the server process, as TZ does for the container."""

    def use(name):
        monkeypatch.setenv("TZ", name)
        time.tzset()

    yield use
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize(
    "zone, stored, sent",
    [
        ("Etc/UTC", "2026-07-10 12:00:00", "2026-07-10 12:00:00+00:00"),
        ("America/New_York", "2026-07-10 12:00:00", "2026-07-10 12:00:00-04:00"),
        # Winter and summer time side by side: each row gets the offset of its own day.
        ("America/New_York", "2026-12-10 12:00:00", "2026-12-10 12:00:00-05:00"),
        ("Asia/Kolkata", "2026-07-10 12:00", "2026-07-10 12:00:00+05:30"),
        ("Asia/Kolkata", "2026-07-10 12:00:00+00:00", "2026-07-10 12:00:00+00:00"),
        ("Asia/Kolkata", "2026-07-10T12:00:00Z", "2026-07-10T12:00:00Z"),
        # A day stays a day: with a time zone it could become the day before.
        ("Asia/Kolkata", "2026-07-10", "2026-07-10"),
        ("Asia/Kolkata", "0000-00-00 00:00:00", "0000-00-00 00:00:00"),
        ("Asia/Kolkata", "not a date at all", "not a date at all"),
        ("Asia/Kolkata", "", ""),
        ("Asia/Kolkata", None, None),
    ],
)
def test_a_stored_time_gets_the_offset_of_its_own_day(server_zone, zone, stored, sent):
    server_zone(zone)
    assert with_utc_offset(stored) == sent


def _run_item(item_id, updated_at):
    return {
        "item_id": item_id,
        "run_id": "run-1",
        "command_kind": "search",
        "entity_type": "issue",
        "entity_id": str(item_id),
        "state": "running",
        "dispatch_state": "accepted",
        "queue_priority": "normal",
        "attempt_count": 1,
        "created_at": updated_at,
        "updated_at": updated_at,
    }


def test_every_download_list_sends_the_offset(activity_db, server_zone):  # noqa: F811
    from comicarr.app.activity import service as activity
    from comicarr.app.attention import read
    from comicarr.app.attention.router import serialize_view
    from comicarr.app.downloads import service
    from comicarr.app.mcp.tools.activity import _problem

    server_zone("Asia/Kolkata")
    stored, sent = "2026-07-10 12:00:00", "2026-07-10 12:00:00+05:30"
    with activity_db.begin() as conn:
        conn.execute(pipeline_journal.insert(), _journal(release_key="bad", updated_date=stored))
        conn.execute(
            pipeline_journal.insert(),
            _journal(release_key="moving", stage="snatched", stage_rank=10, fail_reason=None, updated_date=stored),
        )
        conn.execute(
            ddl_info.insert(), {"ID": "1", "status": "Queued", "updated_date": stored[:16], "submit_date": stored}
        )
        conn.execute(snatched.insert(), {"IssueID": "1", "Status": "Snatched", "DateAdded": stored})

    view = serialize_view(read())
    group = view["results"][0]
    assert (group["newest_updated_at"], group["oldest_updated_at"]) == (sent, sent)
    assert group["members"][0]["updated_date"] == sent
    assert view["causes"][0]["newest_updated_at"] == sent
    assert [item["updated_at"] for item in activity.get_in_flight()["results"]] == [sent]
    for paged in ({}, {"limit": 25}):
        queue, history = service.get_ddl_queue(**paged), service.get_history(**paged)
        if paged:
            queue, history = queue["queue"], history["history"]
        assert (queue[0]["updated_date"], queue[0]["submit_date"]) == (sent, sent)
        assert history[0]["DateAdded"] == sent

    problem = _problem(read().groups[0])
    assert (problem.newest_at, problem.oldest_at, problem.items[0].updated_at) == (sent, sent, sent)
    # The stored text is what the server compares, so it stays as it was.
    assert db.select_all(pipeline_journal.select())[0]["updated_date"] == stored


def test_in_flight_is_sorted_by_the_moment_and_not_by_the_text(activity_db, server_zone):  # noqa: F811
    from comicarr.app.activity import queries

    server_zone("Asia/Kolkata")
    with activity_db.begin() as conn:
        # 12:00 in India is 06:30 UTC, between the two searches.
        conn.execute(
            pipeline_journal.insert(),
            _journal(release_key="06:30", stage="snatched", fail_reason=None, updated_date="2026-07-10 12:00:00"),
        )
        conn.execute(
            pipeline_journal.insert(),
            _journal(release_key="no-time", stage="snatched", fail_reason=None, updated_date="unknown"),
        )
        conn.execute(acquisition_run_items.insert(), _run_item(5, "2026-07-10T05:00:00+00:00"))
        conn.execute(acquisition_run_items.insert(), _run_item(7, "2026-07-10T07:00:00+00:00"))

    items = queries.list_in_flight_items()
    assert [item.get("item_id") or item["release_key"] for item in items] == [7, "06:30", 5, "no-time"]


def test_a_time_of_this_moment_is_this_moment_in_every_server_zone(server_zone):
    from comicarr.app.common import dates

    for zone in ("Etc/UTC", "America/Los_Angeles", "Europe/Berlin", "Pacific/Auckland"):
        server_zone(zone)
        read_back = datetime.datetime.fromisoformat(with_utc_offset(dates.now()))
        age = datetime.datetime.now(datetime.timezone.utc) - read_back
        assert datetime.timedelta(0) <= age < datetime.timedelta(seconds=30)
