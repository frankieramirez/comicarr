#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The search worker's waits between two requests, which shutdown does not sit out."""

import threading
import time

from comicarr.app.core import runtime


class Stopping(Exception):
    """The app stops, and this work was left between two items.

    A scheduled job that catches it returns this class. ``job_history`` does
    not count such a run, so the job is due again at the next start, as after
    a process that was killed.
    """


def leave_if_stopping():
    """Raise ``Stopping`` once the app stops.

    Call it only between two items, where nothing on the way out records the
    exception as a result.
    """
    if runtime.current().stopping.is_set():
        raise Stopping("Comicarr is stopping")


def stopped_within(seconds):
    """Sleep for *seconds*, or until the app stops. True when it stops.

    The caller then ends or skips its loop: going on would shorten the pause
    that the other side is owed.
    """
    return runtime.current().stopping.wait(seconds)


def wait(seconds):
    """Sleep for *seconds*. The search worker does not come back once the app stops.

    It stays in the wait until the process exits, exactly as it did when the
    drain ran out of time, so nothing unwinds and no outcome is recorded: the
    search keeps its state and runs again at the next start. Call this only
    where nothing is half done. Every other thread sleeps in full.
    """
    ctx = runtime.current()
    if threading.current_thread() is not ctx.search_pool:
        time.sleep(seconds)
    elif ctx.stopping.wait(seconds):
        ctx.search_parked.set()
        threading.Event().wait()
