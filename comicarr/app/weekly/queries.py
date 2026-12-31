#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""SQLAlchemy Core projections owned by the weekly domain."""

from sqlalchemy import or_, select

from comicarr.app.core import db
from comicarr.app.core.tables import comics as t_comics
from comicarr.app.core.tables import issues as t_issues
from comicarr.app.core.tables import weekly as t_weekly

_WEEKLY_RELEASES = select(
    t_weekly.c.COMIC,
    t_weekly.c.ISSUE,
    t_weekly.c.PUBLISHER,
    t_weekly.c.SHIPDATE,
    t_weekly.c.STATUS,
    t_weekly.c.ComicID,
    t_weekly.c.IssueID,
    t_weekly.c.format,
    t_weekly.c.rowid,
).order_by(t_weekly.c.COMIC.asc())


def get_weekly_releases(week, year):
    """Return one week's industry releases using the legacy unpadded week key."""
    normalized_week = str(int(week))
    stmt = _WEEKLY_RELEASES.where(t_weekly.c.weeknumber == normalized_week, t_weekly.c.year == year)
    return db.select_all_at_once(stmt)


def get_weekly_row(rowid):
    """Return one stored pull-list row by its primary key."""
    stmt = select(
        t_weekly.c.COMIC,
        t_weekly.c.ISSUE,
        t_weekly.c.ComicID,
        t_weekly.c.IssueID,
        t_weekly.c.rowid,
    ).where(t_weekly.c.rowid == rowid)
    return db.select_one(stmt)


def has_week(week, year):
    """Return whether any pull-list rows are stored for the week."""
    stmt = (
        select(t_weekly.c.rowid).where(t_weekly.c.weeknumber == str(int(week)), t_weekly.c.year == str(year)).limit(1)
    )
    return db.select_one(stmt) is not None


def get_library_series(comic_ids):
    """Return library series keyed by ComicID for the given ids."""
    ids = sorted({str(comic_id) for comic_id in comic_ids if comic_id})
    if not ids:
        return {}
    stmt = select(t_comics.c.ComicID, t_comics.c.Status).where(t_comics.c.ComicID.in_(ids))
    return {row["ComicID"]: row for row in db.select_all_at_once(stmt)}


def get_library_issues(comic_ids):
    """Return library issues for the given series, keyed by IssueID."""
    ids = sorted({str(comic_id) for comic_id in comic_ids if comic_id})
    if not ids:
        return {}
    stmt = select(
        t_issues.c.IssueID,
        t_issues.c.ComicID,
        t_issues.c.Issue_Number,
        t_issues.c.Status,
    ).where(t_issues.c.ComicID.in_(ids))
    return {row["IssueID"]: row for row in db.select_all_at_once(stmt)}


def get_library_manga():
    """Return every manga series with the names a release title can match."""
    stmt = select(
        t_comics.c.ComicID,
        t_comics.c.ComicName,
        t_comics.c.AlternateSearch,
        t_comics.c.Status,
    ).where(t_comics.c.ContentType == "manga")
    return db.select_all_at_once(stmt)


def get_library_comics():
    """Return every non-manga series with the name and year a release can match."""
    stmt = select(
        t_comics.c.ComicID,
        t_comics.c.ComicName,
        t_comics.c.DynamicComicName,
        t_comics.c.ComicYear,
    ).where(or_(t_comics.c.ContentType.is_(None), t_comics.c.ContentType != "manga"))
    return db.select_all_at_once(stmt)


def get_same_titles(since, comic_id=None):
    """Pull-list rows from ``since`` on with the title of a comic in the library that is not that comic.

    ``rows`` come oldest first and are of no series in the library. ``series`` are the library's
    comics with those titles, books left out. A series that ComicVine did not answer for is not in
    the library yet.
    """
    failed = or_(t_comics.c.ComicName.like("Fetch failed%"), t_comics.c.ComicName.like("Comic ID:%"))
    comics = select(t_comics.c.DynamicComicName).where(
        or_(t_comics.c.ContentType.is_(None), t_comics.c.ContentType != "manga"),
        or_(t_comics.c.Type.is_(None), t_comics.c.Type.not_in(("TPB", "HC", "GN"))),
        t_comics.c.DynamicComicName != "",
        ~failed,
    )
    titles = comics.where(t_comics.c.ComicID == comic_id) if comic_id else comics
    rows = db.select_all_at_once(
        select(
            t_weekly.c.COMIC,
            t_weekly.c.ISSUE,
            t_weekly.c.PUBLISHER,
            t_weekly.c.SHIPDATE,
            t_weekly.c.ComicID,
            t_weekly.c.DynamicName,
            t_weekly.c.seriesyear,
            t_weekly.c.format,
        )
        .select_from(t_weekly.outerjoin(t_comics, t_comics.c.ComicID == t_weekly.c.ComicID))
        .where(t_weekly.c.SHIPDATE >= since, t_weekly.c.DynamicName.in_(titles))
        .where(or_(t_comics.c.ComicID.is_(None), failed))
        .order_by(t_weekly.c.SHIPDATE, t_weekly.c.rowid)
    )
    names = sorted({row["DynamicName"] for row in rows})
    if not names:
        return {"rows": [], "series": []}
    series = comics.where(t_comics.c.DynamicComicName.in_(names)).add_columns(
        t_comics.c.ComicID,
        t_comics.c.ComicName,
        t_comics.c.ComicYear,
        t_comics.c.ComicPublisher,
        t_comics.c.LatestIssue,
        t_comics.c.LatestDate,
        t_comics.c.Status,
    )
    return {"rows": rows, "series": db.select_all_at_once(series)}
