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
import json

from sqlalchemy import case, func, select, update

from comicarr.app.common import dates as common_dates
from comicarr.app.core import db, logger
from comicarr.app.core.tables import activity_events, ddl_info, failed, issues, nzblog, pipeline_journal
from comicarr.app.downloads import journal
from comicarr.app.downloads.failed import (
    FAIL_REASON_TORRENT_ERROR,
    FAIL_REASON_TORRENT_QUEUED,
    FAIL_REASON_TORRENT_STILL,
    _release_name_key,
)

STOPPED = "Stopped"
# It arrived, but it was not the issue or could not be read, and a person asked for another one.
REFUSED = "Refused"
# A pack that the download client gave up on, where no other row in ``failed`` says so.
FAILED_PACK = "Failed pack"
STOP_AUDIT_IDENTITY = "user:stopped-download"
# Anything else was changed by somebody since the grab, or is already in the library.
_REWANT_FROM_STATUSES = ("Snatched", "Reserved")
_LONGEST_REST = datetime.timedelta(days=7)
# Not a whole day, or a search at the same time every day would skip every other one.
_PACK_REST = datetime.timedelta(hours=20)
# It may have failed because the Usenet provider was down.
_FAILED_PACK_REST = datetime.timedelta(days=30)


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


def issues_of_release(release_id, provider, comicid, claimed=()):
    """Issue ids of a series that the download history has for one release, such as a pack.

    ``claimed`` are more of its issues, which may not be in the history yet.
    Leaves out an issue that another download is on its way for, also when that
    is another pack: the history keeps the row of an earlier release when an
    issue is grabbed elsewhere.
    """
    if release_id in (None, ""):
        return []
    logged = db.select_all(select(nzblog).where(nzblog.c.ID == str(release_id)))
    found = {row["IssueID"] for row in logged if _same_source(row["PROVIDER"], provider)}.union(claimed)
    # Not a join: MySQL refuses to compare columns of tables with different collations.
    of_series = db.select_all(
        select(issues.c.IssueID).where(issues.c.IssueID.in_(found), issues.c.ComicID == str(comicid))
    )
    elsewhere = _on_their_way_elsewhere({row["IssueID"] for row in of_series}, release_id, provider)
    return [row["IssueID"] for row in of_series if row["IssueID"] not in elsewhere]


def _on_their_way_elsewhere(issueids, release_id, provider):
    """Those of ``issueids`` that have an open grab, or that another release on its way holds as well."""
    row = pipeline_journal.c
    grabbed = {
        (grab["issueid"], grab["provider"])
        for grab in db.select_all(select(row.issueid, row.provider).where(row.stage.in_(journal.OPEN_STAGES)))
    }
    # A direct download gets its journal row when its turn comes. A post can be split into several, "7" into "7-1", "7-2".
    waiting = select(ddl_info.c.ID).where(ddl_info.c.status.in_(("Queued", "Downloading")))
    queued = {row["ID"].split("-")[0] for row in db.select_all(waiting)}
    if not grabbed and not queued:
        return set()
    others = [
        logged
        for logged in db.select_all(select(nzblog).where(nzblog.c.IssueID.in_(issueids), nzblog.c.ID.isnot(None)))
        if logged["ID"] != str(release_id) or not _same_source(logged["PROVIDER"], provider)
    ]
    # Only the issue that a pack was grabbed for has a journal row.
    coming = {
        (logged["ID"], logged["PROVIDER"])
        for logged in db.select_all(select(nzblog).where(nzblog.c.ID.in_({other["ID"] for other in others})))
        if logged["ID"] in queued
        or any(issueid == logged["IssueID"] and _same_source(source, logged["PROVIDER"]) for issueid, source in grabbed)
    }
    held = {other["IssueID"] for other in others if (other["ID"], other["PROVIDER"]) in coming}
    return held | (issueids & {issueid for issueid, _source in grabbed})


def logged_grab(issueid, provider):
    """The download history's row for the issue and the indexer, or None when it has none or several."""
    found = [
        grab
        for grab in db.select_all(select(nzblog).where(nzblog.c.IssueID.in_((issueid, "S" + issueid))))
        if _same_source(grab["PROVIDER"], provider)
    ]
    return found[0] if len(found) == 1 else None


def want_again(issueids):
    """Search again for issues that a pack was to bring. Returns how many.

    Only what is still Snatched: anything else has arrived or was changed by
    somebody meanwhile. A pack takes only Wanted issues along, but one that was
    grabbed before an update may have taken issues that nobody wants.
    """
    intent = issues.c.AcquisitionIntent
    status = case((intent == "skipped", "Skipped"), (intent == "ignored", "Ignored"), else_="Wanted")
    still_snatched = issues.c.IssueID.in_(list(issueids)) & (issues.c.Status == "Snatched")
    with db.get_engine().begin() as conn:
        return conn.execute(update(issues).where(still_snatched).values(Status=status)).rowcount


def pack_imported(release_id, provider, comicid):
    """Search again for what a direct download's pack names and did not hold, now that its import is over.

    An import takes an issue out of the download history, so what is left there
    did not arrive. The pack is remembered, or it would be downloaded for these
    issues again and again.
    """
    lacked = issues_of_release(release_id, provider, comicid)
    if not lacked:
        return
    # Not under an issue: the name can be the same for every direct download of the series, see was_stopped.
    db.upsert(
        "failed",
        {"Status": STOPPED, "ComicID": comicid, "DateFailed": common_dates.now()},
        {"ID": str(release_id), "Provider": str(provider), "NZBName": ""},
    )
    if wanted := want_again(lacked):
        logger.info("[PACK] Pack %s did not hold %s of its issues. They are Wanted again." % (release_id, wanted))


def pack_failed(issueid, provider):
    """Search again for the other issues of a pack that SABnzbd or NZBGet gave up on (#1977).

    ``issueid`` is the issue it was grabbed for. The caller decides about that
    one. The pack is remembered, or it would be taken for the others again.
    """
    if issueid in (None, "") or journal.is_synthetic_oneoff(issueid) or _same_source(provider, "DDL"):
        return
    issueid = str(issueid)
    logged = logged_grab(issueid, provider)
    issue = db.select_one(select(issues.c.ComicID).where(issues.c.IssueID == issueid))
    if not logged or not issue:
        return
    others = set(issues_of_release(logged["ID"], provider, issue["ComicID"])) - {issueid}
    if not others:
        return
    if not _pack_is_dead(logged["ID"], provider, logged["NZBName"]):
        db.upsert(
            "failed",
            {
                "Status": FAILED_PACK,
                "IssueID": issueid,
                "ComicID": issue["ComicID"],
                "DateFailed": common_dates.now(),
            },
            {"ID": str(logged["ID"]), "Provider": str(logged["PROVIDER"]), "NZBName": str(logged["NZBName"] or "")},
        )
    wanted = want_again(others)
    if not wanted:
        return
    logger.info("[PACK] Pack %s failed. %s more of its issues are Wanted again." % (logged["NZBName"], wanted))
    try:
        from comicarr.app.activity.producers import emit_grab_cancelled_series

        emit_grab_cancelled_series(issue["ComicID"], count=wanted)
    except Exception as e:
        logger.fdebug("[ACTIVITY] grab.cancelled @series emit skipped: %s" % type(e).__name__)


def _pack_is_dead(release_id, provider, name, issueid=None):
    """True when a download client gave up on this pack, unless it was grabbed for ``issueid``."""
    from comicarr.app.downloads import next_release

    dead = ("Failed", FAILED_PACK, next_release.DEAD, next_release.SUSPECT, next_release.DEAD_TWICE)
    since = (datetime.datetime.now() - _FAILED_PACK_REST).strftime("%Y-%m-%d %H:%M:%S")
    return any(
        _same_source(row["Provider"], provider)
        and row["NZBName"] == name
        and row["IssueID"] != issueid
        and (row["Status"] != FAILED_PACK or str(row["DateFailed"]) >= since)
        for row in db.select_all(select(failed).where(failed.c.ID == str(release_id), failed.c.Status.in_(dead)))
    )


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
    name = row.get("nzbname") or payload.get("nzbname")
    if row.get("downloader_type") == "ddl" and (payload.get("ddl_id") or payload.get("id")):
        # Reserved for as long as it downloads. The post's id is known all the time.
        release_id = str(payload.get("ddl_id") or payload["id"])
    else:
        if row.get("stage") != journal.RESERVED:
            # Until it is accepted, the history still has the grab before this one.
            logged = logged_grab(issueid, provider)
        release_id = (logged or {}).get("ID")
        name = name or (logged or {}).get("NZBName")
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


def pack_rests(issueid, provider, release_id, name, numbers):
    """True when a pack should not be taken for any of its issues, because they are Wanted again after it.

    Not again when somebody stopped it or it did not hold all it names, unless
    it is another pack now: a post can get more issues. Not either when a
    Usenet client gave up on it. A direct download that failed rests for a day,
    and longer when it keeps failing. A failure does not count for the issue the
    pack was grabbed for: that one is under Needs you, where Retry may take the
    pack again.
    """
    if release_id in (None, "") or journal.is_synthetic_oneoff(issueid):
        return False
    direct = _same_source(provider, "DDL")
    if direct:
        # Its name is made from the issue that is searched for, so it says nothing about the pack.
        post = db.select_one(select(ddl_info.c.packinfo).where(ddl_info.c.ID == str(release_id)))
        if post and post["packinfo"] and json.loads(post["packinfo"]).get("pack_numbers") != numbers:
            return False
    known = select(failed).where(failed.c.ID == str(release_id), failed.c.Status == STOPPED)
    for row in db.select_all(known):
        if _same_source(row["Provider"], provider) and (direct or row["NZBName"] == name):
            return True
    if not direct:
        return _pack_is_dead(release_id, provider, name, str(issueid))
    key = journal.release_key(issueid, "DDL", discriminant=release_id)
    of_any_issue = activity_events.c.release_key.endswith(key.removeprefix(str(issueid)), autoescape=True)
    first_time = _failed_first_and_last(activity_events.c.release_key == key) is None
    return _rests(of_any_issue, at_least=_PACK_REST if first_time else datetime.timedelta(0))


def refuse_release(row):
    """Remember that the download of an entry under Needs you did not fit, for ``was_refused``."""
    # An import that failed has an entry of its own. The release is on the grab's.
    grab = journal.read_one(str(row["release_key"]).split("|import:", 1)[0]) or row
    payload = journal.load_payload(grab["payload_json"]) or {}
    issueid = str(row["issueid"] or payload.get("issueid") or "")
    if not issueid:
        return
    provider = payload.get("provider") or grab["provider"]
    logged = logged_grab(issueid, provider) or {}
    release_id = (payload.get("download_info") or {}).get("id") or logged.get("ID")
    name = grab["nzbname"] or payload.get("nzbname") or logged.get("NZBName")
    if not (name or release_id):
        return
    db.upsert(
        "failed",
        {
            "Status": REFUSED,
            "ComicName": payload.get("comicname"),
            "Issue_Number": payload.get("issuenumber"),
            "IssueID": issueid,
            "ComicID": payload.get("comicid"),
            "DateFailed": common_dates.now(),
        },
        {"ID": str(release_id or ""), "Provider": str(provider or ""), "NZBName": str(name or "")},
    )


def was_refused(issueid, provider, release_id, name):
    """True when a person asked for another release than this one, because its file did not fit the issue.

    ``name`` is None when it says nothing about the release. Otherwise it counts at every indexer.
    """
    if issueid in (None, ""):
        return False
    key = _release_name_key(name)
    return any(
        (key and _release_name_key(row["NZBName"]) == key)
        or (row["ID"] and row["ID"] == str(release_id) and _same_source(row["Provider"], provider))
        for row in db.select_all(select(failed).where(failed.c.IssueID == str(issueid), failed.c.Status == REFUSED))
    )


def torrent_does_not_go_on(release_key, name):
    """True when the issue's last torrent from this indexer is still in the client, stuck, queued or with an error.

    The client would refuse to add it again, so Retry under Needs you takes another release.
    After a week it is tried again: there may be no other, and it may be gone from the client.
    """
    row = journal.read_one(release_key)
    since = (datetime.datetime.now() - _LONGEST_REST).strftime("%Y-%m-%d %H:%M:%S")
    return bool(
        row
        and row["stage"] == journal.FAILED
        and row["fail_reason"] in (FAIL_REASON_TORRENT_ERROR, FAIL_REASON_TORRENT_STILL, FAIL_REASON_TORRENT_QUEUED)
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
    return _rests(
        event.subject_id == str(issueid),
        event.release_key == journal.release_key(issueid, "DDL", discriminant=release_id),
    )


def _failed_first_and_last(*which):
    """When downloads that ``which`` picks failed, or None when none did."""
    event = activity_events.c
    found = db.select_one(
        select(func.min(event.created_at).label("first"), func.max(event.created_at).label("last")).where(
            *which, event.activity == "download", event.status == "failed"
        )
    )
    return found if found and found["last"] else None


def _rests(*which, at_least=datetime.timedelta(0)):
    """Whether the downloads that failed rest: half as long again as they have been failing, a week at most."""
    found = _failed_first_and_last(*which)
    if not found:
        return False
    first, last = (
        common_dates.normalize_utc_datetime(datetime.datetime.fromisoformat(found[name])) for name in ("first", "last")
    )
    since = datetime.datetime.now(datetime.timezone.utc) - last
    return datetime.timedelta(0) <= since < max(at_least, min(1.5 * (last - first), _LONGEST_REST))
