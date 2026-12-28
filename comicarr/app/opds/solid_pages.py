#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Keep the pages of a solid rar while somebody reads it.

A page of a solid rar can only be unpacked after every page before it, so
opening the archive for each page unpacks most of the comic at every page
turn. Here one run of the tool unpacks it into a temporary file.

The file has no name: it is removed from its folder as soon as it is open, so
nothing is left behind when Comicarr is killed, and no name from the archive
reaches the disk.
"""

import contextlib
import os
import shutil
import tempfile
import threading
import time

import rarfile

from comicarr.app.common.solid_rar import unpack_once
from comicarr.app.core import logger, runtime

# Room for the pages of all comics together. The disk must have twice as much free.
_MOST_BYTES = 1024**3
# A comic read this recently does not make room for another one.
_IN_USE_SECONDS = 120
_KEPT_SECONDS = 15 * 60
# With no new page for this long, readers stop waiting for the tool.
_STALLED_SECONDS = 30

_lock = threading.Lock()


class _Comic:
    """The unpacked pages of one comic, by their place in the archive."""

    def __init__(self, size):
        self.size = size
        self.used = time.monotonic()
        self.evicted = threading.Event()  # ends the wait of its thread
        self._changed = threading.Condition()
        self._file = None
        self._pages = {}  # place in the archive -> (offset, length) in the file
        self._done = False

    def unpack(self, archive, path, members, folder):
        try:
            with contextlib.closing(unpack_once(archive, path, members)) as pages:
                file = self._file = tempfile.TemporaryFile(dir=folder, buffering=0)
                offset = 0
                for number, page in enumerate(pages):
                    if self._file is not file:
                        return  # Dropped to make room.
                    if file.write(page) != len(page):
                        raise OSError("The disk is full")
                    with self._changed:
                        self._pages[number] = offset, len(page)
                        self._changed.notify_all()
                    offset += len(page)
        except Exception as e:
            logger.fdebug("[OPDS] Cannot keep the pages of %s: %s" % (path, e))
            self.drop()
        finally:
            with self._changed:
                self._done = True
                self._changed.notify_all()

    def read(self, number):
        with self._changed:
            while number not in self._pages and not self._done:
                if not self._changed.wait(_STALLED_SECONDS):
                    self._done = True
            if number not in self._pages:
                return None
            file, (offset, length) = self._file, self._pages[number]
        page = os.pread(file.fileno(), length, offset)
        return page if len(page) == length else None

    def drop(self):
        """Give the disk space back, once a read that is under way has ended."""
        with self._changed:
            self._pages = {}
            self._file = None
            self.size = 0


def read_page(archive, path, name):
    """Return page ``name`` of the open ``archive``, or None to read it from there.

    Only a page that a solid rar holds compressed is ever returned. Anything
    unusual gives None: a comic that is damaged, that needs a password, or
    that has no room beside those being read, and any error.
    """
    if not isinstance(archive, rarfile.RarFile) or not archive.is_solid() or not hasattr(os, "pread"):
        return None
    try:
        page = archive.getinfo(name)
        if page.compress_type == rarfile.RAR_M0:
            return None  # Not compressed, or a link to another page.
        members = [member for member in archive.infolist() if member.is_file()]
        comic = _find_or_unpack(archive, path, members)
        return comic.read(members.index(page)) if comic else None
    except Exception as e:
        logger.fdebug("[OPDS] Cannot read a kept page of %s: %s" % (path, e))
        return None


def _find_or_unpack(archive, path, members):
    comics = runtime.current().opds_solid_comics
    folder = runtime.current().config.CACHE_DIR
    info = os.stat(path)
    key = path, info.st_size, info.st_mtime_ns
    with _lock:
        now = time.monotonic()
        comic = comics.get(key)
        if comic is None:
            size = sum(member.file_size for member in members)
            if not _make_room(comics, size, now) or shutil.disk_usage(folder).free < 2 * _MOST_BYTES:
                return None
            comic = _Comic(size)
            # Started first: nobody waits for a comic whose thread cannot start.
            runtime.current().background_workers.start(
                _unpack_and_keep,
                args=(comics, key, comic, archive, path, members, folder),
                name="opds-solid-pages",
                daemon=True,
                drain=False,
            )
            comics[key] = comic
        comic.used = now
        return comic


def _make_room(comics, size, now):
    """Drop the comics read longest ago until ``size`` more bytes fit; False when they do not."""
    if size > _MOST_BYTES:
        return False
    for key, comic in sorted(comics.items(), key=lambda item: item[1].used):
        if sum(kept.size for kept in comics.values()) + size <= _MOST_BYTES:
            return True
        if now - comic.used < _IN_USE_SECONDS:
            return False
        del comics[key]
        comic.drop()
        comic.evicted.set()
    return True


def _unpack_and_keep(comics, key, comic, archive, path, members, folder):
    comic.unpack(archive, path, members, folder)
    while True:
        with _lock:
            if comics.get(key) is not comic:
                return
            left = comic.used + _KEPT_SECONDS - time.monotonic()
            if left <= 0:
                del comics[key]
                comic.drop()
                return
        comic.evicted.wait(left)
