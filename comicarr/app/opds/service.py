#  Copyright (C) 2025-2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""OPDS calls into legacy modules, so the router imports no root module (ADR-0005)."""

import ctypes
import functools
import os
import threading

from comicarr.app.core import logger
from comicarr.app.library.getimage import comic_pages, open_archive, page_count, scale_image

__all__ = ["comic_pages", "mark_issue_read", "open_archive", "page_count", "resize_page"]

MOST_PAGES_AT_ONCE = 8
_M_MMAP_THRESHOLD = -3  # From malloc.h
_MEMORY_LIMITS = ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes")

# A page takes 45 MB while it is resized, and up to 170 MB when it has twice the usual width and height.
_MEMORY_PER_PAGE = 384 * 1024**2


def _memory_size():
    """Return how many bytes of memory there are, for the container if it has a limit. None if unknown."""
    sizes = []
    for limit in _MEMORY_LIMITS:
        try:
            with open(limit) as f:
                sizes.append(int(f.read()))
        except (OSError, ValueError):
            pass  # Not in a container, or the limit is "max".
    try:
        sizes.append(os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE"))
    except (AttributeError, OSError, ValueError):
        pass  # Windows
    return min((size for size in sizes if size > 0), default=None)


def _pages_at_once():
    memory = _memory_size()
    return MOST_PAGES_AT_ONCE if memory is None else max(1, min(MOST_PAGES_AT_ONCE, memory // _MEMORY_PER_PAGE))


_resizing = threading.BoundedSemaphore(_pages_at_once())


@functools.cache
def _give_memory_back():
    """Have the C library return the memory of a picture when it is freed.

    glibc otherwise keeps up to 45 MB or more for every thread that ever resized a page. From here on it returns
    blocks of 4 MB and more at once, which hardly anything but a picture needs. Other systems have no such call.
    """
    try:
        ctypes.CDLL(None).mallopt(_M_MMAP_THRESHOLD, 4 * 1024**2)
    except Exception as e:
        logger.fdebug("[OPDS] Memory of resized pages may be kept: %s" % e)


def resize_page(img, iformat, width):
    """Return ``img`` in ``width``, once there is memory for one more page."""
    _give_memory_back()
    with _resizing:
        return scale_image(img, iformat, width, skip_detail=True)


def mark_issue_read(issue_id: str, filename: str) -> None:
    """Mark a downloaded issue read on the reading list, if it is on one."""
    try:
        from comicarr.app.storyarcs import readinglist

        logger.fdebug("OPDS is attempting to markasRead filename %s aka issue_id %s" % (filename, issue_id))
        readinglist.Readinglist().markasRead(IssueID=issue_id)
    except Exception:
        logger.fdebug("No reading list found to update.")
