#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""SQLAlchemy Core projections owned by the dashboard domain."""

from sqlalchemy import case, func, select

from comicarr.app.common.series_kind import comic_sql_clause, magazine_sql_clause, manga_sql_clause
from comicarr.app.core import db
from comicarr.app.core.tables import activity_events
from comicarr.app.core.tables import comics as t_comics


def get_recent_activity(cutoff, limit=10):
    """Return a bounded newest-first narrative preview at an inclusive cutoff.

    Ordered time slice of ``activity_events`` only — never a count, group, or
    status filter over the narrative table (Activity Center ADR authority rule;
    docs/architecture/dashboard-spec.md §3.4). Failures that never reached
    ``t_snatched`` appear here the same way successes do.
    """
    stmt = (
        select(activity_events)
        .where(activity_events.c.created_at >= cutoff)
        .order_by(
            activity_events.c.created_at.desc(),
            activity_events.c.event_id.desc(),
        )
        .limit(int(limit))
    )
    return db.select_all(stmt)


def get_library_stats():
    """Read all active library counts from one snapshot, grouped by content kind."""
    c = t_comics.c
    manga = manga_sql_clause(c.ComicID, c.ContentType, c.ContentKindSetBy)
    comic = comic_sql_clause(c.ComicID, c.ContentType, c.ContentKindSetBy)
    # Magazines are a subset of comics. A NULL ContentType on a comic still
    # counts as a comic. Rows matching neither clause contribute only to totals.
    kind = case(
        (manga, "manga"),
        (comic, case((magazine_sql_clause(c.ContentType), "magazine"), else_="comic")),
    ).label("kind")
    rows = db.select_all(
        select(
            kind,
            func.count().label("series"),
            func.coalesce(func.sum(c.Have), 0).label("have"),
            func.coalesce(func.sum(c.Total), 0).label("total"),
        )
        .where(c.Status != "Paused")
        .group_by("kind")
    )
    stats = {
        "total_series": sum(row["series"] for row in rows),
        "total_issues": sum(row["have"] for row in rows),
        "total_expected": sum(row["total"] for row in rows),
    }
    by_kind = {row["kind"]: row for row in rows}
    for name in ("manga", "comic", "magazine"):
        row = by_kind.get(name, {})
        for field in ("series", "have", "total"):
            stats[f"{name}_{field}"] = row.get(field, 0)
    return stats
