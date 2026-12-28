#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Owned and grabbed manga volumes (ADR-0004: volumes are not issues).

A volume grab is recorded Snatched; the volume file landing records it
Downloaded with its Location. The chapters a Downloaded volume contains then
read as Covered (``ledger.apply_volume_coverage``), and the volume leaves the
blended search frontier (#1278). Which chapters each volume holds is worked
out in ``coverage``; an operator can correct it by saying which chapter a
volume ends at (``set_volume_end``).
"""

import datetime

from sqlalchemy import and_, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from comicarr.app.common.utilities import chunker
from comicarr.app.core import db
from comicarr.app.core.tables import issues, manga_volumes
from comicarr.app.manga.ledger import normalize_volume_number, volume_id

SNATCHED = "Snatched"
DOWNLOADED = "Downloaded"
# Statuses a later Snatched must not overwrite: the file is already here.
_PLACED = frozenset({DOWNLOADED, "Archived"})
# Statuses whose volume covers its chapters.
COVERING = _PLACED

# Rescans record every volume file, including those already in the library.
_FILE_INSERT = sqlite_insert(manga_volumes)
_RECORD_FILE = _FILE_INSERT.on_conflict_do_update(
    index_elements=["VolumeID"],
    set_={
        "Status": _FILE_INSERT.excluded.Status,
        "Location": _FILE_INSERT.excluded.Location,
        # Read UTC after any writer lock wait, when the update actually runs.
        "updated_at": func.strftime("%Y-%m-%dT%H:%M:%S+00:00", "now"),
    },
)


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _insert_if_absent(dialect):
    if dialect == "postgresql":
        return pg_insert(manga_volumes).on_conflict_do_nothing(index_elements=["VolumeID"])
    if dialect == "sqlite":
        return sqlite_insert(manga_volumes).on_conflict_do_nothing(index_elements=["VolumeID"])
    return insert(manga_volumes).prefix_with("IGNORE")


def record_volume(comic_id, volume_number, status, location=None):
    """Record a volume's status; return its VolumeID, or None for no volume."""
    number = normalize_volume_number(volume_number)
    identity = volume_id(comic_id, number)
    if identity is None:
        return None
    with db.get_engine().begin() as conn:
        row = {
            "VolumeID": identity,
            "ComicID": comic_id,
            "VolumeNumber": number,
            "Status": status,
            "Location": location,
            "updated_at": _now(),
        }
        if conn.dialect.name == "sqlite" and status == DOWNLOADED and location is not None:
            conn.execute(_RECORD_FILE, row)
            return identity

        # Insert-if-absent in one statement, so a grab and a post-process
        # racing on the same volume cannot both try to create it.
        created = conn.execute(_insert_if_absent(conn.dialect.name).values(**row)).rowcount
        if created:
            return identity
        values = {"Status": status, "updated_at": _now()}
        if location is not None:
            values["Location"] = location
        predicate = manga_volumes.c.VolumeID == identity
        if status == SNATCHED:
            # The database applies the guard to the current row: a later grab
            # never un-owns a volume whose file is already here.
            predicate = and_(predicate, manga_volumes.c.Status.notin_(sorted(_PLACED)))
        conn.execute(update(manga_volumes).where(predicate).values(**values))
    return identity


def volume_states(comic_id):
    """``{volume number: status}`` for every recorded volume of a series."""
    if not comic_id:
        return {}
    rows = db.select_all(
        select(manga_volumes.c.VolumeNumber, manga_volumes.c.Status).where(
            and_(manga_volumes.c.ComicID == str(comic_id))
        )
    )
    return {row["VolumeNumber"]: row["Status"] for row in rows or ()}


def covering_volumes(states):
    """The volume numbers whose chapters read as Covered."""
    return {number for number, status in (states or {}).items() if status in COVERING}


def volume_rows(comic_id):
    """Every recorded volume row of a series, with any operator-set end chapter."""
    if not comic_id:
        return []
    rows = db.select_all(
        select(
            manga_volumes.c.VolumeNumber,
            manga_volumes.c.Status,
            manga_volumes.c.Location,
            manga_volumes.c.LastChapter,
        ).where(manga_volumes.c.ComicID == str(comic_id))
    )
    return [dict(row) for row in rows or ()]


def covered_chapter_ids_for_series(comic_ids):
    """Batch volume metadata for Wanted scans, keeping one chapter roster in memory at a time."""
    ids = list(dict.fromkeys(str(comic_id) for comic_id in comic_ids if comic_id))
    covered = set()
    # MySQL can match different spellings of a series ID under its collation.
    # Keep its per-series lookups so Python grouping never splits those rows.
    if len(ids) <= 1 or db.get_dialect() == "mysql":
        for comic_id in ids:
            covered.update(covered_chapter_ids(comic_id))
        return covered

    volumes = select(
        manga_volumes.c.ComicID,
        manga_volumes.c.VolumeNumber,
        manga_volumes.c.Status,
        manga_volumes.c.LastChapter,
    )
    for batch in chunker(ids, 32):
        by_series = {}
        # Even unowned volumes can set a boundary for an owned volume.
        for row in db.select_all(volumes.where(manga_volumes.c.ComicID.in_(batch))):
            by_series.setdefault(row["ComicID"], []).append(row)
        for comic_id, rows in by_series.items():
            covered.update(covered_chapter_ids(comic_id, rows=rows))
    return covered


def covered_chapter_ids(comic_id, *, rows=None):
    """Find chapters in owned volumes using the series' full chapter roster."""
    from comicarr.app.manga.coverage import volume_ranges

    if rows is None:
        rows = volume_rows(comic_id)
    owned = covering_volumes({row["VolumeNumber"]: row["Status"] for row in rows})
    if not owned:
        return set()
    chapters = db.select_all(
        select(issues.c.IssueID, issues.c.ChapterNumber, issues.c.VolumeNumber).where(issues.c.ComicID == comic_id)
    )
    ranges = volume_ranges(chapters, rows)
    return {issue_id for number in owned for issue_id in ranges.get(number, {}).get("chapters", ())}


# The Status of a row that only carries an operator's end chapter for a
# volume the library neither owns nor has grabbed.
NOT_OWNED = ""

# The operator does not want this volume: no search looks for it.
IGNORED = "Ignored"


def find_volume(identity, *, conn=None):
    """The recorded row of one volume, or None."""
    stmt = select(manga_volumes).where(manga_volumes.c.VolumeID == str(identity))
    if conn is None:
        return db.select_one(stmt)
    row = conn.execute(stmt).fetchone()
    return None if row is None else dict(row._mapping)


def want_volume(identity, wanted, *, only_from_status=None, conn=None):
    """Let the searches look for a recorded volume again, or stop them; return whether a row changed.

    A volume whose file is here keeps its status either way.
    """
    stmt = (
        update(manga_volumes)
        .where(manga_volumes.c.VolumeID == str(identity), manga_volumes.c.Status.notin_(sorted(_PLACED)))
        .values(Status=NOT_OWNED if wanted else IGNORED, updated_at=_now())
    )
    if only_from_status is not None:
        stmt = stmt.where(manga_volumes.c.Status.in_(tuple(only_from_status)))
    if conn is not None:
        return bool(conn.execute(stmt).rowcount)
    with db.get_engine().begin() as connection:
        return bool(connection.execute(stmt).rowcount)


def set_volume_end(comic_id, volume_number, last_chapter):
    """Record the chapter an operator says a volume ends at; None clears it.

    Ownership is untouched. Raises ValueError for a value that is not a
    volume or a chapter number.
    """
    number = normalize_volume_number(volume_number)
    identity = volume_id(comic_id, number)
    if identity is None:
        raise ValueError("not a volume number")
    if last_chapter in (None, ""):
        end = None
    else:
        try:
            value = float(str(last_chapter).strip())
        except ValueError as e:
            raise ValueError("the last chapter must be a number") from e
        if value <= 0:
            raise ValueError("the last chapter must be above zero")
        end = format(value, "g")
    with db.get_engine().begin() as conn:
        conn.execute(
            _insert_if_absent(conn.dialect.name).values(
                VolumeID=identity,
                ComicID=str(comic_id),
                VolumeNumber=number,
                Status=NOT_OWNED,
                updated_at=_now(),
            )
        )
        conn.execute(
            update(manga_volumes).where(manga_volumes.c.VolumeID == identity).values(LastChapter=end, updated_at=_now())
        )
    return end


def owned_chapter_count(comic_id):
    """Chapters the library holds: their own file, or inside an owned volume.

    This is the series page's Have plus In a volume. It reads the same
    ``coverage.volume_ranges``, so a chapter MangaDex never tagged with a
    volume (or a placeholder chapter) counts once an owned volume's range
    holds it, and it keeps ``ledger.apply_volume_coverage``'s exceptions: a
    grab under way and an explicit Skipped or Ignored stay on the chapter.
    """
    from comicarr.app.acquisition.models import AcquisitionIntent
    from comicarr.app.acquisition.policy import project_legacy_state
    from comicarr.app.manga import coverage

    chapters = db.select_all(
        select(
            issues.c.IssueID,
            issues.c.Status,
            issues.c.AcquisitionIntent,
            issues.c.ChapterNumber,
            issues.c.VolumeNumber,
        ).where(issues.c.ComicID == str(comic_id))
    )
    rows = volume_rows(comic_id)
    ranges = coverage.volume_ranges(chapters, rows)
    owned = covering_volumes({row["VolumeNumber"]: row["Status"] for row in rows})
    covered = {identity for volume in owned for identity in ranges.get(volume, {}).get("chapters", ())}
    have = 0
    for row in chapters or ():
        state = project_legacy_state(row.get("AcquisitionIntent"), row.get("Status"))
        if state.fulfillment.is_owned:
            have += 1
        elif state.fulfillment.is_in_flight or state.intent in {AcquisitionIntent.SKIPPED, AcquisitionIntent.IGNORED}:
            continue
        elif row.get("IssueID") in covered:
            have += 1
    return have


def recount_have(comic_id):
    """Store a manga series' ``Have`` (the library list's count) and return it."""
    if not comic_id:
        return None
    have = owned_chapter_count(comic_id)
    db.upsert("comics", {"Have": have}, {"ComicID": str(comic_id)})
    return have


def recount_series_with_volumes():
    """Recount ``Have`` for every series that holds a volume. Called once at startup.

    Counts stored before volumes counted toward ``Have`` stay wrong until the
    series is next refreshed, which can be days away; this corrects them on
    the first start after an upgrade. Returns how many series it recounted.
    """
    rows = db.select_all(select(manga_volumes.c.ComicID).where(manga_volumes.c.Status.in_(sorted(COVERING))).distinct())
    for row in rows or ():
        recount_have(row["ComicID"])
    return len(rows or ())


def series_view(comic_id, projected_issues):
    """Volumes, chapter coverage and progress for a manga series page.

    Returns ``(issues, volumes, progress)``. Each chapter row gains
    ``holdingVolume`` (the volume it falls in) and ``holdingEstimated``; a
    chapter inside a placed volume reads Covered, the same coverage search
    skips.
    """
    from comicarr.app.manga import coverage
    from comicarr.app.manga.ledger import apply_volume_coverage

    rows = {row["VolumeNumber"]: row for row in volume_rows(comic_id)}
    ranges = coverage.volume_ranges(projected_issues, rows.values())
    owned = covering_volumes({number: row["Status"] for number, row in rows.items()})

    holding = {identity: volume for volume, entry in ranges.items() for identity in entry["chapters"]}
    containment = {volume: set(ranges[volume]["chapters"]) for volume in owned if volume in ranges}
    issues = apply_volume_coverage(projected_issues, owned, containment)
    for row in issues:
        volume = holding.get(row.get("id"))
        row["holdingVolume"] = volume
        row["holdingEstimated"] = volume is not None and ranges[volume]["source"] == coverage.ESTIMATED

    volumes = []
    # Newest first, like the chapter list. A recorded volume outside the
    # numbered run (a "1.5") is still listed, with unknown contents.
    for number in [*reversed(ranges), *(number for number in rows if number not in ranges)]:
        entry = ranges.get(number) or {"first": None, "last": None, "source": None}
        row = rows.get(number) or {}
        volumes.append(
            {
                "number": number,
                "firstChapter": None if entry["first"] is None else format(entry["first"], "f"),
                "lastChapter": None if entry["last"] is None else format(entry["last"], "f"),
                "rangeSource": entry["source"],
                "owned": number in owned,
                "inFlight": row.get("Status") == SNATCHED,
                "ignored": row.get("Status") == IGNORED,
                "location": row.get("Location") if number in owned else None,
            }
        )
    return issues, volumes, _progress(issues, volumes)


def _progress(issues, volumes):
    """Counts for the series header, and the chapter run as coloured segments."""
    chapters = []
    for row in issues:
        try:
            number = float(row.get("chapterNumber"))
        except (TypeError, ValueError):
            continue
        if row.get("covered"):
            kind = "volume"
        elif row.get("owned"):
            kind = "chapter"
        elif row.get("inFlight"):
            kind = "inFlight"
        elif row.get("monitored"):
            kind = "wanted"
        else:
            kind = "notWanted"
        chapters.append((number, kind))
    chapters.sort()
    latest_held = max((number for number, kind in chapters if kind in ("volume", "chapter")), default=None)
    segments = []
    for number, kind in chapters:
        # A hole below the highest chapter you have, wanted or not.
        if kind in ("wanted", "notWanted") and latest_held is not None and number < latest_held:
            kind = "gap"
        if segments and segments[-1]["kind"] == kind:
            segments[-1]["to"] = format(number, "g")
            segments[-1]["count"] += 1
        else:
            segments.append({"kind": kind, "from": format(number, "g"), "to": format(number, "g"), "count": 1})
    return {
        "volumesTotal": len(volumes),
        "volumesOwned": sum(1 for volume in volumes if volume["owned"]),
        "volumesEstimated": sum(1 for volume in volumes if volume["rangeSource"] == "estimated"),
        "chaptersOwned": sum(segment["count"] for segment in segments if segment["kind"] == "chapter"),
        "chaptersGap": sum(segment["count"] for segment in segments if segment["kind"] == "gap"),
        "segments": segments,
    }
