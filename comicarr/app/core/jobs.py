#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Every scheduled job, declared once.

``core/lifecycle.py`` registers the jobs from this table and the settings
service reads it to apply a saved interval, so one config key can drive
several jobs and a new job cannot be left out of either side.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class JobSpec:
    """``id`` and ``name`` are stored in ``jobhistory`` and shown in the UI: never rename them.

    ``interval_key`` is the config key holding the job's cadence in minutes.
    The job does not run while ``gate_key`` is empty. ``runnable`` jobs can be
    started early from Activity > Health; retention sweeps and the version
    check cannot, because running them by hand fixes nothing.
    """

    id: str
    name: str
    interval_key: str | None = None
    gate_key: str | None = None
    runnable: bool = False


_SPECS = (
    JobSpec("dbupdater", "DB Updater", interval_key="DBUPDATE_INTERVAL", runnable=True),
    JobSpec("search", "Auto-Search", interval_key="SEARCH_INTERVAL", runnable=True),
    JobSpec("new_wanted", "New Issue Search"),
    JobSpec("weekly", "Weekly Pullist", runnable=True),
    JobSpec("rss", "RSS Feeds", interval_key="RSS_CHECKINTERVAL", runnable=True),
    JobSpec("version", "Check Version", interval_key="CHECK_GITHUB_INTERVAL"),
    JobSpec("monitor", "Folder Monitor", interval_key="DOWNLOAD_SCAN_INTERVAL", gate_key="CHECK_FOLDER", runnable=True),
    JobSpec(
        "importinbox", "Import Inbox Scanner", interval_key="IMPORT_SCAN_INTERVAL", gate_key="IMPORT_DIR", runnable=True
    ),
    JobSpec("ddl_health", "DDL Health Check", interval_key="DDL_STUCK_CHECK_INTERVAL", gate_key="ENABLE_DDL"),
    JobSpec("manga_sync", "Manga ledger sync", interval_key="DBUPDATE_INTERVAL", runnable=True),
    JobSpec("sab_completed_reconcile", "SABnzbd Completed Reconcile"),
    JobSpec("inflight_recheck", "In-flight Re-check"),
    JobSpec("ledger_retention", "Ledger Retention"),
    JobSpec("activity_retention", "Activity Event Retention"),
    JobSpec("interactive_search_retention", "Interactive Search Retention"),
    JobSpec("connection_check", "Connection Check"),
)

JOBS = {spec.id: spec for spec in _SPECS}
JOB_ID_FOR_NAME = {spec.name: spec.id for spec in _SPECS}
