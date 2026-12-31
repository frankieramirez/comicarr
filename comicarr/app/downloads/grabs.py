#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""What the download history says about a grab, and what stopping one does to its issues."""

from __future__ import annotations

import datetime

from sqlalchemy import func, select

from comicarr.app.common import dates as common_dates
from comicarr.app.core import db
from comicarr.app.core.tables import activity_events, failed, issues, nzblog, pipeline_journal
from comicarr.app.downloads import journal
from comicarr.app.downloads.failed import FAIL_REASON_TORRENT_ERROR, FAIL_REASON_TORRENT_STILL

STOPPED = "Stopped"
STOP_AUDIT_IDENTITY = "user:stopped-download"
# Anything else was changed by somebody since the grab, or is already in the library.
_REWANT_FROM_STATUSES = ("Snatched", "Reserved")
_LONGEST_REST = datetime.timedelta(days=7)


def _same_source(one, other):
    """Whether two labels name one indexer. The journal calls every direct download "DDL"."""
    one, other = journal.normalize_provider(one), journal.normalize_provider(other)
    return one == other or (one.startswith("ddl") and other.startswith("ddl"))


def has_open_grab(issueid, conn=None):
    """True when a download for the issue is still on its way."""
    stmt = (
        select(pipeline_journal.c.release_key)
        .where(pipeline_journal.c.issueid == str(issueid), pipeline_journal.c.stage.in_(journal.OPEN_STAGES))
        .limit(1)
    )
    if conn is not None:
        return conn.execute(stmt).first() is not None
    return db.select_one(stmt) is not None


def issues_of_release(release_id, provider, comicid):
    """Issue ids of a series that the download history has for one release, such as a pack.

    Leaves out an issue that another download is on its way for: the history
    keeps the row of an earlier release when an issue is grabbed elsewhere.
    """
    if release_id in (None, ""):
        return []
    logged = db.select_all(select(nzblog).where(nzblog.c.ID == str(release_id)))
    found = [row["IssueID"] for row in logged if _same_source(row["PROVIDER"], provider)]
    # Not a join: MySQL refuses to compare columns of tables with different collations.
    of_series = db.select_all(
        select(issues.c.IssueID).where(issues.c.IssueID.in_(found), issues.c.ComicID == str(comicid))
    )
    return [row["IssueID"] for row in of_series if not has_open_grab(row["IssueID"])]


def logged_grab(issueid, provider):
    """The download history's row for the issue and the indexer, or None when it has none or several."""
    found = [
        grab
        for grab in db.select_all(select(nzblog).where(nzblog.c.IssueID.in_((issueid, "S" + issueid))))
        if _same_source(grab["PROVIDER"], provider)
    ]
    return found[0] if len(found) == 1 else None


def release_stopped(row, payload):
    """Let the issues of a stopped download be searched for again (#1899).

    The issue goes back to Wanted, and the release is remembered so that the
    next automatic search does not take the same one again.
    """
    from comicarr.app.downloads.service import reverse_the_pack_snatch
    from comicarr.app.series import queries as series_queries

    issueid = row.get("issueid") or payload.get("issueid")
    if issueid in (None, "") or journal.is_synthetic_oneoff(issueid):
        return
    issueid = str(issueid)
    provider = payload.get("provider") or row.get("provider")
    comicid = payload.get("comicid")
    logged = None
    if row.get("stage") != journal.RESERVED:
        # Until it is accepted, the history still has the grab before this one.
        logged = logged_grab(issueid, provider)
    release_id = (logged or {}).get("ID")
    name = row.get("nzbname") or payload.get("nzbname") or (logged or {}).get("NZBName")
    if name or release_id:
        db.upsert(
            "failed",
            {
                "Status": STOPPED,
                "ComicName": payload.get("comicname") or payload.get("series"),
                "Issue_Number": payload.get("issuenumber"),
                "IssueID": issueid,
                "ComicID": comicid,
                "DateFailed": common_dates.now(),
            },
            {"ID": str(release_id or ""), "Provider": str(provider or ""), "NZBName": str(name or "")},
        )
    if has_open_grab(issueid):
        return
    series_queries.update_obligation_intent(
        issueid,
        STOP_AUDIT_IDENTITY,
        intent="wanted",
        entity_type=series_queries.normalize_obligation_entity_type(payload.get("mode")),
        only_from_status=_REWANT_FROM_STATUSES,
    )
    others = set(issues_of_release(release_id, provider, comicid)) - {issueid}
    if others:
        # A pack: the rest is treated as when a pack fails.
        reverse_the_pack_snatch(release_id, comicid, provider=provider)


def release_waiting(row):
    """Drop a direct download that still waits and want its issues again. False when it has to wait on.

    Unlike after Stop, the release is not remembered: it may be taken again once
    direct downloads are on. A download without an issue in the library waits on,
    and so does one whose issue has another download on its way.
    """
    from comicarr.app.downloads.queries import delete_queued_ddl
    from comicarr.app.downloads.recovery import cut_off_release_key
    from comicarr.app.downloads.service import reverse_the_pack_snatch
    from comicarr.app.series import queries as series_queries

    issueid = row.get("issueid")
    if journal.is_synthetic_oneoff(issueid) or series_queries.resolve_obligation_target(issueid) is None:
        return False
    if cut_off := cut_off_release_key(row):
        journal.record_transition(cut_off, journal.CANCELLED, issueid=issueid, provider="DDL", downloader_type="ddl")
    if has_open_grab(issueid):
        return False
    # A post can be split into several downloads, "7" into "7-1" and "7-2".
    release_id = row["ID"].split("-")[0] if row.get("site") == "DDL(GetComics)" else row["ID"]
    series_queries.update_obligation_intent(
        issueid, "user:direct-downloads-off", intent="wanted", only_from_status=_REWANT_FROM_STATUSES
    )
    if set(issues_of_release(release_id, "DDL", row.get("comicid"))) - {str(issueid)}:
        reverse_the_pack_snatch(release_id, row.get("comicid"))
    delete_queued_ddl(row["ID"], release_id)
    return True


def was_stopped(issueid, provider, release_id, name):
    """True when somebody pressed Stop on this release of the issue."""
    if issueid in (None, ""):
        return False
    stmt = select(failed).where(failed.c.IssueID == str(issueid), failed.c.Status == STOPPED)
    return any(
        _same_source(row["Provider"], provider)
        and ((row["ID"] and row["ID"] == str(release_id)) or (row["NZBName"] and row["NZBName"] == name))
        for row in db.select_all(stmt)
    )


def torrent_does_not_go_on(release_key, name):
    """True when the issue's last torrent from this indexer is still in the client, stuck or with an error.

    The client would refuse to add it again, so Retry under Needs you takes another release.
    After a week it is tried again: there may be no other, and it may be gone from the client.
    """
    row = journal.read_one(release_key)
    since = (datetime.datetime.now() - _LONGEST_REST).strftime("%Y-%m-%d %H:%M:%S")
    return bool(
        row
        and row["stage"] == journal.FAILED
        and row["fail_reason"] in (FAIL_REASON_TORRENT_ERROR, FAIL_REASON_TORRENT_STILL)
        and row["nzbname"] == name
        and str(row["updated_date"]) >= since
    )


def direct_download_rests(issueid, release_id):
    """True when a direct download that failed more than once should not be tried again yet.

    It rests for half as long again as it has been failing, a week at most. One
    failure never holds it back, and a post that was repaired is found again.
    """
    if journal.is_synthetic_oneoff(issueid):
        return False
    event = activity_events.c
    found = db.select_one(
        select(func.min(event.created_at).label("first"), func.max(event.created_at).label("last")).where(
            event.subject_id == str(issueid),
            event.release_key == journal.release_key(issueid, "DDL", discriminant=release_id),
            event.activity == "download",
            event.status == "failed",
        )
    )
    if not found or not found["last"]:
        return False
    first, last = (
        common_dates.normalize_utc_datetime(datetime.datetime.fromisoformat(found[name])) for name in ("first", "last")
    )
    since = datetime.datetime.now(datetime.timezone.utc) - last
    return datetime.timedelta(0) <= since < min(1.5 * (last - first), _LONGEST_REST)
