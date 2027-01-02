#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""
Filesystem utilities extracted from helpers.py.

is_path_within_allowed_dirs requires config access — takes allowed_dirs
as a parameter to stay free of global state.
"""

import os
import re

NOT_UTF8 = "its name is not valid UTF-8. Rename it."
_TORRENT_COPY_FOLDER = re.compile(r"[0-9a-f]{40}\.copy")


def torrent_copy_folder(torrent_hash):
    """Name the folder that holds the copy of a finished one-file torrent."""
    # A 32-character hash arrives here as bytes.
    return "%s.copy" % os.fsdecode(torrent_hash).lower()


def is_torrent_copy(name):
    """Whether ``name`` is that of the folder with the copy of one torrent."""
    return _TORRENT_COPY_FOLDER.fullmatch(name) is not None


def without_torrent_copies(dirnames):
    """Leave out the copy folders of one-file torrents from a walk's subfolders.

    Each copy belongs to its own torrent's import, which gets that folder as
    the one to walk. A walk of the folder above it must not pick up the copy.
    """
    return [name for name in dirnames if not is_torrent_copy(name)]


def is_utf8(path):
    """Whether the database, the log and the API can hold ``path``. A name on disk may be any bytes."""
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def skipped_lines(skipped, most=5):
    """What the log says about the ``(path, reason)`` pairs a scan skipped.

    A scan runs every few minutes and may skip thousands, so it names the first ones only.
    """
    lines = [
        # A name may hold what the log cannot write.
        "Skipping %s: %s" % (path.encode("utf-8", "backslashreplace").decode("utf-8"), reason)
        for path, reason in skipped[:most]
    ]
    if len(skipped) > most:
        lines.append("Skipping %d more files for such reasons" % (len(skipped) - most))
    return lines


def is_path_within_allowed_dirs(path, allowed_dirs, *, strict=False):
    """Check if a path is within any of the allowed directories.

    Uses os.path.realpath + os.path.commonpath to prevent path traversal.
    Unlike the original helpers.py version, this takes allowed_dirs as a
    parameter instead of reading from global config.

    When strict=True, the path must be a real descendant of a root — equality
    with a root is rejected (needed for destructive operations that must never
    target a configured library root itself). Overbroad roots that realpath to
    the filesystem root are ignored in strict mode so they cannot authorize
    arbitrary absolute paths.
    """
    real_path = os.path.normcase(os.path.realpath(path))
    roots = {os.path.normcase(os.path.realpath(root)) for root in allowed_dirs if root}
    # A nested root must never be authorized through its parent.
    if strict and real_path in roots:
        return False
    for real_root in roots:
        if strict and os.path.dirname(real_root) == real_root:
            continue
        try:
            if os.path.commonpath([real_root, real_path]) == real_root:
                return True
        except ValueError:
            continue
    return False


def checkFolder(folderpath=None, check_folder=None):
    """Run a manual folder scan through the post-processing module."""
    from comicarr.app.downloads import postprocessing

    path = check_folder if folderpath is None else folderpath
    return postprocessing.run({"nzb_name": "Manual Run", "nzb_folder": path, "source": "monitor"})
