#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The process's APScheduler instance.

One scheduler is built with the bootstrap runtime context and carried over by
the factory, so jobs added during start-up and jobs the API modifies later
live on the same instance.
"""

import copy
import datetime

from apscheduler.events import (
    EVENT_JOB_ERROR,
    EVENT_JOB_EXECUTED,
    EVENT_JOB_MAX_INSTANCES,
    EVENT_JOB_MISSED,
    EVENT_JOB_SUBMITTED,
)
from apscheduler.schedulers.background import BackgroundScheduler

SCHEDULER_SETTINGS = {
    "apscheduler.executors.default": {
        "class": "apscheduler.executors.pool:ThreadPoolExecutor",
        "max_workers": "20",
    },
    "apscheduler.job_defaults.coalesce": "true",
    "apscheduler.job_defaults.max_instances": "3",
    # APScheduler drops a run that starts more than misfire_grace_time late (default 1 s).
    # A computer that sleeps when a daily job is due wakes hours late, and would drop it
    # again every day. So no run is dropped; coalesce makes one run of all missed ones.
    "apscheduler.job_defaults.misfire_grace_time": None,
    "apscheduler.timezone": "UTC",
}

# A run that starts later than this is recorded at the time it started, not the time it was due.
_LATE = datetime.timedelta(minutes=5)


def _persist_scheduler_health_event(event, ran_at=None):
    """Late import avoids a package-initialization cycle while keeping every event durable."""
    from comicarr.app.core.job_history import persist_scheduler_event

    return persist_scheduler_event(event, ran_at=ran_at)


def build_scheduler():
    """Return an unstarted scheduler that records every job outcome."""
    starts = {}

    def note_start(event):
        starts[event.job_id] = (event.scheduled_run_times[-1], datetime.datetime.now(datetime.timezone.utc))

    def record_run(event):
        due, started = starts.get(event.job_id, (None, None))
        if due != event.scheduled_run_time:
            # A short run can end before its start is noted.
            started = datetime.datetime.now(datetime.timezone.utc)
        late = started - event.scheduled_run_time > _LATE
        return _persist_scheduler_health_event(event, ran_at=started if late else None)

    # APScheduler consumes keys from the nested executor dict, so each
    # scheduler gets its own copy of the settings.
    scheduler = BackgroundScheduler(copy.deepcopy(SCHEDULER_SETTINGS))
    scheduler.add_listener(note_start, EVENT_JOB_SUBMITTED)
    scheduler.add_listener(record_run, EVENT_JOB_EXECUTED | EVENT_JOB_ERROR)
    scheduler.add_listener(_persist_scheduler_health_event, EVENT_JOB_MISSED | EVENT_JOB_MAX_INSTANCES)
    return scheduler
