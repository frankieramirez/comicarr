#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The free-space check that runs before a file is copied into the library."""

import ctypes
import os
import platform

from comicarr.app.common.numbers import sizeof_fmt
from comicarr.app.core import logger


def get_free_space(folder):
    """Whether the disk holding *folder* has at least 100 MB free."""
    min_threshold = 100000000
    if platform.system() == "Windows":
        free_bytes = ctypes.c_ulonglong(0)
        ctypes.windll.kernel32.GetDiskFreeSpaceExW(ctypes.c_wchar_p(folder), None, None, ctypes.pointer(free_bytes))
        dst_freesize = free_bytes.value
    else:
        st = os.statvfs(folder)
        dst_freesize = st.f_bavail * st.f_frsize
    logger.fdebug("[FREESPACE-CHECK] %s has %s free" % (folder, sizeof_fmt(dst_freesize)))
    if min_threshold > dst_freesize:
        logger.warn("[FREESPACE-CHECK] There is only %s space left on %s" % (dst_freesize, folder))
        return False
    else:
        return True
