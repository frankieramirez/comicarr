#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Search for a new issue soon after it is Wanted instead of at the next daily Auto-Search.

The pull list, the updater and the manga sync mark new issues Wanted all day,
often before anyone has posted them. This job looks for Wanted issues released
in the last ``RECENT_RELEASE_DAYS`` days and queues the ordinary search

* of each one that no search has asked for yet, and
* again every ``AGAIN_HOURS`` while it came out less than ``AGAIN_DAYS`` days ago.

With RSS on, the feeds show a new post within minutes. So these searches then ask
only the providers without a feed, which are Torznab and Prowlarr's own search.
Only the ``MOST_ISSUES`` newest are looked after, so a large import or
a long list of missing issues does not add thousands of requests. Everything
else waits for Auto-Search, which is unchanged.

It only fills the search queue. The search delay, provider pauses and
maintenance mode hold there as for every other search.
"""

import datetime
import uuid

from sqlalchemy import func, select

from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import acquisition_run_items, issues
from comicarr.app.search.backlog import RECENT_RELEASE_DAYS, _config_int
from comicarr.app.search.queue import NEW_ISSUE

INTERVAL_MINUTES = 20
JOB_ID = "new_wanted"
AGAIN_HOURS = 8
AGAIN_DAYS = 2
MOST_ISSUES = 50


def _auto_search_is_on():
    job = runtime.current().scheduler.get_job("search")
    return job is not None and job.next_run_time is not None


def _covered_by_rss(config):
    """Whether the RSS check reads the new posts of the providers; holds both answers when they differ."""
    from comicarr.app.search.providers import effective_provider_plan, has_feed

    return {has_feed(candidate) for candidate in effective_provider_plan(config)}


def skips_feeds(run):
    """Whether the searches of *run* ask only the providers without a feed, as there are both kinds."""
    config = runtime.current().config
    return bool(run and run["trigger"] == JOB_ID and config.ENABLE_RSS and len(_covered_by_rss(config)) == 2)


def _newest_wanted(today):
    """The newest released Wanted issues that Auto-Search would search for."""
    from comicarr.app.manga import volumes
    from comicarr.app.search import engine

    # A shorter SEARCH_TIER_CUTOFF keeps older issues out of Auto-Search, so they stay out here too.
    days = min(RECENT_RELEASE_DAYS, _config_int("SEARCH_TIER_CUTOFF", RECENT_RELEASE_DAYS))
    since = (today - datetime.timedelta(days=days)).isoformat()
    rows = engine._wanted_candidate_rows(issues, ["Wanted"], issues.c.ReleaseDate >= since)
    covered = volumes.covered_chapter_ids_for_series(row["ComicID"] for row in rows if row["SeriesIsManga"])
    found = []
    for row in sorted(rows, key=lambda row: (row["ReleaseDate"], str(row["IssueID"])), reverse=True):
        candidate = {
            "LegacyStatus": row["Status"],
            "AcquisitionIntent": row["AcquisitionIntent"],
            "SeriesStatus": row["SeriesStatus"],
            "SeriesComicID": row["SeriesComicID"],
        }
        dates = (row["ReleaseDate"], row["IssueDate"], row["DigitalDate"])
        if row["IssueID"] in covered:
            continue
        if engine.searchforissue_checker(row["IssueID"], *dates, {"candidate": candidate})["status"]:
            found.append(row)
            if len(found) == MOST_ISSUES:
                break
    return found


def _last_searches(issue_ids):
    """When a search of each issue, by anyone, last made progress."""
    item = acquisition_run_items.c
    rows = db.select_all(
        select(item.entity_id, func.max(item.updated_at).label("at"))
        .where(item.command_kind == "search", item.entity_type == "issue", item.entity_id.in_(issue_ids))
        .group_by(item.entity_id)
    )
    return {row["entity_id"]: datetime.datetime.fromisoformat(row["at"]) for row in rows}


def run():
    """The scheduler's "New Issue Search". Returns how many searches it queued."""
    from comicarr.app.search import engine
    from comicarr.app.search.commands import SearchCommand, waiting_searches

    ctx = runtime.current()
    if ctx.acquisition_workers_blocked or not _auto_search_is_on():
        return 0
    if ctx.config.ENABLE_RSS and False not in _covered_by_rss(ctx.config):
        return 0
    if not engine.search_providers_available(ctx.config):
        return 0
    today = datetime.date.today()
    rows = _newest_wanted(today)
    if not rows:
        return 0
    searched = _last_searches([row["IssueID"] for row in rows])
    waiting = waiting_searches()
    before = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=AGAIN_HOURS)
    again_since = (today - datetime.timedelta(days=AGAIN_DAYS - 1)).isoformat()
    commands = []
    for row in rows:
        last = searched.get(row["IssueID"])
        again = last is not None and last <= before and row["ReleaseDate"] >= again_since
        if ("issue", str(row["IssueID"])) in waiting or not (last is None or again):
            continue
        commands.append(
            SearchCommand.from_mapping(
                {
                    "issueid": row["IssueID"],
                    "comicid": row["ComicID"],
                    "comicname": row["ComicName"],
                    "issuenumber": row["Issue_Number"],
                    "queue_priority": NEW_ISSUE,
                }
            )
        )
    if not commands:
        return 0
    logger.info("[NEW-WANTED] Searching for %s new issue(s)" % len(commands))
    return len(commands) - engine._queue_run_commands(commands, str(uuid.uuid4()), JOB_ID)
