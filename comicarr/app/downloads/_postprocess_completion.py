#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Private post-processing completion and recovery facts.

This module deliberately owns the terminal write: deleting the legacy
``nzblog`` anchor and advancing the pipeline journal must commit together.
"""

from sqlalchemy import and_, delete, or_, select

from comicarr.app.acquisition.evidence import has_verified_library_file
from comicarr.app.core import db, logger
from comicarr.app.core.tables import annuals, comics, issues, nzblog, pipeline_journal, storyarcs
from comicarr.app.downloads import journal
from comicarr.app.downloads.failed import (
    FAIL_REASON_NO_AUTO_HANDLING,
    FAIL_REASON_NO_OTHER_RELEASE,
    FAIL_REASON_SEVERAL_RELEASES,
    FAIL_REASONS_TORRENT,
)
from comicarr.app.downloads.postprocess_pipeline import (
    PostProcessContext,
    PostProcessJournalStage,
    PostProcessTransitionResult,
)
from comicarr.app.series.location import retained_locations

_JOURNAL_STAGE = PostProcessJournalStage()
_UNSCOPED = object()
_SETTLED_BY_ARRIVAL = (
    FAIL_REASON_NO_AUTO_HANDLING,
    FAIL_REASON_SEVERAL_RELEASES,
    FAIL_REASON_NO_OTHER_RELEASE,
    *FAIL_REASONS_TORRENT,
)


def _is_story_arc_obligation(issue_id):
    if issue_id is None:
        return None
    try:
        row = db.select_one(select(storyarcs.c.IssueArcID).where(storyarcs.c.IssueArcID == str(issue_id)))
    except Exception as e:
        logger.warn("[POSTPROCESS] story-arc discriminator lookup failed for %s: %s" % (issue_id, e))
        return None
    return row is not None


def complete(
    context: PostProcessContext,
    *,
    issue_id=None,
    issue_arc_id=None,
    anchor_ids=(),
    arc_scope=_UNSCOPED,
    database=None,
    close=True,
    download_kept=None,
):
    """Atomically delete completion anchors and write ``post_processed``.

    Returns the transition result; ``recorded`` is true only for the call that
    completed the release, which is what gates the completion notification.

    ``anchor_ids`` and ``arc_scope`` preserve the caller's exact legacy
    predicates while keeping transaction ownership here. Any journal failure
    propagates and rolls back the anchor deletion.

    ``close=False`` only deletes the anchors: the release holds more files, and
    the one it was grabbed for is still to come. ``download_kept`` is the path
    of a download that could not be removed, for Activity to say so.
    """
    store = database or db
    narrated = []
    with store.get_engine().begin() as conn:
        for anchor_id in anchor_ids:
            predicate = nzblog.c.IssueID == str(anchor_id)
            if arc_scope is not _UNSCOPED:
                predicate = and_(predicate, nzblog.c.SARC == arc_scope)
            conn.execute(delete(nzblog).where(predicate))
        _settle_failed_downloads(conn, {str(placed) for placed in (issue_id, *anchor_ids) if placed})
        if not close:
            return PostProcessTransitionResult(context.canonical_release_key, journal.POST_PROCESSED, False)
        result = _JOURNAL_STAGE.transition(
            context,
            journal.POST_PROCESSED,
            issue_id=issue_id,
            issue_arc_id=issue_arc_id,
            placing={"download_kept": download_kept} if download_kept else None,
            conn=conn,
            activity_sink=narrated,
        )
    journal.publish_committed(narrated)
    return result


def _settle_failed_downloads(conn, issue_ids):
    """Take a failed download out of Needs you when its issue has arrived after all.

    Somebody can retry it in the download client, which gives it a new id, and
    the Folder Monitor then imports the file without knowing which grab it was.
    """
    row = pipeline_journal.c
    failed = select(row.release_key).where(
        row.issueid.in_(issue_ids),
        row.stage == journal.FAILED,
        or_(*map(row.fail_reason.startswith, _SETTLED_BY_ARRIVAL)),
    )
    for release_key in conn.execute(failed).scalars().all():
        journal.stamp_resolution(release_key, journal.STATUS_IMPORTED, conn=conn)


def delete_anchor(conn, row, payload):
    """Delete one obligation's ``nzblog`` anchor on an already-open connection.

    Every close path deletes the same anchor, so the story-arc ("S"-prefixed
    IssueID) and nzbname disambiguation lives here once rather than being
    restated by each caller. A surviving anchor is what lets a later pass
    reconstruct a phantom obligation for work that is already finished.
    """
    issue_id = row.get("issueid")
    provider = row.get("provider")
    story_arc = None
    if isinstance(payload, dict) and "mode" in payload:
        story_arc = payload.get("mode") == "story_arc"
    if story_arc is None:
        story_arc = _is_story_arc_obligation(issue_id)

    nzb_name = None
    if isinstance(payload, dict):
        nzb_name = payload.get("nzbname") or payload.get("nzb_name")
    if story_arc is False:
        predicate = nzblog.c.IssueID == str(issue_id)
    elif story_arc is True:
        predicate = or_(
            nzblog.c.IssueID == str(issue_id),
            nzblog.c.IssueID == "S" + str(issue_id),
        )
    elif nzb_name:
        predicate = and_(
            or_(
                nzblog.c.IssueID == str(issue_id),
                nzblog.c.IssueID == "S" + str(issue_id),
            ),
            nzblog.c.NZBName == nzb_name,
        )
    else:
        predicate = nzblog.c.IssueID == str(issue_id)
    stmt = delete(nzblog).where(predicate)
    if provider:
        stmt = stmt.where(nzblog.c.PROVIDER == provider)
    conn.execute(stmt)


def finish_obligation(rkey, row, payload):
    """Finish a physically moved obligation without re-importing it."""
    narrated = []
    with db.get_engine().begin() as conn:
        delete_anchor(conn, row, payload)
        journal.record_transition(
            rkey,
            journal.POST_PROCESSED,
            payload=payload,
            conn=conn,
            _activity_sink=narrated,
            issueid=row.get("issueid"),
            provider=row.get("provider"),
        )
    journal.publish_committed(narrated)


def obligation_already_fulfilled(row, *, include_retained=False):
    """Return true only for verified destination placement evidence.

    ``include_retained`` also counts a file in a folder the series kept when it was moved.
    """
    issue_id = row.get("issueid")
    if not issue_id:
        return False
    try:
        issue = None
        # An annual has its row in a table of its own.
        for table in (issues, annuals):
            issue = issue or db.select_one(
                select(table.c.Status, table.c.Location, table.c.ComicID).where(table.c.IssueID == str(issue_id))
            )
    except Exception as e:
        logger.warn("[POSTPROCESS] fulfillment lookup failed for issue %s: %s" % (issue_id, e))
        return False
    if not issue or issue.get("Status") != "Downloaded":
        return False
    try:
        series = db.select_one(
            select(comics.c.ComicLocation, comics.c.RetainedLocations).where(
                comics.c.ComicID == str(issue.get("ComicID"))
            )
        )
    except Exception as e:
        logger.warn("[POSTPROCESS] fulfillment series lookup failed for issue %s: %s" % (issue_id, e))
        return False
    if not series:
        return False
    retained = retained_locations(series) if include_retained else ()
    return has_verified_library_file(series.get("ComicLocation"), issue.get("Location"), retained)
