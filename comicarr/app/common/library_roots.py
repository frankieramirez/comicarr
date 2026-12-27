#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

import os
from pathlib import Path

from comicarr.app.common.filesystem import is_path_within_allowed_dirs

_LIBRARY_ROOT_CONFIG_KEYS = (
    "DESTINATION_DIR",
    "MANGA_DESTINATION_DIR",
    "MAGAZINE_DESTINATION_DIR",
    "COMIC_DIR",
    "MANGA_DIR",
    "MULTIPLE_DEST_DIRS",
    "NEWCOM_DIR",
)
_SERVABLE_EXTRA_KEYS = ("STORYARC_LOCATION", "GRABBAG_DIR")
_PROTECTED_KEYS = (*_LIBRARY_ROOT_CONFIG_KEYS, *_SERVABLE_EXTRA_KEYS, "CHECK_FOLDER")
_FOLDER_LISTS = ("ADDITIONAL_LIBRARY_ROOTS", "ADDITIONAL_CHECK_FOLDERS")


def _root_text(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or value.lower() == "none":
        return None
    return value


_SCAN_DIR_KEYS = {
    # A comic scan falls back to the library folder, so an install that only
    # set the library folder can still import what is already in it.
    "comic": ("COMIC_DIR", "DESTINATION_DIR"),
    # A manga scan never falls back to the comic library folder: it would
    # offer every comic series as manga.
    "manga": ("MANGA_DIR", "MANGA_DESTINATION_DIR"),
}


def library_scan_dir(config, kind):
    """Return the folder a comic or manga library scan walks, or None."""
    if config is None:
        return None
    for key in _SCAN_DIR_KEYS[kind]:
        root = _root_text(getattr(config, key, None))
        if root:
            return root
    return None


def additional_library_roots(config):
    """Return the absolute paths listed one per line in ADDITIONAL_LIBRARY_ROOTS."""
    return absolute_folder_lines(getattr(config, "ADDITIONAL_LIBRARY_ROOTS", None))


def absolute_folder_lines(value):
    raw = _root_text(value)
    if raw is None:
        return []
    return list(dict.fromkeys(path for path in map(str.strip, raw.splitlines()) if os.path.isabs(path)))


def configured_library_roots(config):
    if config is None:
        return []
    roots = [root for root in (_root_text(getattr(config, key, None)) for key in _LIBRARY_ROOT_CONFIG_KEYS) if root]
    return roots + additional_library_roots(config)


def protected_folders(config, changes=None):
    """Library and download folders excluded from cache cleanup and inbox processing."""
    changes = changes or {}

    def setting(key):
        return changes[key] if key in changes else getattr(config, key, None)

    roots = [path for key in _PROTECTED_KEYS if (path := _root_text(setting(key)))]
    for key in _FOLDER_LISTS:
        roots.extend(absolute_folder_lines(setting(key)))
    return roots


def import_folder_overlap(config, changes=None):
    """The inbox moves files, so it must be separate from libraries and completed downloads."""
    if changes is not None and changes.keys().isdisjoint((*_PROTECTED_KEYS, *_FOLDER_LISTS, "IMPORT_DIR")):
        return None
    inbox = _root_text((changes or {}).get("IMPORT_DIR", getattr(config, "IMPORT_DIR", None)))
    if not inbox:
        return None
    real_inbox = Path(os.path.realpath(inbox))
    for other in protected_folders(config, changes):
        real_other = Path(os.path.realpath(other))
        if real_inbox.is_relative_to(real_other) or real_other.is_relative_to(real_inbox):
            return other
    return None


def is_strict_library_descendant(path, config):
    if not isinstance(path, (str, os.PathLike)):
        return False

    roots = configured_library_roots(config)
    if not roots:
        return False

    try:
        return is_path_within_allowed_dirs(path, roots, strict=True)
    except (OSError, TypeError, ValueError):
        return False


def is_servable_library_file(path, config):
    """True when a file resolves inside a library root or the story-arc or grab-bag folder."""
    roots = configured_library_roots(config)
    if config is not None:
        roots += [root for root in (_root_text(getattr(config, key, None)) for key in _SERVABLE_EXTRA_KEYS) if root]
    try:
        return is_path_within_allowed_dirs(path, roots, strict=True)
    except (OSError, TypeError, ValueError):
        return False
