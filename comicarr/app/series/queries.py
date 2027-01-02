#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""
Series domain queries — comics, issues, annuals, importresults tables.

Uses SQLAlchemy Core via the existing db module.
"""

import json
import re
import threading
import unicodedata
from contextlib import contextmanager

from sqlalchemy import Integer, and_, case, delete, func, literal, or_, select, update

from comicarr.app.common import series_kind
from comicarr.app.core import db
from comicarr.app.core.database import paginated_query  # noqa: F401 — re-exported
from comicarr.app.core.tables import acquisition_run_items as t_acquisition_run_items
from comicarr.app.core.tables import annuals as t_annuals
from comicarr.app.core.tables import comics as t_comics
from comicarr.app.core.tables import importresults as t_importresults
from comicarr.app.core.tables import issues as t_issues
from comicarr.app.core.tables import manga_volumes as t_manga_volumes
from comicarr.app.core.tables import storyarcs as t_storyarcs
from comicarr.app.core.tables import upcoming as t_upcoming

COMICS_COLUMNS = [
    t_comics.c.ComicID.label("ComicID"),
    t_comics.c.ComicName.label("ComicName"),
    t_comics.c.ComicImage.label("ComicImage"),
    t_comics.c.ComicImageURL.label("ComicImageURL"),
    t_comics.c.Status.label("Status"),
    t_comics.c.ComicPublisher.label("ComicPublisher"),
    t_comics.c.ComicYear.label("ComicYear"),
    t_comics.c.LatestIssue.label("LatestIssue"),
    t_comics.c.LatestDate.label("LatestDate"),
    t_comics.c.LastUpdated.label("LastUpdated"),
    t_comics.c.DateAdded.label("DateAdded"),
    t_comics.c.Description.label("Description"),
    t_comics.c.Total.label("Total"),
    t_comics.c.Have.label("Have"),
    t_comics.c.DetailURL.label("DetailURL"),
    t_comics.c.ComicLocation.label("ComicLocation"),
    t_comics.c.ContentType.label("ContentType"),
    t_comics.c.ContentKindSetBy.label("ContentKindSetBy"),
    t_comics.c.AllowPacks.label("AllowPacks"),
    t_comics.c.IgnoreType.label("IgnoreType"),
    t_comics.c.BareNumberMode.label("BareNumberMode"),
    t_comics.c.MonitorMode.label("MonitorMode"),
    t_comics.c.MangaDexID.label("MangaDexID"),
    t_comics.c.dirlocked.label("LocationOverride"),
    t_comics.c.RetainedLocations.label("RetainedLocations"),
    t_comics.c.ComicPublished.label("ComicPublished"),
    t_comics.c.ForceContinuing.label("ForceContinuing"),
]

ISSUES_COLUMNS = [
    t_issues.c.IssueID.label("id"),
    t_issues.c.IssueName.label("name"),
    t_issues.c.ImageURL.label("imageURL"),
    t_issues.c.Issue_Number.label("number"),
    t_issues.c.ReleaseDate.label("releaseDate"),
    t_issues.c.IssueDate.label("issueDate"),
    t_issues.c.Status.label("status"),
    t_issues.c.AcquisitionIntent.label("acquisitionIntent"),
    t_issues.c.Location.label("location"),
    t_issues.c.DigitalDate.label("digitalDate"),
    t_issues.c.ComicID.label("comicId"),
    t_issues.c.ComicName.label("comicName"),
    t_issues.c.ChapterNumber.label("chapterNumber"),
    t_issues.c.VolumeNumber.label("volumeNumber"),
]

ANNUALS_COLUMNS = [
    t_annuals.c.IssueID.label("id"),
    t_annuals.c.IssueName.label("name"),
    t_annuals.c.Issue_Number.label("number"),
    t_annuals.c.ReleaseDate.label("releaseDate"),
    t_annuals.c.IssueDate.label("issueDate"),
    t_annuals.c.Status.label("status"),
    t_annuals.c.AcquisitionIntent.label("acquisitionIntent"),
    t_annuals.c.Location.label("location"),
    t_annuals.c.DigitalDate.label("digitalDate"),
    t_annuals.c.ComicID.label("comicId"),
    t_annuals.c.ComicName.label("comicName"),
]


def library_cover_src(comic_id):
    """Same-origin cover URL for a library series.

    The browser must load covers through ``GET /api/metadata/art/{id}``
    (cache-first, server-side fallback). Never return a provider CDN URL
    here — MangaDex hotlink-protects ``uploads.mangadex.org``.
    """
    if not comic_id:
        return None
    return "/api/metadata/art/%s" % comic_id


def with_library_cover_src(row):
    """Copy a comics row and point ComicImage at the same-origin art URL."""
    if row is None:
        return None
    item = dict(row)
    src = library_cover_src(item.get("ComicID"))
    if src:
        item["ComicImage"] = src
    return item


def first_row_per_series(rows):
    """Keep the first row of each ``ComicID`` from a series-to-annuals join.

    ``GROUP BY ComicID`` cannot do this: PostgreSQL and MySQL refuse to select
    the other columns, because ``ComicID`` is not the primary key.
    """
    first = {}
    for row in rows:
        first.setdefault(row["ComicID"], row)
    return list(first.values())


def _comics_with_wanted():
    """Every series with ``Wanted``, its issues the Wanted page lists.

    The dashboard's Most wanted reads this, so its numbers and the Wanted
    page's can never disagree.
    """
    # A correlated count can scan every Wanted issue once per series, even for one
    # page: SQLite counts before it sorts and applies LIMIT.
    wanted = (
        select(t_issues.c.ComicID, func.count().label("Wanted"))
        .where(db.wanted_issues())
        .group_by(t_issues.c.ComicID)
        .subquery()
    )
    return select(*COMICS_COLUMNS, func.coalesce(wanted.c.Wanted, 0).label("Wanted")).select_from(
        t_comics.outerjoin(wanted, wanted.c.ComicID == t_comics.c.ComicID)
    )


def list_comics():
    """List all comics ordered by sort name, each with its Wanted count."""
    stmt = _comics_with_wanted().order_by(t_comics.c.ComicSortName)
    return db.select_all_at_once(stmt)


def list_comic_names():
    """List every series as what a name lookup shows, in :func:`list_comics` order."""
    names = [column for column in COMICS_COLUMNS if column.name in ("ComicID", "ComicName", "Have", "Total")]
    return db.select_all_at_once(select(*names).order_by(t_comics.c.ComicSortName))


_LEFT_OUT_WORDS = ("the", "and")


def _title_words(text):
    """The words of a title without marks and accents, and without what people leave out."""
    words = re.findall(r"[^\W_]+", unicodedata.normalize("NFKD", str(text or "")).casefold())
    return [word for word in words if word not in _LEFT_OUT_WORDS]


def _has_title(row, title, year):
    """Whether some whole words of the series' name, taken together, are ``title``."""
    if year and str(row["ComicYear"] or "").strip() != year:
        return False
    words = _title_words(row["ComicName"])
    for start in range(len(words)):
        joined = ""
        for word in words[start:]:
            joined += word
            if len(joined) >= len(title):
                break
        if joined == title:
            return True
    return False


def _matching_titles(rows, name):
    """The rows a name means that was typed with other marks, a "the", or the year behind it."""
    words = _title_words(name)
    year = words.pop() if len(words) > 1 and re.fullmatch(r"(?:19|20)[0-9]{2}", words[-1]) else None
    title = "".join(words)
    return [row for row in rows if _has_title(row, title, year)] if title else []


def list_comics_paginated(limit, offset=0, name=None, kind=None, status=None, publisher=None):
    """List comics with pagination, optionally filtered by name, kind, status and publisher.

    ``name`` matches anywhere in the series name, ignoring case. SQLite's
    ``lower()`` folds ASCII only, so the name as typed is also tried, which keeps
    ``Éclair`` matching ``Éclair`` there. ``kind`` is
    one of ``series_kind.CONTENT_KINDS``; ``comic`` includes magazines, as
    :func:`series_kind.comic_sql_clause` does. ``publisher`` matches like ``name``.

    When nothing has ``name`` as typed, :func:`_matching_titles` looks for it, so
    that "Saga (2012)" finds the Saga of 2012. No ``limit`` gives every row.
    """
    stmt = _comics_with_wanted().order_by(t_comics.c.ComicSortName, t_comics.c.ComicID)
    if status:
        stmt = stmt.where(t_comics.c.Status == status)
    if kind:
        stmt = stmt.where(_KIND_CLAUSES[kind]())
    if publisher:
        stmt = stmt.where(_contains(t_comics.c.ComicPublisher, publisher))
    if not name:
        return paginated_query(stmt, limit=limit, offset=offset)
    page = paginated_query(stmt.where(_contains(t_comics.c.ComicName, name)), limit=limit, offset=offset)
    if page["total"]:
        return page
    rows = _matching_titles(paginated_query(stmt)["results"], name)
    end = len(rows) if limit is None else page["offset"] + page["limit"]
    return {
        **page,
        "results": rows[page["offset"] : end],
        "total": len(rows),
        "has_more": end < len(rows),
    }


def _contains(column, text):
    return or_(func.lower(column).contains(text.lower(), autoescape=True), column.contains(text, autoescape=True))


_KIND_CLAUSES = {
    "comic": lambda: series_kind.comic_sql_clause(
        t_comics.c.ComicID, t_comics.c.ContentType, t_comics.c.ContentKindSetBy
    ),
    "manga": lambda: series_kind.manga_sql_clause(
        t_comics.c.ComicID, t_comics.c.ContentType, t_comics.c.ContentKindSetBy
    ),
    "magazine": lambda: series_kind.magazine_sql_clause(t_comics.c.ContentType),
}


def get_comic(comic_id):
    """Get a single comic's summary columns."""
    stmt = select(*COMICS_COLUMNS).where(t_comics.c.ComicID == comic_id)
    return db.select_all(stmt)


def get_comic_with_override(comic_id):
    """Read detail and search settings together, keeping raw JSON off the public rows."""
    stmt = select(*COMICS_COLUMNS, t_comics.c.ProviderOverride).where(t_comics.c.ComicID == comic_id)
    rows = db.select_all(stmt)
    override = rows[0]["ProviderOverride"] if comic_id and rows else None
    for row in rows:
        del row["ProviderOverride"]
    return rows, override


def get_comic_for_delete(comic_id):
    """Get comic name/year/location for deletion confirmation."""
    return db.select_one(
        select(t_comics.c.ComicName, t_comics.c.ComicYear, t_comics.c.ComicLocation).where(
            t_comics.c.ComicID == comic_id
        )
    )


def get_comic_name(comic_id):
    """Get just the comic name for a given ID."""
    row = db.select_one(select(t_comics.c.ComicName).where(t_comics.c.ComicID == comic_id))
    return row["ComicName"] if row else None


def get_comic_for_import(comic_id):
    """Get series fields needed to finalize manual imports."""
    return db.select_one(
        select(
            t_comics.c.ComicID,
            t_comics.c.ComicName,
            t_comics.c.ComicLocation,
            t_comics.c.ComicVersion,
            t_comics.c.ComicYear,
            t_comics.c.AgeRating,
            t_comics.c.Status,
            t_comics.c.LastUpdated,
        ).where(t_comics.c.ComicID == comic_id)
    )


def get_comic_for_refresh(comic_id):
    """Get comic name/year for refresh validation."""
    return db.select_one(select(t_comics.c.ComicName, t_comics.c.ComicYear).where(t_comics.c.ComicID == comic_id))


def get_search_candidate_state(issue_id, entity_type=None):
    """Return current intent/fulfillment and series state for eligibility."""
    sources = (
        (t_issues, t_issues.c.IssueID, ()),
        (
            t_annuals,
            t_annuals.c.IssueID,
            (or_(t_annuals.c.Deleted.is_(None), t_annuals.c.Deleted != 1),),
        ),
        (t_storyarcs, t_storyarcs.c.IssueArcID, ()),
    )
    normalized_type = str(entity_type or "").strip().lower()
    if normalized_type == "issue":
        sources = sources[:1]
    elif normalized_type == "annual":
        sources = sources[1:2]
    elif normalized_type == "story_arc":
        sources = sources[2:]
    for table, identity, extra_conditions in sources:
        acquisition_intent = (table.c.AcquisitionIntent if "AcquisitionIntent" in table.c else literal(None)).label(
            "AcquisitionIntent"
        )
        stmt = (
            select(
                table.c.Status.label("LegacyStatus"),
                acquisition_intent,
                t_comics.c.Status.label("SeriesStatus"),
                t_comics.c.ComicID.label("SeriesComicID"),
                literal(table is t_storyarcs).label("SeriesOptional"),
            )
            .select_from(table.outerjoin(t_comics, t_comics.c.ComicID == table.c.ComicID))
            .where(identity == str(issue_id), *extra_conditions)
        )
        row = db.select_one(stmt)
        if row is not None:
            return row
    return None


def delete_comic(comic_id):
    """Delete a comic and its issues, annuals, and upcoming entries in one transaction."""
    with db.get_engine().begin() as conn:
        conn.execute(delete(t_comics).where(t_comics.c.ComicID == comic_id))
        conn.execute(delete(t_issues).where(t_issues.c.ComicID == comic_id))
        conn.execute(delete(t_annuals).where(t_annuals.c.ComicID == comic_id))
        conn.execute(delete(t_upcoming).where(t_upcoming.c.ComicID == comic_id))


def count_orphan_annuals():
    """Count annuals whose ComicID no longer matches a comics row."""
    stmt = (
        select(func.count().label("orphan_count"))
        .select_from(t_annuals.outerjoin(t_comics, t_comics.c.ComicID == t_annuals.c.ComicID))
        .where(t_comics.c.ComicID.is_(None))
    )
    row = db.select_one(stmt)
    return int((row or {}).get("orphan_count") or 0)


def get_comic_search_settings(comic_id):
    """Get the per-series search flags (pack matching / booktype / manga modes)."""
    return db.select_one(
        select(
            t_comics.c.ComicID,
            t_comics.c.AllowPacks,
            t_comics.c.IgnoreType,
            t_comics.c.BareNumberMode,
            t_comics.c.MonitorMode,
        ).where(t_comics.c.ComicID == comic_id)
    )


def update_comic_search_settings(comic_id, values):
    """Persist per-series search flags.

    ``AllowPacks`` is a Text column read as ``== 1 / == "1"`` by search.py, so
    it is stored as "1"/"0" strings; ``IgnoreType`` is an Integer flag column.
    """
    db.upsert("comics", values, {"ComicID": comic_id})


def get_comic_provider_override(comic_id):
    """Get a Series' stored search provider override, or None."""
    if not comic_id:
        return None
    row = db.select_one(select(t_comics.c.ProviderOverride).where(t_comics.c.ComicID == comic_id))
    return row.get("ProviderOverride") if row else None


def update_comic_provider_override(comic_id, value):
    """Persist a Series' search provider override JSON; None clears it."""
    db.upsert("comics", {"ProviderOverride": value}, {"ComicID": comic_id})


def get_comic_content_kind(comic_id):
    """Get the persisted content kind and location fields for a Series."""
    return db.select_one(
        select(
            t_comics.c.ComicID,
            t_comics.c.ComicName,
            t_comics.c.ComicLocation,
            t_comics.c.ContentType,
            t_comics.c.ContentKindSetBy,
            t_comics.c.dirlocked,
        ).where(t_comics.c.ComicID == comic_id)
    )


def update_comic_content_kind(comic_id, content_type, comic_location=None, set_by=None):
    """Atomically persist content kind, and ComicLocation when provided."""
    values = {"ContentType": content_type}
    if comic_location is not None:
        values["ComicLocation"] = comic_location
    if set_by is not None:
        values["ContentKindSetBy"] = set_by
    db.upsert("comics", values, {"ComicID": comic_id})


def get_series_location(comic_id):
    return db.select_one(
        select(
            t_comics.c.ComicID,
            t_comics.c.ComicName,
            t_comics.c.ComicYear,
            t_comics.c.ComicPublisher,
            t_comics.c.PublisherImprint,
            t_comics.c.ComicVersion,
            t_comics.c.Type,
            t_comics.c.Corrected_Type,
            t_comics.c.ComicLocation,
            t_comics.c.ContentType,
            t_comics.c.ContentKindSetBy,
            t_comics.c.Status,
            t_comics.c.dirlocked,
            t_comics.c.RetainedLocations,
        ).where(t_comics.c.ComicID == comic_id)
    )


def list_other_series_locations(comic_id):
    return db.select_all(
        select(
            t_comics.c.ComicID,
            t_comics.c.ComicName,
            t_comics.c.ComicLocation,
            t_comics.c.RetainedLocations,
        ).where(t_comics.c.ComicID != comic_id)
    )


def get_series_holdings(comic_id):
    """Get every issue, live annual and manga volume row of a Series that names a file.

    A volume's ``IssueID`` is its ``VolumeID``.
    """
    rows = [
        {"table": "issues", **row}
        for row in db.select_all(
            select(t_issues.c.IssueID, t_issues.c.Location).where(
                t_issues.c.ComicID == comic_id, t_issues.c.Location.isnot(None)
            )
        )
    ]
    rows.extend(
        {"table": "annuals", **row}
        for row in db.select_all(
            select(t_annuals.c.IssueID, t_annuals.c.Location).where(
                t_annuals.c.ComicID == comic_id,
                t_annuals.c.Location.isnot(None),
                or_(t_annuals.c.Deleted.is_(None), t_annuals.c.Deleted != 1),
            )
        )
    )
    rows.extend(
        {"table": "manga_volumes", **row}
        for row in db.select_all(
            select(t_manga_volumes.c.VolumeID.label("IssueID"), t_manga_volumes.c.Location).where(
                t_manga_volumes.c.ComicID == comic_id, t_manga_volumes.c.Location.isnot(None)
            )
        )
    )
    return rows


def _set_location(conn, table, issue_id, location):
    if table == "manga_volumes":
        conn.execute(update(t_manga_volumes).where(t_manga_volumes.c.VolumeID == issue_id).values(Location=location))
    else:
        db.upsert_conn(conn, table, {"Location": location}, {"IssueID": issue_id})


def relocate_series(comic_id, *, location, override, retained, holding_locations):
    """Atomically repoint a Series and the stored paths of its holdings."""
    with db.get_engine().begin() as conn:
        db.upsert_conn(
            conn,
            "comics",
            {
                "ComicLocation": location,
                "dirlocked": 1 if override else 0,
                "RetainedLocations": json.dumps(retained) if retained else None,
            },
            {"ComicID": comic_id},
        )
        for table, issue_id, holding_location in holding_locations:
            _set_location(conn, table, issue_id, holding_location)


def set_holding_location(table, issue_id, location):
    with db.get_engine().begin() as conn:
        _set_location(conn, table, issue_id, location)


def set_retained_locations(comic_id, retained):
    db.upsert("comics", {"RetainedLocations": json.dumps(retained) if retained else None}, {"ComicID": comic_id})


def _update_one(stmt, *, conn=None):
    """Run an UPDATE and report whether exactly one row matched."""
    if conn is not None:
        return conn.execute(stmt).rowcount == 1
    with db.get_engine().begin() as owned:
        return owned.execute(stmt).rowcount == 1


def pause_comic(comic_id, *, conn=None):
    """Set comic status to Paused. Returns False when no series row exists."""
    stmt = update(t_comics).where(t_comics.c.ComicID == str(comic_id)).values(Status="Paused")
    return _update_one(stmt, conn=conn)


def resume_comic(comic_id, *, conn=None):
    """Set comic status to Active. Returns False when no series row exists."""
    stmt = update(t_comics).where(t_comics.c.ComicID == str(comic_id)).values(Status="Active")
    return _update_one(stmt, conn=conn)


# The name of a series whose add failed. ``is_failed_add_placeholder`` goes by its start.
FAILED_ADD_NAME = "Fetch failed, try refreshing. (%s)"

# What each series was before an add or refresh made it Loading. Two of them can run at once.
_before_loading = {}
# The paused series that are being refreshed.
_paused_refreshes = set()
# ``series``: what the add or refresh of this thread has on Loading, and whether that is a new one.
_here = threading.local()


@contextmanager
def loading_ends():
    """Give a series that an add or refresh in here leaves on Loading its status back, however it ends.

    The release list leaves out a series on Loading. A new series also gets the
    name of a failed add, or the next try would find it "in the library".
    """
    outer, _here.series = getattr(_here, "series", None), {}
    try:
        yield
    finally:
        left, _here.series = _here.series, outer
        for comic_id, new in left.items():
            if new:
                # Not when it was deleted meanwhile, or when another add of it got to the end.
                unfinished = t_comics.c.LastUpdated.is_(None) & (t_comics.c.ComicID == comic_id)
                with db.get_engine().begin() as conn:
                    conn.execute(update(t_comics).where(unfinished).values(ComicName=FAILED_ADD_NAME % comic_id))
            end_loading(comic_id)


def status_before_loading(comic_id, stored):
    """Note and return the status that ``end_loading`` gives back to a series.

    ``stored`` is its status now, or None for a new series. "Loading" when it is not known.
    """
    if stored in ("Active", "Paused"):
        _before_loading[str(comic_id)] = stored
    elif stored is None:
        _before_loading.pop(str(comic_id), None)
    return _before_loading.get(str(comic_id), "Loading")


def begin_loading(comic_id, stored, values=None):
    """Show a series as Loading, with ``values`` for a new one. ``stored`` is its status now.

    A paused series stays Paused: if Comicarr was killed now, nothing would know that it was.
    """
    here = getattr(_here, "series", None)
    if here is not None:
        here[str(comic_id)] = stored is None
    if stored == "Paused":
        _paused_refreshes.add(str(comic_id))
    else:
        db.upsert("comics", {"Status": "Loading", **(values or {})}, {"ComicID": comic_id})


def is_refreshing(comic_id, stored):
    """Whether an add or refresh of the series runs. ``stored`` is its status now."""
    return stored == "Loading" or str(comic_id) in _paused_refreshes


def is_left_on_loading(comic_id, stored):
    """Whether a series says Loading, its status now, although no refresh of it runs: Comicarr stopped during one."""
    return stored == "Loading" and str(comic_id) not in _before_loading


def end_loading(comic_id):
    """Give a series its status back once its add or refresh is over, and return it.

    Its page is open meanwhile, so a series that was paused or resumed since stays so.
    """
    (getattr(_here, "series", None) or {}).pop(str(comic_id), None)
    with db.get_engine().begin() as conn:
        conn.execute(
            update(t_comics)
            .where(t_comics.c.ComicID == comic_id)
            .where(t_comics.c.Status.is_(None) | (t_comics.c.Status == "Loading"))
            .values(Status=_before_loading.get(str(comic_id), "Active"))
        )
        status = conn.execute(select(t_comics.c.Status).where(t_comics.c.ComicID == comic_id)).scalar()
    _before_loading.pop(str(comic_id), None)
    _paused_refreshes.discard(str(comic_id))
    return status


def without_unchanged(values, stored):
    """``values`` for a series without what an add or refresh only read from ``stored``.

    A person can change these while it waits for the provider.
    """
    read = ("ComicLocation", "dirlocked", "AlternateSearch", "ContentType")
    stored = stored or {}
    return {key: value for key, value in values.items() if key not in read or value != stored.get(key)}


def get_issues(comic_id):
    """Get all issues for a comic, ordered by issue number descending."""
    stmt = select(*ISSUES_COLUMNS).where(t_issues.c.ComicID == comic_id).order_by(t_issues.c.Int_IssueNumber.desc())
    return db.select_all_at_once(stmt)


def get_issue_row(issue_id):
    """Return ``(table, row)`` for one issue or live annual, in the series page's columns, or None."""
    row = db.select_one(select(*ISSUES_COLUMNS).where(t_issues.c.IssueID == str(issue_id)))
    if row is not None:
        return "issues", row
    row = db.select_one(
        select(*ANNUALS_COLUMNS).where(
            t_annuals.c.IssueID == str(issue_id),
            or_(t_annuals.c.Deleted.is_(None), t_annuals.c.Deleted != 1),
        )
    )
    return ("annuals", row) if row is not None else None


def get_annuals(comic_id):
    """Get all annuals for a comic."""
    return db.select_all(
        select(*ANNUALS_COLUMNS).where(
            t_annuals.c.ComicID == comic_id,
            or_(t_annuals.c.Deleted.is_(None), t_annuals.c.Deleted != 1),
        )
    )


def queue_issue(issue_id, audit_identity, *, conn=None):
    """Mark an existing issue as Wanted, optionally in a caller-owned transaction."""
    return update_obligation_intent(issue_id, audit_identity, intent="wanted", conn=conn).get("ok")


def unqueue_issue(issue_id, audit_identity, *, conn=None):
    """Mark an existing issue as Skipped."""
    return update_obligation_intent(issue_id, audit_identity, intent="skipped", conn=conn).get("ok")


_OBLIGATION_ENTITY_TYPES = {
    "issue": "issue",
    "want": "issue",
    "annual": "annual",
    "want_ann": "annual",
    "story_arc": "story_arc",
    "storyarc": "story_arc",
}


def normalize_obligation_entity_type(entity_type):
    """Map journal mode / search entity aliases onto issue, annual, or story_arc."""
    if entity_type in (None, ""):
        return None
    return _OBLIGATION_ENTITY_TYPES.get(str(entity_type).strip().lower())


def _first_row(stmt, conn=None):
    if conn is not None:
        row = conn.execute(stmt).fetchone()
        return dict(row._mapping) if row is not None else None
    return db.select_one(stmt)


def resolve_obligation_target(issue_id, entity_type=None, *, conn=None):
    """Resolve an obligation id to ``(table_name, entity_type)`` without inserting.

    Probe order when ``entity_type`` is omitted: issues rows that have a ComicID,
    then undeleted annuals, then storyarcs, then a leftover issues row, then a
    manga volume, which is searched and journaled as an issue. Phantoms
    from earlier re-wants have NULL ComicID, so they cannot steal an annual or
    arc that owns the same id.
    """
    from comicarr.app.manga.volumes import find_volume

    issue_id = str(issue_id)
    normalized = normalize_obligation_entity_type(entity_type)

    def _issues(*, require_comic_id):
        stmt = select(t_issues.c.IssueID).where(t_issues.c.IssueID == issue_id)
        if require_comic_id:
            stmt = stmt.where(t_issues.c.ComicID.is_not(None))
        return _first_row(stmt, conn) is not None

    def _annuals():
        stmt = select(t_annuals.c.IssueID).where(
            t_annuals.c.IssueID == issue_id,
            or_(t_annuals.c.Deleted.is_(None), t_annuals.c.Deleted != 1),
        )
        return _first_row(stmt, conn) is not None

    def _storyarcs():
        stmt = select(t_storyarcs.c.IssueArcID).where(t_storyarcs.c.IssueArcID == issue_id)
        return _first_row(stmt, conn) is not None

    def _volumes():
        return ("manga_volumes", "issue") if find_volume(issue_id, conn=conn) else None

    if normalized == "issue":
        return ("issues", "issue") if _issues(require_comic_id=True) else _volumes()
    if normalized == "annual":
        return ("annuals", "annual") if _annuals() else None
    if normalized == "story_arc":
        return ("storyarcs", "story_arc") if _storyarcs() else None

    if _issues(require_comic_id=True):
        return "issues", "issue"
    if _annuals():
        return "annuals", "annual"
    if _storyarcs():
        return "storyarcs", "story_arc"
    if _issues(require_comic_id=False):
        return "issues", "issue"
    return _volumes()


def update_obligation_intent(issue_id, audit_identity, *, intent, entity_type=None, only_from_status=None, conn=None):
    """Guarded UPDATE of Status (and AcquisitionIntent when the column exists).

    Never inserts. Story-arc rows have no AcquisitionIntent column yet (#984),
    so they receive Status only. Returns
    ``{"ok", "entity_type", "table", "status_kept"}``.

    ``only_from_status`` restricts the write to a row whose current Status is
    one of the given values. A row that exists with any other Status is left
    untouched and reported as ``ok`` False with ``status_kept`` True.
    """
    from comicarr.app.acquisition.models import AcquisitionIntent
    from comicarr.app.acquisition.policy import explicit_intent_values

    target = resolve_obligation_target(issue_id, entity_type, conn=conn)
    if target is None:
        return {"ok": False, "entity_type": None, "table": None, "status_kept": False}
    table_name, resolved_type = target
    if table_name == "manga_volumes":
        from comicarr.app.manga.volumes import want_volume

        changed = want_volume(issue_id, intent == "wanted", only_from_status=only_from_status, conn=conn)
        # Without the filter, a row left alone is a volume whose file is here.
        ok = changed or only_from_status is None
        return {
            "ok": ok,
            "entity_type": resolved_type if ok else None,
            "table": table_name if ok else None,
            "status_kept": not changed,
        }
    table = {"issues": t_issues, "annuals": t_annuals, "storyarcs": t_storyarcs}[table_name]
    values = explicit_intent_values(AcquisitionIntent(str(intent).lower()), audit_identity)
    if "AcquisitionIntent" not in table.c:
        values = {"Status": values["Status"]}
    pk = table.c.IssueArcID if table_name == "storyarcs" else table.c.IssueID
    stmt = update(table).where(pk == str(issue_id)).values(**values)
    if table_name == "annuals":
        stmt = stmt.where(or_(table.c.Deleted.is_(None), table.c.Deleted != 1))
    if only_from_status is not None:
        stmt = stmt.where(table.c.Status.in_(tuple(only_from_status)))

    def _run(connection):
        return connection.execute(stmt).rowcount

    if conn is not None:
        rowcount = _run(conn)
    else:
        with db.get_engine().begin() as connection:
            rowcount = _run(connection)
    ok = bool(rowcount)
    return {
        "ok": ok,
        "entity_type": resolved_type if ok else None,
        "table": table_name if ok else None,
        "status_kept": only_from_status is not None and not ok,
    }


def get_issue_status(issue_id):
    """Return ``(table, Status)`` for an issue or live annual, or None."""
    row = db.select_one(select(t_issues.c.Status).where(t_issues.c.IssueID == str(issue_id)))
    if row is not None:
        return "issues", row["Status"]
    row = db.select_one(
        select(t_annuals.c.Status).where(
            t_annuals.c.IssueID == str(issue_id),
            or_(t_annuals.c.Deleted.is_(None), t_annuals.c.Deleted != 1),
        )
    )
    return ("annuals", row["Status"]) if row is not None else None


def get_comic_status(comic_id):
    """Return a series' Status, or None when no series has this id."""
    row = db.select_one(select(t_comics.c.ComicID, t_comics.c.Status).where(t_comics.c.ComicID == str(comic_id)))
    return None if row is None else (row["Status"] or "")


def is_failed_add_placeholder(comic_id):
    """True when the row for ``comic_id`` is the placeholder a failed metadata
    fetch leaves behind (``importer`` names it "Fetch failed, ..."), so a new
    add should retry rather than report it as already in the library."""
    row = db.select_one(select(t_comics.c.ComicName).where(t_comics.c.ComicID == str(comic_id)))
    return row is not None and str(row["ComicName"] or "").startswith("Fetch failed")


def find_issue_status_target(issue_id, entity_type=None):
    """Resolve an issue id to its table ('issues' or 'annuals'), or None."""
    normalized = str(entity_type or "").strip().lower()
    if normalized not in ("", "issue", "annual"):
        return None
    if normalized in ("", "issue"):
        row = db.select_one(select(t_issues.c.IssueID).where(t_issues.c.IssueID == str(issue_id)))
        if row is not None or normalized == "issue":
            return "issues" if row is not None else None
    row = db.select_one(
        select(t_annuals.c.IssueID).where(
            t_annuals.c.IssueID == str(issue_id),
            or_(t_annuals.c.Deleted.is_(None), t_annuals.c.Deleted != 1),
        )
    )
    return "annuals" if row is not None else None


def set_issue_status(issue_id, status, audit_identity, *, table, conn=None, only_from_status=None):
    """Apply one operator status set to an issue or annual row.

    Wanted/Skipped/Ignored are explicit acquisition intent and dual-write both
    columns. Archived is fulfillment evidence, not intent, so it writes Status
    only — the same shape the folder rescan uses when it archives a missing file.
    ``only_from_status`` leaves a row with any other Status untouched.
    """
    if status == "Archived":
        values = {"Status": "Archived"}
    else:
        from comicarr.app.acquisition.models import AcquisitionIntent
        from comicarr.app.acquisition.policy import explicit_intent_values

        values = explicit_intent_values(AcquisitionIntent(str(status).lower()), audit_identity)
    target = {"issues": t_issues, "annuals": t_annuals}[table]
    stmt = update(target).where(target.c.IssueID == str(issue_id))
    if table == "annuals":
        stmt = stmt.where(or_(target.c.Deleted.is_(None), target.c.Deleted != 1))
    if only_from_status is not None:
        stmt = stmt.where(target.c.Status.in_(tuple(only_from_status)))
    return _update_one(stmt.values(**values), conn=conn)


# SQLite accepts 32,766 bind parameters per statement, and 999 before version 3.32.
_IDS_PER_QUERY = 900


def _id_batches(ids):
    return (ids[start : start + _IDS_PER_QUERY] for start in range(0, len(ids), _IDS_PER_QUERY))


def find_issue_status_targets(issue_ids, entity_type=None):
    """Resolve many issue ids to ``{id: table}``, in the order of ``resolve_obligation_target``.

    An issue of a series goes before an annual with the same id, and that before
    a leftover issues row without a series.
    """
    normalized = str(entity_type or "").strip().lower()
    annual_ids, regular_ids, leftover_ids = set(), set(), set()
    for ids in _id_batches([str(issue_id) for issue_id in issue_ids]):
        if normalized in ("", "annual"):
            rows = db.select_all(
                select(t_annuals.c.IssueID).where(
                    t_annuals.c.IssueID.in_(ids),
                    or_(t_annuals.c.Deleted.is_(None), t_annuals.c.Deleted != 1),
                )
            )
            annual_ids.update(row["IssueID"] for row in rows)
        if normalized in ("", "issue"):
            rows = db.select_all(select(t_issues.c.IssueID, t_issues.c.ComicID).where(t_issues.c.IssueID.in_(ids)))
            for row in rows:
                (leftover_ids if row["ComicID"] is None else regular_ids).add(row["IssueID"])
    return {
        **dict.fromkeys(leftover_ids, "issues"),
        **dict.fromkeys(annual_ids, "annuals"),
        **dict.fromkeys(regular_ids, "issues"),
    }


def set_issue_statuses(targets, status, audit_identity, only_from_status=None):
    """Apply one operator status to ``{id: table}`` in one transaction; return the ids written."""
    with db.get_engine().begin() as conn:
        # Sorted, so that two overlapping requests lock rows in the same order.
        return {
            issue_id
            for issue_id, table in sorted(targets.items())
            if set_issue_status(
                issue_id, status, audit_identity, table=table, conn=conn, only_from_status=only_from_status
            )
        }


def mark_issue_failed(issue_id):
    """Mark an issue or annual Failed without ever inserting a row.

    The failed-download handler names an issue by id only. An upsert into
    ``issues`` inserted a phantom row with no series when the id belonged to
    an annual, and left the annual itself at Snatched (#969).
    """
    table = find_issue_status_target(issue_id)
    if table is None:
        return False
    target = {"issues": t_issues, "annuals": t_annuals}[table]
    return _update_one(update(target).where(target.c.IssueID == str(issue_id)).values(Status="Failed"))


def get_issue_file_state(issue_id, *, annual=False):
    """Status, Location and ComicSize of an issue, annual or manga chapter row."""
    table = t_annuals if annual else t_issues
    return db.select_one(select(table.c.Status, table.c.Location, table.c.ComicSize).where(table.c.IssueID == issue_id))


def mark_issue_downloaded(issue_id, location, *, annual=False):
    """Record that the file for an issue, annual or manga chapter is in the library."""
    values = {"Status": "Downloaded", "Location": location}
    key = {"IssueID": issue_id}
    if annual:
        db.upsert("annuals", values, key)
    else:
        db.upsert("issues", values, key)


def get_wanted_issues(limit=None, offset=None, search=None, comic_id=None):
    """Get all wanted issues joined with comic info.

    When ``search`` is set, ComicName and Issue_Number are matched with a
    case-insensitive substring filter *before* pagination so the page total,
    has_more flag, and returned rows all describe the same filtered set.
    """
    stmt = (
        select(
            t_comics.c.ComicName,
            t_comics.c.ComicYear,
            t_comics.c.ComicVersion,
            t_comics.c.Type.label("BookType"),
            t_comics.c.ComicPublisher,
            t_comics.c.PublisherImprint,
            t_issues.c.Issue_Number,
            t_issues.c.IssueName,
            t_issues.c.ReleaseDate,
            t_issues.c.IssueDate,
            t_issues.c.DigitalDate,
            t_issues.c.Status,
            t_issues.c.ComicID,
            t_issues.c.IssueID,
            t_issues.c.DateAdded,
            t_comics.c.ContentType,
            t_comics.c.ContentKindSetBy,
        )
        .select_from(t_comics.join(t_issues, t_comics.c.ComicID == t_issues.c.ComicID))
        .where(t_issues.c.Status == "Wanted")
    )
    if comic_id is not None and str(comic_id).strip():
        stmt = stmt.where(t_issues.c.ComicID == str(comic_id).strip())
    if search and str(search).strip():
        pattern = "%%%s%%" % str(search).strip().lower()
        stmt = stmt.where(
            or_(
                t_comics.c.ComicName.ilike(pattern),
                t_issues.c.Issue_Number.ilike(pattern),
            )
        )
    if limit is not None:
        # A filter needs the rows, or SQLite's choice of index for that one series.
        filtered = any(value is not None and str(value).strip() for value in (search, comic_id))
        count_stmt = None if filtered else _count_wanted_issues()
        return paginated_query(stmt, limit=limit, offset=offset, count_stmt=count_stmt)
    return db.select_all_at_once(stmt)


def _count_wanted_issues():
    """Count what an unfiltered :func:`get_wanted_issues` lists, without reading the issues."""
    return (
        select(func.count())
        .select_from(t_comics.join(t_issues, t_comics.c.ComicID == t_issues.c.ComicID))
        .where(db.wanted_issues())
    )


def get_wanted_storyarc_issues():
    """Get wanted story arc issues."""
    return db.select_all(
        select(
            t_storyarcs.c.StoryArc,
            t_storyarcs.c.StoryArcID,
            t_storyarcs.c.IssueArcID,
            t_storyarcs.c.ComicName,
            t_storyarcs.c.IssueNumber,
            t_storyarcs.c.IssueName,
            t_storyarcs.c.ReleaseDate,
            t_storyarcs.c.IssueDate,
            t_storyarcs.c.DigitalDate,
            t_storyarcs.c.Status,
            t_storyarcs.c.ComicID,
            t_storyarcs.c.IssueID,
            t_storyarcs.c.DateAdded,
        ).where(t_storyarcs.c.Status == "Wanted")
    )


def get_wanted_annuals():
    """Get wanted annuals joined with comic info."""
    return db.select_all(
        select(
            t_annuals.c.ReleaseComicName.label("ComicName"),
            t_comics.c.ComicYear,
            t_comics.c.ComicVersion,
            t_comics.c.Type.label("BookType"),
            t_comics.c.ComicPublisher,
            t_comics.c.PublisherImprint,
            t_comics.c.ComicName.label("SeriesName"),
            t_annuals.c.Issue_Number.label("Issue_Number"),
            t_annuals.c.IssueName,
            t_annuals.c.ReleaseDate,
            t_annuals.c.IssueDate,
            t_annuals.c.DigitalDate,
            t_annuals.c.Status,
            t_annuals.c.ComicID,
            t_annuals.c.IssueID,
            t_annuals.c.ReleaseComicID.label("SeriesComicID"),
            t_annuals.c.DateAdded,
        )
        .select_from(t_comics.join(t_annuals, t_comics.c.ComicID == t_annuals.c.ComicID))
        .where(t_annuals.c.Deleted != 1)
        .where(t_annuals.c.Status == "Wanted")
    )


def get_latest_search_items_by_entity_ids(entity_ids):
    """Return the latest search run item per entity id (live-and-sticky annotation).

    "Latest" is the most recently updated ``acquisition_run_items`` row for
    ``command_kind='search'`` on entity types ``issue`` / ``annual``. A closed
    run keeps annotating until a newer run supersedes that entity. Membership
    of Wanted is not decided here — callers only attach fields.
    """
    ids = []
    seen = set()
    for raw in entity_ids or []:
        entity_id = str(raw).strip() if raw is not None else ""
        if not entity_id or entity_id in seen:
            continue
        seen.add(entity_id)
        ids.append(entity_id)
    latest = {}
    for batch in _id_batches(ids):
        latest.update(_latest_search_items(batch))
    return latest


def _latest_search_items(ids):
    row_number = func.row_number(type_=Integer).over(
        partition_by=(
            t_acquisition_run_items.c.entity_type,
            t_acquisition_run_items.c.entity_id,
        ),
        order_by=(
            t_acquisition_run_items.c.updated_at.desc(),
            t_acquisition_run_items.c.item_id.desc(),
        ),
    )
    ranked = (
        select(
            t_acquisition_run_items.c.item_id,
            t_acquisition_run_items.c.run_id,
            t_acquisition_run_items.c.entity_type,
            t_acquisition_run_items.c.entity_id,
            t_acquisition_run_items.c.state,
            t_acquisition_run_items.c.attempt_count,
            t_acquisition_run_items.c.reason,
            t_acquisition_run_items.c.updated_at,
            t_acquisition_run_items.c.completed_at,
            row_number.label("rn"),
        )
        .where(t_acquisition_run_items.c.command_kind == "search")
        .where(t_acquisition_run_items.c.entity_type.in_(("issue", "annual")))
        .where(t_acquisition_run_items.c.entity_id.in_(ids))
        .subquery()
    )
    rows = db.select_all_at_once(select(ranked).where(ranked.c.rn == 1))
    latest = {}
    for row in rows:
        latest[str(row["entity_id"])] = {
            "state": row["state"],
            "attempt_count": int(row["attempt_count"] or 0),
            "reason": row["reason"],
            "run_id": row["run_id"],
            "entity_type": row["entity_type"],
            "updated_at": row["updated_at"],
            "completed_at": row["completed_at"],
        }
    return latest


# SQLite before 3.32 accepts 999 bind parameters per statement; 100 groups
# with distinct volumes bind about 900.
_FILE_READ_BATCH_GROUPS = 100


def _legacy_volume_key(volume):
    """Legacy rows stored a missing volume as NULL or the string "None"; both share one file list."""
    return None if volume == "None" else volume


def _database_resolved_page_group(group_key_expr, batch_keys, volume_conditions):
    """Index into ``batch_keys`` for each file row, decided by the database's own collation rather than Python."""
    return case(
        *(
            (and_(group_key_expr == key, volume_conditions[volume]), index)
            for index, (key, volume) in enumerate(batch_keys)
        )
    )


IMPORT_BUCKETS = ("needs_pick", "confident", "ignored")


def _like_escape(text):
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _import_bucket_having(ir, bucket, threshold):
    """Group-level split of the review queue: a confident group has a suggestion at or above the bar."""
    confident = and_(
        func.min(ir.c.SuggestedComicID).is_not(None),
        func.coalesce(func.avg(ir.c.MatchConfidence), 0) >= threshold,
    )
    if bucket == "confident":
        return confident
    if bucket == "needs_pick":
        return ~confident
    return None


def get_import_pending(limit=50, offset=0, include_ignored=False, bucket=None, threshold=80, search=None):
    """Get pending import files grouped by DynamicName/Volume with pagination.

    ``bucket`` narrows the page to one tab of the review queue: ``needs_pick``
    and ``confident`` split the groups that are not ignored by whether their
    suggestion clears ``threshold`` (the auto-import bar), and ``ignored`` lists
    ignored files. ``summary.buckets`` always carries all three counts.
    """
    ir = t_importresults
    group_key_expr = func.coalesce(
        func.nullif(ir.c.DynamicName, ""),
        func.nullif(ir.c.ComicName, ""),
        ir.c.impID,
    )
    if bucket not in IMPORT_BUCKETS:
        bucket = None
    is_ignored = ir.c.IgnoreFile == 1
    not_ignored = (ir.c.IgnoreFile.is_(None)) | (ir.c.IgnoreFile == 0)

    pending_conds = [
        (ir.c.WatchMatch.is_(None)) | (ir.c.WatchMatch.like("C%")),
        ir.c.Status != "Imported",
    ]
    text = (search or "").strip()
    if text:
        pattern = "%" + _like_escape(text) + "%"
        pending_conds.append(
            or_(
                ir.c.ComicName.ilike(pattern, escape="\\"),
                ir.c.ComicFilename.ilike(pattern, escape="\\"),
                ir.c.SuggestedComicName.ilike(pattern, escape="\\"),
            )
        )
    base_conds = list(pending_conds)
    if bucket == "ignored":
        base_conds.append(is_ignored)
    elif bucket is not None or not include_ignored:
        base_conds.append(not_ignored)
    having = _import_bucket_having(ir, bucket, threshold)

    group_count_subq = (
        select(group_key_expr.label("GroupKey"), ir.c.Volume, func.count().label("FileCount"))
        .where(*base_conds)
        .group_by(group_key_expr, ir.c.Volume)
    )
    if having is not None:
        group_count_subq = group_count_subq.having(having)
    group_count_subq = group_count_subq.subquery()
    count_stmt = select(func.count(), func.coalesce(func.sum(group_count_subq.c.FileCount), 0)).select_from(
        group_count_subq
    )

    confident_flag = case((_import_bucket_having(ir, "confident", threshold), 1), else_=0)
    bucket_subq = (
        select(confident_flag.label("Confident"))
        .where(*pending_conds, not_ignored)
        .group_by(group_key_expr, ir.c.Volume)
        .subquery()
    )
    bucket_stmt = select(
        func.count(),
        func.coalesce(func.sum(bucket_subq.c.Confident), 0),
    ).select_from(bucket_subq)
    ignored_subq = (
        select(group_key_expr.label("GroupKey")).where(*pending_conds, is_ignored).group_by(group_key_expr, ir.c.Volume)
    ).subquery()
    ignored_stmt = select(func.count()).select_from(ignored_subq)
    with db.get_engine().connect() as conn:
        total, file_total = conn.execute(count_stmt).one()
        open_groups, confident_groups = conn.execute(bucket_stmt).one()
        ignored_groups = conn.execute(ignored_stmt).scalar() or 0
    total = int(total or 0)
    file_total = int(file_total or 0)
    buckets = {
        "needs_pick": int(open_groups or 0) - int(confident_groups or 0),
        "confident": int(confident_groups or 0),
        "ignored": int(ignored_groups),
    }

    group_stmt = (
        select(
            group_key_expr.label("GroupKey"),
            func.min(ir.c.ComicName).label("ComicName"),
            ir.c.Volume.label("Volume"),
            func.min(ir.c.ComicYear).label("ComicYear"),
            func.min(ir.c.Status).label("Status"),
            func.min(ir.c.SRID).label("SRID"),
            func.min(ir.c.ComicID).label("ComicID"),
            func.min(ir.c.SuggestedComicID).label("SuggestedComicID"),
            func.min(ir.c.SuggestedComicName).label("SuggestedComicName"),
            func.count().label("FileCount"),
        )
        .where(*base_conds)
        .group_by(group_key_expr, ir.c.Volume)
    )
    if having is not None:
        group_stmt = group_stmt.having(having)
    group_stmt = group_stmt.order_by(func.min(ir.c.ComicName)).limit(limit).offset(offset)
    results = db.select_all(group_stmt)

    files_by_group = {}
    page_keys = list(dict.fromkeys((row["GroupKey"], _legacy_volume_key(row["Volume"])) for row in results))
    # MySQL collations can make the legacy "None" predicate overlap a distinct
    # NULL group (e.g. volume "none"). Keep those reads independent so a file
    # can belong to both legacy lists.
    batch_size = 1 if db.get_dialect() == "mysql" else _FILE_READ_BATCH_GROUPS
    for start in range(0, len(page_keys), batch_size):
        batch_keys = page_keys[start : start + batch_size]
        keys_by_volume = {}
        for group_key, volume in batch_keys:
            keys_by_volume.setdefault(volume, set()).add(group_key)
        page_conditions = []
        volume_conditions = {}
        for volume, group_keys in keys_by_volume.items():
            volume_condition = (
                or_(ir.c.Volume.is_(None), ir.c.Volume == "None") if volume is None else ir.c.Volume == volume
            )
            volume_conditions[volume] = volume_condition
            key_condition = group_key_expr.in_(sorted(key for key in group_keys if key is not None))
            if None in group_keys:
                key_condition = or_(key_condition, group_key_expr.is_(None))
            page_conditions.append(and_(key_condition, volume_condition))
        page_group = _database_resolved_page_group(group_key_expr, batch_keys, volume_conditions)
        files_stmt = (
            select(
                page_group.label("PageGroup"),
                ir.c.impID,
                ir.c.ComicFilename,
                ir.c.ComicLocation,
                ir.c.IssueNumber,
                ir.c.ComicYear,
                ir.c.Status,
                ir.c.IgnoreFile,
                ir.c.MatchConfidence,
                ir.c.SuggestedComicID,
                ir.c.SuggestedComicName,
                ir.c.SuggestedIssueID,
                ir.c.MatchSource,
            )
            .where(*base_conds, or_(*page_conditions))
            .order_by(ir.c.ComicFilename)
        )
        for file_row in db.select_all(files_stmt):
            key = batch_keys[file_row["PageGroup"]]
            files_by_group.setdefault(key, []).append(file_row)

    imports = []
    for result in results:
        dynamic_name = result["GroupKey"]
        volume = result["Volume"]

        files = files_by_group.get((dynamic_name, _legacy_volume_key(volume)), [])

        file_list = []
        for f in files:
            file_list.append(
                {
                    "impID": f["impID"],
                    "ComicFilename": f["ComicFilename"],
                    "ComicLocation": f["ComicLocation"],
                    "IssueNumber": f["IssueNumber"],
                    "ComicYear": f["ComicYear"],
                    "Status": f["Status"],
                    "IgnoreFile": f["IgnoreFile"] or 0,
                    "MatchConfidence": f["MatchConfidence"],
                    "SuggestedComicID": f["SuggestedComicID"],
                    "SuggestedComicName": f["SuggestedComicName"],
                    "SuggestedIssueID": f["SuggestedIssueID"],
                    "MatchSource": f["MatchSource"],
                }
            )

        confidences = [f["MatchConfidence"] for f in file_list if f["MatchConfidence"] is not None]
        avg_confidence = sum(confidences) // len(confidences) if confidences else None

        imports.append(
            {
                "DynamicName": dynamic_name,
                "ComicName": result["ComicName"],
                "Volume": volume,
                "ComicYear": result["ComicYear"],
                "FileCount": result["FileCount"],
                "Status": result["Status"],
                "SRID": result["SRID"],
                "ComicID": result["ComicID"],
                "MatchConfidence": avg_confidence,
                "SuggestedComicID": result["SuggestedComicID"],
                "SuggestedComicName": result["SuggestedComicName"],
                "files": file_list,
            }
        )

    return {
        "imports": imports,
        "pagination": {
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": (offset + limit) < total,
        },
        "summary": {
            "group_count": total,
            "file_count": file_total,
            "buckets": buckets,
        },
    }


def get_import_row(imp_id):
    """Get one raw import row by impID."""
    return db.select_one(select(t_importresults).where(t_importresults.c.impID == imp_id))


def update_import_issue_number(imp_id, issue_number):
    """Update editable file-level import metadata."""
    db.upsert("importresults", {"IssueNumber": issue_number}, {"impID": imp_id})


def ignore_import(imp_id, ignore=True):
    """Mark an import file as ignored or unignored."""
    db.upsert("importresults", {"IgnoreFile": 1 if ignore else 0}, {"impID": imp_id})


def delete_import(imp_id):
    """Delete an import record."""
    with db.get_engine().begin() as conn:
        conn.execute(delete(t_importresults).where(t_importresults.c.impID == imp_id))


def list_comics_full():
    """List all comics with all columns, ordered by sort name.

    Used by the legacy REST /comics endpoint which returns every column.
    """
    return db.select_all(select(t_comics).order_by(t_comics.c.ComicSortName))


def get_comic_full(comic_id):
    """Get a single comic with all columns."""
    return db.select_all(select(t_comics).where(t_comics.c.ComicID == comic_id))


def get_issues_full(comic_id):
    """Get all issues for a comic with all columns."""
    return db.select_all(select(t_issues).where(t_issues.c.ComicID == comic_id))


def get_issue_full(comic_id, issue_id):
    """Get a single issue by comic and issue ID, all columns."""
    return db.select_all(select(t_issues).where(t_issues.c.ComicID == comic_id).where(t_issues.c.IssueID == issue_id))
