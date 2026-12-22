#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The free-space check that runs before a file is copied into the library."""

import shutil

from comicarr.app.common.numbers import sizeof_fmt
from comicarr.app.core import logger

MINIMUM_FREE_BYTES = 100_000_000


def get_free_space(folder):
    """Whether the disk holding *folder* has at least 100 MB free."""
    free = shutil.disk_usage(folder).free
    logger.fdebug("[FREESPACE-CHECK] %s has %s free" % (folder, sizeof_fmt(free)))
    if free < MINIMUM_FREE_BYTES:
        logger.warn("[FREESPACE-CHECK] There is only %s space left on %s" % (free, folder))
        return False
    return True
