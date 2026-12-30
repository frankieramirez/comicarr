#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Fetch another release when a Usenet download fails, and ask a person after three (ADR-0001).

Every route that closes a failed download with failed-download handling off
comes through ``close_failed_download``: the folder watch, the completed
download monitors, the SABnzbd sweep and startup recovery.

A release that the client gave up on is put aside for its issue, as a row in
``failed`` with the Status ``DEAD``. Automatic searches pass over it, at every
indexer. Those rows are also the count, so it survives a restart and needs no
storage of its own. It starts again when a person starts a search for the
issue, and after ``COUNTED_FOR``.
"""

from __future__ import annotations

import datetime

from sqlalchemy import func, select

from comicarr.app.common import dates as common_dates
from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import acquisition_run_items, acquisition_runs, failed, pipeline_journal, snatched
from comicarr.app.downloads import failed as failed_mod
from comicarr.app.downloads import grabs, journal

DEAD = "Dead"
MOST_RELEASES = 3
COUNTED_FOR = datetime.timedelta(days=30)
# This many failures within ``_OUTAGE_WINDOW``, and nothing arrived in between: the releases are not to blame.
_OUTAGE_FAILURES = 5
_OUTAGE_WINDOW = datetime.timedelta(hours=24)
_USENET = ("sabnzbd", "nzbget")
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def is_on():
    """Whoever turned failed-download handling on keeps what that does."""
    config = runtime.current().config
    return bool(getattr(config, "RETRY_FAILED_DOWNLOADS", False)) and not config.FAILED_DOWNLOAD_HANDLING


def close_failed_download(release_key, *, client_gave_up=False, **fields):
    """Close a failed download, search again or leave it to a person. Returns the reason that was recorded.

    ``client_gave_up`` says that the download itself failed. Without it the
    fault may be a script, a path or a damaged file, and a person is told.
    """
    reason, issue = failed_mod.FAIL_REASON_NO_AUTO_HANDLING, None
    if is_on():
        try:
            reason, issue = _decide(release_key, client_gave_up)
        except Exception as e:
            logger.error("[NEXT-RELEASE] %s is left to a person: %s: %s" % (release_key, type(e).__name__, e))
    if issue:
        fields["issueid"] = issue["issueid"]
    won = failed_mod.terminalize_failed_download(
        release_key,
        reason,
        # Settled: the pass at startup must not make the issue Wanted again later on.
        status=failed_mod.STATUS_RETRIED if issue else None,
        **fields,
    )
    if won and issue:
        _search_again(issue)
    return reason


def _decide(release_key, client_gave_up):
    """``(fail reason, issue to search again or None)``."""
    ask = failed_mod.FAIL_REASON_NO_AUTO_HANDLING, None
    row = journal.read_one(release_key)
    if not row or journal.is_terminal(row["stage"]):
        return ask
    payload = journal.load_payload(row["payload_json"]) or {}
    route = str(payload.get("route") or row["downloader_type"] or "").lower()
    issue_id = payload.get("issueid") or row["issueid"]
    # NZBGet names a cause only when it gave up itself. The journal keeps it for post-processing.
    if (
        not (client_gave_up or payload.get("fail_cause"))
        or route not in _USENET
        or journal.is_synthetic_oneoff(issue_id)
    ):
        return ask
    if _nothing_arrives():
        logger.warn(
            "[NEXT-RELEASE] The last %s Usenet downloads all failed, so Comicarr does not search again for %s. "
            "Check the download client and its Usenet provider." % (_OUTAGE_FAILURES, release_key)
        )
        return ask
    issue_id = str(issue_id)
    provider = payload.get("provider") or row["provider"]
    logged = grabs.logged_grab(issue_id, provider) or {}
    name = row["nzbname"] or payload.get("nzbname") or logged.get("NZBName")
    if not name:
        return ask
    db.upsert(
        "failed",
        {
            "Status": DEAD,
            "ComicName": payload.get("comicname"),
            "Issue_Number": payload.get("issuenumber"),
            "IssueID": issue_id,
            "ComicID": payload.get("comicid"),
            "DateFailed": common_dates.now(),
        },
        {"ID": str(logged.get("ID") or ""), "Provider": str(provider or ""), "NZBName": str(name)},
    )
    if payload.get("picked"):
        # A person chose this release, so a person hears of it.
        return ask
    issue = _issue_to_search(issue_id)
    if issue is None or set(grabs.issues_of_release(logged.get("ID"), provider, issue["comicid"])) - {issue_id}:
        return ask
    if _releases_failed(issue_id) >= MOST_RELEASES:
        return failed_mod.FAIL_REASON_SEVERAL_RELEASES, None
    return failed_mod.FAIL_REASON_NEXT_RELEASE, issue


def _nothing_arrives():
    """True while a bad Usenet provider or a full disk fails every download: another release would fail too."""
    dates = db.select_all(
        select(failed.c.DateFailed)
        .where(failed.c.Status == DEAD, failed.c.DateFailed > _ago(_OUTAGE_WINDOW))
        .order_by(failed.c.DateFailed.desc())
        .limit(_OUTAGE_FAILURES)
    )
    if len(dates) < _OUTAGE_FAILURES:
        return False
    # The history does not say how a file arrived, the journal does.
    row = pipeline_journal.c
    usenet = select(row.issueid).where(
        row.downloader_type.in_(_USENET),
        row.stage != journal.FAILED,
        row.updated_date > _ago(3 * _OUTAGE_WINDOW),
    )
    arrived = select(snatched.c.IssueID).where(
        snatched.c.Status.in_(("Downloaded", "Post-Processed")), snatched.c.DateAdded > dates[-1]["DateFailed"]
    )
    return {str(grab["issueid"]) for grab in db.select_all(usenet)}.isdisjoint(
        str(file["IssueID"]) for file in db.select_all(arrived)
    )


def _issue_to_search(issue_id):
    """The search command for an issue that Auto-Search would search for if it were Wanted, or None."""
    from comicarr.app.search.commands import evaluate_search_candidate
    from comicarr.app.search.new_wanted import _auto_search_is_on
    from comicarr.app.series import queries as series_queries

    issue, is_annual = failed_mod._library_row(issue_id)
    if issue is None or (is_annual and not runtime.current().config.ANNUALS_ON) or not _auto_search_is_on():
        return None
    entity_type = "annual" if is_annual else "issue"
    state = series_queries.get_search_candidate_state(issue_id, entity_type)
    if state is None or state["LegacyStatus"] not in ("Snatched", "Reserved"):
        return None
    allowed = evaluate_search_candidate(
        {**state, "LegacyStatus": "Wanted"},
        release_date=issue["ReleaseDate"],
        digital_date=issue["DigitalDate"],
        issue_date=issue["IssueDate"],
    )
    if not allowed["status"]:
        return None
    return {
        "issueid": issue_id,
        "comicid": issue["ComicID"],
        "comicname": issue["ComicName"],
        "seriesyear": issue["ComicYear"],
        "issuenumber": issue["Issue_Number"],
        "entity_type": entity_type,
    }


def _releases_failed(issue_id):
    """How many different releases of the issue failed since a person last started a search for it."""
    from comicarr.app.search.commands import _ONE_ISSUE_TRIGGERS

    since = _ago(COUNTED_FOR)
    item, run = acquisition_run_items.c, acquisition_runs.c
    asked = db.select_one(
        select(func.max(run.created_at).label("at"))
        .select_from(acquisition_run_items.join(acquisition_runs, run.run_id == item.run_id))
        .where(item.command_kind == "search", item.entity_id == issue_id, run.trigger.in_(_ONE_ISSUE_TRIGGERS))
    )
    if asked and asked["at"]:
        # The ledger is in UTC, ``failed`` in local time.
        since = max(since, datetime.datetime.fromisoformat(asked["at"]).astimezone().strftime(_DATE_FORMAT))
    dead = select(failed.c.NZBName).where(
        failed.c.IssueID == issue_id, failed.c.Status == DEAD, failed.c.DateFailed >= since
    )
    return len({failed_mod._release_name_key(row["NZBName"]) for row in db.select_all(dead)})


def _ago(time):
    return (datetime.datetime.now() - time).strftime(_DATE_FORMAT)


def _search_again(issue):
    """Queue an ordinary automatic search: behind a person's, and held back by a provider's rate limit."""
    from comicarr.app.search.commands import enqueue_search_command
    from comicarr.app.series import queries as series_queries

    try:
        state = series_queries.get_search_candidate_state(issue["issueid"], issue["entity_type"])
        if not state or state["LegacyStatus"] != "Wanted":
            # Another grab of it is on its way.
            return
        enqueue_search_command(issue, trigger="failed_next_release", scope_type=issue["entity_type"])
    except Exception as e:
        # It is Wanted, so the next Auto-Search looks for it.
        logger.error("[NEXT-RELEASE] No search was queued for %s: %s" % (issue["issueid"], type(e).__name__))


def is_put_aside(issue_id, provider, release_id, name):
    """True when a download client gave up on this release of the issue, whichever indexer it came from."""
    if issue_id in (None, "") or not is_on():
        return False
    dead = select(failed).where(failed.c.IssueID == str(issue_id), failed.c.Status == DEAD)
    key = failed_mod._release_name_key(name)
    return any(
        (key and failed_mod._release_name_key(row["NZBName"]) == key)
        or (row["ID"] and row["ID"] == str(release_id) and grabs._same_source(row["Provider"], provider))
        for row in db.select_all(dead)
    )
