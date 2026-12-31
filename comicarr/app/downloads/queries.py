#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""
Downloads domain queries — snatched history, DDL queue, nzblog, failed.

Uses SQLAlchemy Core via the existing db module.
"""

import datetime

from sqlalchemy import delete, func, or_, select, update

from comicarr.app.common import dates
from comicarr.app.core import db
from comicarr.app.core.database import paginated_query as _paginated_query
from comicarr.app.core.tables import annuals as t_annuals
from comicarr.app.core.tables import comics as t_comics
from comicarr.app.core.tables import ddl_info as t_ddl_info
from comicarr.app.core.tables import failed as t_failed
from comicarr.app.core.tables import issues as t_issues
from comicarr.app.core.tables import nzblog as t_nzblog
from comicarr.app.core.tables import snatched as t_snatched


def _apply_activity_filters(stmt, status_column, search=None, status=None, search_columns=()):
    if search:
        pattern = "%%%s%%" % search.strip().lower()
        stmt = stmt.where(or_(*[column.ilike(pattern) for column in search_columns]))
    if status:
        stmt = stmt.where(func.lower(func.coalesce(status_column, "")) == status.strip().lower())
    return stmt


def _apply_activity_sort(stmt, sort, order, allowed_columns, default_column, tie_breaker):
    sort_column = allowed_columns.get(sort, default_column)
    direction = sort_column.asc() if str(order).lower() == "asc" else sort_column.desc()
    return stmt.order_by(direction, tie_breaker.desc())


def get_history(limit=None, offset=None, search=None, status=None, sort=None, order="desc"):
    """Get searchable, sortable download history, optionally paginated."""
    stmt = _apply_activity_filters(
        select(t_snatched),
        t_snatched.c.Status,
        search=search,
        status=status,
        search_columns=(
            t_snatched.c.ComicName,
            t_snatched.c.Issue_Number,
            t_snatched.c.Provider,
            t_snatched.c.Status,
            t_snatched.c.FolderName,
        ),
    )
    stmt = _apply_activity_sort(
        stmt,
        sort,
        order,
        {
            "series": t_snatched.c.ComicName,
            "issue": t_snatched.c.Issue_Number,
            "provider": t_snatched.c.Provider,
            "status": t_snatched.c.Status,
            "date": t_snatched.c.DateAdded,
        },
        t_snatched.c.DateAdded,
        t_snatched.c.IssueID,
    )
    if limit is not None:
        return _paginated_query(stmt, limit=limit, offset=offset)
    return db.select_all(stmt)


def clear_history(status_type=None):
    """Clear history entries, optionally filtered by status."""
    if status_type:
        db.raw_execute("DELETE from snatched WHERE Status=?", [status_type])
    else:
        db.raw_execute("DELETE from snatched")


ACTIVE_DDL_STATUSES = ("Queued", "Downloading", "Failed")


def active_ddl_condition():
    """Return the shared predicate for queue rows that still need attention."""
    return or_(
        t_ddl_info.c.status.is_(None),
        t_ddl_info.c.status.in_(ACTIVE_DDL_STATUSES),
    )


def get_active_ddl_preview(limit=5):
    """Return the newest active queue rows for compact operational summaries."""
    stmt = (
        select(t_ddl_info)
        .where(active_ddl_condition())
        .order_by(t_ddl_info.c.updated_date.desc(), t_ddl_info.c.ID.desc())
        .limit(limit)
    )
    return db.select_all(stmt)


def get_ddl_queue(limit=None, offset=None, search=None, status=None, sort=None, order="desc"):
    """Get active DDL queue items with search, sorting, and pagination."""
    stmt = select(t_ddl_info).where(active_ddl_condition())
    stmt = _apply_activity_filters(
        stmt,
        t_ddl_info.c.status,
        search=search,
        status=status,
        search_columns=(
            t_ddl_info.c.series,
            t_ddl_info.c.filename,
            t_ddl_info.c.site,
            t_ddl_info.c.status,
        ),
    )
    stmt = _apply_activity_sort(
        stmt,
        sort,
        order,
        {
            "series": t_ddl_info.c.series,
            "file": t_ddl_info.c.filename,
            "site": t_ddl_info.c.site,
            "status": t_ddl_info.c.status,
            "updated": t_ddl_info.c.updated_date,
            "submitted": t_ddl_info.c.submit_date,
        },
        t_ddl_info.c.updated_date,
        t_ddl_info.c.ID,
    )
    if limit is not None:
        return _paginated_query(stmt, limit=limit, offset=offset)
    return db.select_all(stmt)


def get_queued_ddl_items():
    """Get durable outbox rows that have not started downloading yet."""
    stmt = (
        select(t_ddl_info)
        .where(t_ddl_info.c.status == "Queued")
        .order_by(t_ddl_info.c.updated_date.asc(), t_ddl_info.c.ID.asc())
    )
    return db.select_all(stmt)


def get_ddl_item(item_id):
    """Get a single DDL queue item."""
    return db.select_one(select(t_ddl_info).where(t_ddl_info.c.ID == item_id))


def delete_ddl_item(item_id):
    """Delete a DDL queue item."""
    with db.get_engine().begin() as conn:
        conn.execute(delete(t_ddl_info).where(t_ddl_info.c.ID == item_id))


def update_ddl_status(item_id, status):
    """Update DDL queue item status."""
    db.upsert("ddl_info", {"status": status}, {"ID": item_id})


def claim_downloading_ddl(item_id, status):
    """Atomically move one Downloading row to ``status``; False if it already moved."""

    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    with db.get_engine().begin() as conn:
        result = conn.execute(
            update(t_ddl_info)
            .where(t_ddl_info.c.ID == str(item_id))
            .where(t_ddl_info.c.status == "Downloading")
            .values(status=status, updated_date=now)
        )
    return result.rowcount == 1


def drop_queued_ddl(item_id):
    """Take one waiting row out of the durable outbox after a person stopped its download."""

    with db.get_engine().begin() as conn:
        conn.execute(
            update(t_ddl_info)
            .where(t_ddl_info.c.ID == str(item_id))
            .where(t_ddl_info.c.status == "Queued")
            .values(status="Failed")
        )


def delete_queued_ddl(item_id, release_id):
    """Remove one waiting row and its release from the download history.

    With the history left, the next start would take it for a download that got lost.
    """

    with db.get_engine().begin() as conn:
        conn.execute(delete(t_ddl_info).where(t_ddl_info.c.ID == str(item_id), t_ddl_info.c.status == "Queued"))
        conn.execute(delete(t_nzblog).where(t_nzblog.c.ID == str(release_id), t_nzblog.c.PROVIDER.like("DDL%")))


def claim_failed_ddl_retry(item_id):
    """Atomically move one terminal failure into the durable outbox."""

    with db.get_engine().begin() as conn:
        result = conn.execute(
            update(t_ddl_info)
            .where(t_ddl_info.c.ID == str(item_id))
            .where(t_ddl_info.c.status == "Failed")
            .values(status="Queued")
        )
    return result.rowcount == 1


def mark_snatched_post_processed(issue_id):
    """Record in the history that the newest grab of a manga chapter or volume was imported.

    The import is a row of its own beside the grab, as for comics. A file that
    was never grabbed has no history to add to.
    """
    grab = db.select_one(
        select(t_snatched)
        .where(t_snatched.c.IssueID == str(issue_id))
        .where(t_snatched.c.Status == "Snatched")
        .where(t_snatched.c.Provider.isnot(None))
        .order_by(t_snatched.c.DateAdded.desc())
        .limit(1)
    )
    if grab is None:
        return
    db.upsert(
        "snatched",
        {**{column: grab.get(column) for column in ("ComicName", "ComicID", "Issue_Number")}, "DateAdded": dates.now()},
        {"IssueID": str(issue_id), "Status": "Post-Processed", "Provider": grab.get("Provider")},
    )


def get_issue_file_info(issue_id):
    """Look up the file location for an issue by joining comics and issues.

    Checks issues table first, then annuals. Returns a dict with
    ComicLocation and Location, or None if not found.
    """
    stmt = (
        select(t_comics.c.ComicLocation, t_issues)
        .select_from(t_comics.join(t_issues, t_comics.c.ComicID == t_issues.c.ComicID))
        .where(t_issues.c.IssueID == issue_id)
    )
    result = db.select_one(stmt)
    if result:
        return result

    stmt = (
        select(t_comics.c.ComicLocation, t_annuals)
        .select_from(t_comics.join(t_annuals, t_comics.c.ComicID == t_annuals.c.ComicID))
        .where(t_annuals.c.IssueID == issue_id)
    )
    return db.select_one(stmt)


def forgive_rejected_submission(issue_id, provider):
    """Lift the bad-download marks a downloader rejection left on an issue's releases.

    When the download client refuses a submission, the searcher also marks the
    release as a bad download. That mark outlives whatever made the client
    refuse it, so later searches find the same release and skip it. An
    operator retrying the rejection says the release is fine, so drop the
    marks for that issue and provider. Returns how many marks were removed.
    """
    if not issue_id or not provider:
        return 0
    with db.get_engine().begin() as conn:
        result = conn.execute(
            delete(t_failed).where(
                t_failed.c.IssueID == str(issue_id),
                t_failed.c.Status == "Failed",
                func.lower(t_failed.c.Provider) == str(provider).strip().lower(),
            )
        )
    return result.rowcount or 0
