#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Waits between two pieces of background work, which end when the app stops.

Use these only where nothing is half done: before a request or before the next
item. Work that moves files or has started a set of database writes keeps
``time.sleep``, so a stop gives it the full drain time to finish.
"""

import functools

from comicarr.app.core import logger, runtime


class AppStopping(BaseException):
    """The app is stopping, so the waiting work must not go on.

    Not an ``Exception``: the handlers that record failed work must not see it.
    An interrupted item keeps its state, and the next start picks it up again.
    """


def raise_if_stopping():
    """Raise ``AppStopping`` when the app is stopping."""
    if runtime.current().stopping.is_set():
        raise AppStopping("Comicarr is shutting down")


def wait(seconds):
    """Sleep for *seconds*, or raise ``AppStopping`` as soon as the app is stopping."""
    runtime.current().stopping.wait(max(seconds, 0))
    raise_if_stopping()


def ends_on_stop(target):
    """Let a worker or job end normally when a wait interrupts it.

    An interrupted call returns the ``AppStopping``, so that a caller which
    records outcomes can tell it from a finished one.
    """

    @functools.wraps(target)
    def run(*args, **kwargs):
        try:
            return target(*args, **kwargs)
        except AppStopping as e:
            logger.info("[SHUTDOWN] %s stopped between two pieces of work" % getattr(target, "__name__", target))
            return e

    return run
