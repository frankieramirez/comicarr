#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""
Dashboard domain service — panel-scoped reads for the home dashboard.

Each panel owns its own read. A read that cannot be answered **raises**
rather than returning a default: the client renders that one panel as
unavailable with its own retry, and its neighbours still render. An empty
panel and a broken panel must never look alike — see §5 of
``docs/architecture/dashboard-spec.md``.
"""

from datetime import datetime, timedelta

from comicarr.app.common.library_roots import library_scan_dir
from comicarr.app.core import runtime
from comicarr.app.dashboard import queries as dashboard_queries
from comicarr.app.storyarcs import service as storyarcs_service

RECENT_ACTIVITY_DAYS = 30

RECENT_ACTIVITY_PREVIEW_LIMIT = 5
UPCOMING_PREVIEW_LIMIT = 6


def recent_activity_cutoff(now=None):
    """Return the inclusive cutoff for the dashboard's bounded activity preview."""
    return (now or datetime.now()) - timedelta(days=RECENT_ACTIVITY_DAYS)


def _percentage(part, whole):
    """Return ``part`` of ``whole`` as a one-decimal percentage, or 0 when unknowable."""
    return round(part / whole * 100, 1) if whole > 0 else 0


def get_library_panel():
    """Return the library aggregates behind the dashboard's KPI strip."""
    stats = dashboard_queries.get_library_stats()
    stats["completion_pct"] = _percentage(stats["total_issues"], stats["total_expected"])
    stats["manga_completion_pct"] = _percentage(stats["manga_have"], stats["manga_total"])
    return {"stats": stats}


def get_activity_panel():
    """Return the bounded narrative activity preview and the window it covers.

    Source is the narrative stream (``activity_events``), not ``t_snatched`` —
    so a failed attempt that never reached the snatched table still appears.
    """
    cutoff = recent_activity_cutoff().strftime("%Y-%m-%d %H:%M:%S")
    return {
        "events": dashboard_queries.get_recent_activity(cutoff, limit=RECENT_ACTIVITY_PREVIEW_LIMIT) or [],
        "days": RECENT_ACTIVITY_DAYS,
    }


def get_upcoming_panel(today=None):
    """Return this week's releases for series already in the library; ``today`` is the reader's own date."""
    from comicarr.app.weekly.service import reader_day

    releases = storyarcs_service.get_upcoming(
        include_downloaded=True, preview_limit=UPCOMING_PREVIEW_LIMIT, today=reader_day(today)
    )
    return {"releases": releases}


def _is_configured_path(value):
    """Return whether a configured library directory is a usable, non-empty path."""
    return isinstance(value, str) and bool(value.strip())


def get_scan_targets():
    """Return which libraries the dashboard's scan action can start."""
    return {
        "comic": _is_configured_path(library_scan_dir(runtime.current().config, "comic")),
        "manga": _is_configured_path(library_scan_dir(runtime.current().config, "manga")),
    }
