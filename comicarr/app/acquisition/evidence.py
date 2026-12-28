#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Shared, conservative fulfillment evidence helpers."""

import itertools
import os
import stat
from pathlib import Path

# A listing takes a few calls to open and about one per this many entries, so
# reading at most this many per wanted file never costs more than asking for
# each file did.
_LISTED_ENTRIES_PER_FILE = 100
_MIN_FILES_TO_LIST = 4


def resolve_library_root(series_location):
    """Return a strict series root, or None when it cannot prove ownership."""

    if not series_location:
        return None
    try:
        return Path(str(series_location)).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None


def has_verified_file_under_root(root, issue_location):
    """Return whether an issue path is an existing file beneath ``root``."""

    if root is None or not issue_location:
        return False
    try:
        raw = Path(str(issue_location)).expanduser()
        candidate = raw if raw.is_absolute() else root / raw
        candidate = candidate.resolve(strict=True)
        return candidate.is_relative_to(root) and candidate.is_file()
    except (OSError, RuntimeError, ValueError):
        return False


def has_verified_library_file(series_location, issue_location, retained_locations=()):
    """Return whether an issue path is an existing file beneath its series root.

    A non-empty migrated path is not ownership evidence. Resolving both paths
    strictly rejects missing paths and symlink escapes before the canonical API
    or repair manifest can label a row downloaded. An absolute path may instead
    sit beneath a folder the Series retained when its location changed and the
    operator left its files in place.
    """

    if not issue_location:
        return False
    if has_verified_file_under_root(resolve_library_root(series_location), issue_location):
        return True
    if not Path(str(issue_location)).expanduser().is_absolute():
        return False
    return any(
        has_verified_file_under_root(resolve_library_root(retained), issue_location)
        for retained in retained_locations or ()
    )


def verified_library_files(series_location, issue_locations, retained_locations=()):
    """Return the ``issue_locations`` that ``has_verified_library_file`` accepts.

    Resolving a path costs one call per folder level and per file, and a network
    share answers them one at a time. Here each folder is resolved once and its
    listing proves the regular files in it: a listed name that is no link
    resolves to itself. A name the listing lacks is still asked for, because the
    share may ignore case, normalize Unicode or serve a stale listing.
    """

    wanted = {location for location in issue_locations if location}
    if not wanted:
        return set()

    root = resolve_library_root(series_location)
    folders = {}
    for location in wanted:
        raw = Path(str(location)).expanduser()
        if raw.is_absolute():
            folders.setdefault((raw.parent, True), []).append((raw.name, location))
        elif root is not None:
            candidate = root / raw
            folders.setdefault((candidate.parent, False), []).append((candidate.name, location))

    retained_roots = []
    if any(absolute for _, absolute in folders):
        retained_roots = [resolve_library_root(retained) for retained in retained_locations or ()]

    def strict(location):
        return has_verified_library_file(series_location, location, retained_locations)

    verified = set()
    for (parent, absolute), files in folders.items():
        folder = parent if parent == root else resolve_library_root(parent)
        if folder is None:
            continue
        roots = [root, *retained_roots] if absolute else [root]
        if not any(owned is not None and folder.is_relative_to(owned) for owned in roots):
            verified.update(location for _, location in files if strict(location))
            continue
        listed = _list_folder(folder, len(files))
        for name, location in files:
            entry = listed.get(name)
            try:
                if entry is not None and entry.is_file(follow_symlinks=False):
                    verified.add(location)
                    continue
                mode = os.lstat(folder / name).st_mode
            except (OSError, ValueError):
                continue
            if stat.S_ISREG(mode) or (stat.S_ISLNK(mode) and strict(location)):
                verified.add(location)
    return verified


def _list_folder(folder, wanted):
    """Return entries of ``folder`` by name, or none when a listing would not help or prove anything."""

    if wanted < _MIN_FILES_TO_LIST:
        return {}
    try:
        # Listing needs read permission, but reaching a listed file needs search permission.
        os.stat(os.path.join(folder, os.curdir))
        with os.scandir(folder) as entries:
            return {entry.name: entry for entry in itertools.islice(entries, wanted * _LISTED_ENTRIES_PER_FILE)}
    except OSError:
        return {}
