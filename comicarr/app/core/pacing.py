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
