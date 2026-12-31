#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""
Story Arcs domain queries — storyarcs, readlist, weekly, upcoming tables.

Uses SQLAlchemy Core via the existing db module.
"""

from sqlalchemy import Integer, and_, case, cast, delete, func, literal_column, or_, select, update

from comicarr.app.core import db
from comicarr.app.core.tables import DATED_ISSUES
from comicarr.app.core.tables import annuals as t_annuals
from comicarr.app.core.tables import comics as t_comics
from comicarr.app.core.tables import issues as t_issues
from comicarr.app.core.tables import readlist as t_readlist
from comicarr.app.core.tables import storyarcs as t_storyarcs
from comicarr.app.core.tables import weekly as t_weekly


def _not_deleted():
    """Rows not removed from their arc. Mylar3 imports and new arcs leave Manual NULL,
    and a bare ``Manual != 'deleted'`` drops NULL rows in SQL (#1514)."""
    return func.coalesce(t_storyarcs.c.Manual, "") != "deleted"


def _year_expr():
    """Reusable expression: extract 4-digit year from IssueDate, cast to int."""
    return case(
        (
            (t_storyarcs.c.IssueDate.isnot(None)) & (t_storyarcs.c.IssueDate != "0000-00-00"),
            cast(func.substr(t_storyarcs.c.IssueDate, 1, 4), Integer),
        ),
    )


def _status():
    """The status of an arc row. A row that was just added has none, and NULL passes no ``NOT IN``."""
    return func.coalesce(t_storyarcs.c.Status, "")


def _in_library():
    """The status of the same issue in the library, or NULL."""
    issue = select(t_issues.c.Status).where(t_issues.c.IssueID == t_storyarcs.c.IssueID)
    annual = select(t_annuals.c.Status).where(
        t_annuals.c.IssueID == t_storyarcs.c.IssueID, or_(t_annuals.c.Deleted.is_(None), t_annuals.c.Deleted != 1)
    )
    return func.coalesce(*[stmt.correlate(t_storyarcs).limit(1).scalar_subquery() for stmt in (issue, annual)])


def _library_has_it(*statuses):
    return func.coalesce(_in_library(), "").in_(statuses or ("Downloaded", "Archived", "Snatched"))


def _owned():
    """An arc row whose file is there: by its own status, or by the library unless the row was skipped."""
    has_file = func.coalesce(t_storyarcs.c.Location, "").notin_(["", "None"])
    return or_(
        _status().in_(["Downloaded", "Archived"]),
        and_(_status() == "Read", has_file),
        and_(_status() != "Skipped", _library_has_it("Downloaded", "Archived")),
    )


def _arc_stats_columns():
    """Reusable aggregate columns for arc summary queries."""
    return [
        t_storyarcs.c.StoryArcID,
        func.max(t_storyarcs.c.StoryArc).label("StoryArc"),
        func.max(t_storyarcs.c.CV_ArcID).label("CV_ArcID"),
        func.max(t_storyarcs.c.Publisher).label("Publisher"),
        func.max(t_storyarcs.c.ArcImage).label("ArcImage"),
        func.count().label("Total"),
        func.sum(
            case(
                (_owned(), 1),
                else_=0,
            )
        ).label("Have"),
        func.min(_year_expr()).label("min_year"),
        func.max(_year_expr()).label("max_year"),
    ]


def list_arcs(custom_only=False):
    """List all story arcs with aggregated stats."""
    stmt = (
        select(*_arc_stats_columns())
        .where(t_storyarcs.c.ComicName.isnot(None))
        .where(_not_deleted())
        .group_by(t_storyarcs.c.StoryArcID)
        .order_by(func.max(t_storyarcs.c.StoryArc), t_storyarcs.c.StoryArcID)
    )
    if custom_only:
        stmt = stmt.where(t_storyarcs.c.StoryArcID.like("C%"))

    return db.select_all_at_once(stmt)


def get_arc_stats(arc_id):
    """Get aggregate stats for a single arc."""
    stmt = (
        select(*_arc_stats_columns())
        .where(t_storyarcs.c.StoryArcID == arc_id)
        .where(_not_deleted())
        .group_by(t_storyarcs.c.StoryArcID)
    )
    return db.select_one(stmt)


def _shown_status():
    """The library's status for a row that has none, and for one the library has or is getting."""
    return case(
        (_status() == "", func.coalesce(_in_library(), "Skipped")),
        (and_(_status().notin_(["Read", "Skipped"]), _library_has_it()), _in_library()),
        else_=t_storyarcs.c.Status,
    )


def get_arc_issues(arc_id):
    """Get all issues for an arc in reading order (excluding soft-deleted)."""
    stmt = (
        select(
            t_storyarcs.c.IssueArcID,
            t_storyarcs.c.ReadingOrder,
            t_storyarcs.c.ComicID,
            t_storyarcs.c.ComicName,
            t_storyarcs.c.IssueNumber,
            t_storyarcs.c.IssueID,
            _shown_status().label("Status"),
            t_storyarcs.c.IssueDate,
            t_storyarcs.c.IssueName,
            t_storyarcs.c.IssuePublisher,
            t_storyarcs.c.Location,
        )
        .where(t_storyarcs.c.StoryArcID == arc_id)
        .where(_not_deleted())
        .order_by(t_storyarcs.c.ReadingOrder)
    )
    return db.select_all(stmt)


def get_arc_for_refresh(arc_id):
    """Get minimal arc info needed to trigger a refresh."""
    return db.raw_select_one(
        "SELECT CV_ArcID, StoryArc, StoryArcID FROM storyarcs WHERE StoryArcID=? LIMIT 1",
        [arc_id],
    )


def get_arc_id_by_comicvine_id(cv_arc_id):
    """Return the StoryArcID tracking this ComicVine arc, or None."""
    row = db.raw_select_one("SELECT StoryArcID FROM storyarcs WHERE CV_ArcID=? LIMIT 1", [cv_arc_id])
    return row["StoryArcID"] if row else None


def _update_one(stmt):
    """Run an UPDATE/DELETE and report whether exactly one row matched."""
    with db.get_engine().begin() as conn:
        return conn.execute(stmt).rowcount == 1


def set_issue_status(issue_arc_id, status):
    """Update status of a single arc issue. Returns False when no row exists."""
    stmt = update(t_storyarcs).where(t_storyarcs.c.IssueArcID == str(issue_arc_id)).values(Status=status)
    return _update_one(stmt)


def set_issue_unread(issue_arc_id):
    """Take "Read" off an arc issue: Downloaded when its file is there, else Wanted. False when no row exists."""
    row = t_storyarcs.c.IssueArcID == str(issue_arc_id)
    owned = db.select_one(select(t_storyarcs.c.IssueArcID).where(row, _owned())) is not None
    return set_issue_status(issue_arc_id, "Downloaded" if owned else "Wanted")


def soft_delete_arc_issue(issue_arc_id, manual=None):
    """Soft-delete or hard-delete an arc issue depending on manual flag.

    Returns False when no row exists, so a stale id cannot insert a ghost.
    """
    if manual == "added":
        stmt = delete(t_storyarcs).where(t_storyarcs.c.IssueArcID == str(issue_arc_id))
        return _update_one(stmt)
    stmt = update(t_storyarcs).where(t_storyarcs.c.IssueArcID == str(issue_arc_id)).values(Manual="deleted")
    return _update_one(stmt)


def delete_arc(arc_id, arc_name=None, delete_type=None):
    """Delete an entire story arc and associated nzblog entries."""
    db.raw_execute("DELETE from storyarcs WHERE StoryArcID=?", [arc_id])

    if delete_type and arc_name:
        db.raw_execute("DELETE from storyarcs WHERE StoryArc=?", [arc_name])

    # MySQL reads a backslash in a string value as the start of an escape.
    stid = "S" + str(arc_id) + "!_%"
    db.raw_execute("DELETE from nzblog WHERE IssueID LIKE ? ESCAPE '!'", [stid])


def want_all_issues(arc_id):
    """Mark all eligible arc issues as Wanted. Returns (queued, skipped) counts."""
    skipped_rows = db.raw_select_all(
        "SELECT COUNT(*) as count FROM storyarcs WHERE StoryArcID=? AND COALESCE(Manual, '') != 'deleted' "
        "AND Status NOT IN ('Downloaded', 'Archived', 'Snatched') AND Status = 'Wanted'",
        [arc_id],
    )
    skipped = skipped_rows[0]["count"] if skipped_rows else 0

    stmt = (
        update(t_storyarcs)
        .where(t_storyarcs.c.StoryArcID == arc_id)
        .where(_not_deleted())
        .where(_status().notin_(["Downloaded", "Archived", "Snatched", "Wanted", "Read"]))
        # A skipped row takes the library's status in the search that follows.
        .where(or_(_status() == "Skipped", ~_library_has_it()))
        .values(Status="Wanted")
    )
    with db.get_engine().begin() as conn:
        queued = conn.execute(stmt).rowcount

    return queued, skipped


def get_missing_series_rows(arc_id):
    """Arc rows whose needed issues belong to series not in the library."""
    watched = select(t_comics.c.ComicID)
    stmt = (
        select(
            t_storyarcs.c.IssueArcID,
            t_storyarcs.c.ComicName,
            t_storyarcs.c.ComicID,
            t_storyarcs.c.IssueNumber,
            t_storyarcs.c.SeriesYear,
            t_storyarcs.c.Publisher,
            t_storyarcs.c.ReadingOrder,
        )
        .where(t_storyarcs.c.StoryArcID == arc_id)
        .where(_not_deleted())
        .where(_status().notin_(["Downloaded", "Archived", "Snatched"]))
        .where(~_library_has_it())
        .where(
            or_(
                t_storyarcs.c.ComicID.is_(None),
                t_storyarcs.c.ComicID == "",
                t_storyarcs.c.ComicID.notin_(watched),
            )
        )
        .order_by(t_storyarcs.c.ReadingOrder)
    )
    return db.select_all(stmt)


def get_arc_rows(arc_id):
    stmt = (
        select(t_storyarcs, _library_has_it().label("LibraryHasIt"))
        .where(t_storyarcs.c.StoryArcID == arc_id)
        .where(_not_deleted())
        .order_by(t_storyarcs.c.ReadingOrder)
    )
    return db.select_all(stmt)


def get_arc_row(issue_arc_id):
    stmt = select(t_storyarcs, _library_has_it().label("LibraryHasIt"))
    return db.select_one(stmt.where(t_storyarcs.c.IssueArcID == str(issue_arc_id)))


def get_comic_status(comic_id):
    stmt = select(t_comics.c.Status).where(t_comics.c.ComicID == comic_id).limit(1)
    return db.select_one(stmt)


def link_unlinked_series_rows(arc_id, series_name, comic_id):
    db.raw_execute(
        "UPDATE storyarcs SET ComicID=? WHERE StoryArcID=? "
        "AND (ComicID IS NULL OR ComicID='') AND LOWER(ComicName)=LOWER(?)",
        [comic_id, arc_id, series_name],
    )


def find_library_issue(issue_id=None, comic_id=None, int_issue_number=None):
    stmt = select(
        t_issues.c.IssueID,
        t_issues.c.Issue_Number,
        t_issues.c.Status,
        t_issues.c.AcquisitionIntent,
        t_issues.c.ReleaseDate,
        t_comics.c.ComicID,
        t_comics.c.ComicName,
        t_comics.c.ComicYear,
        t_comics.c.Type,
        t_comics.c.Status.label("SeriesStatus"),
    ).select_from(t_issues.join(t_comics, t_issues.c.ComicID == t_comics.c.ComicID))
    if issue_id:
        stmt = stmt.where(t_issues.c.IssueID == issue_id)
    else:
        stmt = stmt.where(t_issues.c.ComicID == comic_id, t_issues.c.Int_IssueNumber == int_issue_number)
    return db.select_one(stmt.limit(1))


def set_arc_issue_fields(issue_arc_id, values):
    db.upsert("storyarcs", values, {"IssueArcID": issue_arc_id})


def mark_issue_wanted(issue_id):
    """Set Status=Wanted on an existing issue. Returns False when no row exists."""
    stmt = update(t_issues).where(t_issues.c.IssueID == str(issue_id)).values(Status="Wanted")
    with db.get_engine().begin() as conn:
        return conn.execute(stmt).rowcount == 1


def count_wanted_intent_divergence():
    """Rows where Status says Wanted but explicit intent is skipped or ignored."""
    stmt = select(func.count().label("mismatch_count")).where(
        t_issues.c.Status == "Wanted",
        t_issues.c.AcquisitionIntent.in_(("skipped", "ignored")),
    )
    row = db.select_one(stmt)
    return int((row or {}).get("mismatch_count") or 0)


def get_readlist():
    """Get all reading list entries ordered by issue date."""
    stmt = select(
        t_readlist.c.IssueID.label("id"),
        t_readlist.c.Issue_Number.label("number"),
        t_readlist.c.IssueDate.label("issueDate"),
        t_readlist.c.Status.label("status"),
        t_readlist.c.ComicName.label("comicName"),
    ).order_by(t_readlist.c.IssueDate.asc())
    return db.select_all(stmt)


def remove_readlist_issue(issue_id):
    """Remove a single issue from the reading list."""
    db.raw_execute("DELETE from readlist WHERE IssueID=?", [issue_id])


def remove_all_read():
    """Remove all issues marked as Read from the reading list."""
    db.raw_execute("DELETE from readlist WHERE Status='Read'")


def get_upcoming(week, year, include_downloaded=False):
    """Get upcoming issues for a given week/year from weekly + comics tables.

    Status comes from the annual or issue row when one exists so
    queue/unqueue is visible without waiting for the weekly pull to rewrite
    weekly.STATUS. Pull-list-only rows still use weekly.STATUS.
    """
    if include_downloaded:
        status_list = ["Wanted", "Snatched", "Downloaded"]
    else:
        status_list = ["Wanted"]

    # Rows are stored without the leading zero; older ones may have it.
    weeknumbers = (str(int(week)), "%02d" % int(week))
    issue_status = func.coalesce(t_annuals.c.Status, t_issues.c.Status, t_weekly.c.STATUS)
    live_annual = and_(
        t_weekly.c.IssueID == t_annuals.c.IssueID,
        or_(t_annuals.c.Deleted.is_(None), t_annuals.c.Deleted != 1),
    )

    stmt = (
        select(
            t_weekly.c.COMIC.label("ComicName"),
            t_weekly.c.ISSUE.label("IssueNumber"),
            t_weekly.c.ComicID,
            t_weekly.c.IssueID,
            t_weekly.c.SHIPDATE.label("IssueDate"),
            issue_status.label("Status"),
            t_comics.c.ComicName.label("DisplayComicName"),
            func.coalesce(t_weekly.c.PUBLISHER, t_comics.c.ComicPublisher).label("Publisher"),
            t_comics.c.ContentType,
        )
        .select_from(
            t_weekly.join(t_comics, t_weekly.c.ComicID == t_comics.c.ComicID)
            .outerjoin(t_issues, t_weekly.c.IssueID == t_issues.c.IssueID)
            .outerjoin(t_annuals, live_annual)
        )
        .where(t_weekly.c.COMIC.isnot(None))
        .where(t_weekly.c.ISSUE.isnot(None))
        .where(t_weekly.c.weeknumber.in_(weeknumbers))
        .where(t_weekly.c.year == str(year))
        .where(issue_status.in_(status_list))
        .order_by(t_comics.c.ComicSortName)
    )
    return db.select_all_at_once(stmt)


def get_library_releases(start, end, include_downloaded=False):
    """Library issues whose store date falls between ``start`` and ``end``.

    Releases reads the weekly pull list first; these rows keep a monitored
    series' week visible when the pull source is down or has not published
    the week yet. Dates are ISO ``YYYY-MM-DD`` strings, compared as text.
    """
    if include_downloaded:
        status_list = ["Wanted", "Snatched", "Downloaded"]
    else:
        status_list = ["Wanted"]

    stmt = (
        select(
            t_comics.c.ComicName.label("ComicName"),
            func.coalesce(t_issues.c.Issue_Number, t_issues.c.ChapterNumber).label("IssueNumber"),
            t_issues.c.ComicID,
            t_issues.c.IssueID,
            t_issues.c.ReleaseDate.label("IssueDate"),
            t_issues.c.Status,
            t_comics.c.ComicName.label("DisplayComicName"),
            t_comics.c.ComicPublisher.label("Publisher"),
            t_comics.c.ContentType,
        )
        .select_from(t_issues.join(t_comics, t_issues.c.ComicID == t_comics.c.ComicID))
        .where(func.substr(t_issues.c.ReleaseDate, 1, 10) >= start)
        .where(func.substr(t_issues.c.ReleaseDate, 1, 10) <= end)
        .order_by(t_comics.c.ComicSortName)
    )
    if db.get_dialect() != "sqlite":
        return db.select_all(stmt.where(t_issues.c.Status.in_(status_list)))

    # Find the week in the issues_release_date index and read only its rows. The end is
    # the first text after every date that starts with ``end``.
    rowid = literal_column("issues.rowid")
    after = end[:-1] + chr(ord(end[-1]) + 1)
    week = select(rowid).select_from(t_issues).where(DATED_ISSUES)
    week = week.where(t_issues.c.ReleaseDate >= start, t_issues.c.ReleaseDate < after)
    # The plus keeps SQLite from looking up each row in an index on Status first.
    status = literal_column('+issues."Status"')
    stmt = stmt.where(rowid.in_(week.correlate(None)), status.in_(status_list))
    # Issues with one sort title came by status and then as stored. Keep that order.
    return db.select_all(stmt.order_by(t_issues.c.Status, rowid))
