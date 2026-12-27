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
    return _additional_roots(getattr(config, "ADDITIONAL_LIBRARY_ROOTS", None))


def _additional_roots(value):
    raw = _root_text(value)
    if raw is None:
        return []
    return [line.strip() for line in raw.splitlines() if line.strip() and os.path.isabs(line.strip())]


def configured_library_roots(config):
    if config is None:
        return []
    roots = [root for root in (_root_text(getattr(config, key, None)) for key in _LIBRARY_ROOT_CONFIG_KEYS) if root]
    return roots + additional_library_roots(config)


def import_folder_overlap(config, changes=None):
    """Find an overlapping folder on startup or before saving a settings change.

    The inbox moves what it finds, so it cannot sit inside or contain a
    library or completed download folder. Ignore unrelated settings writes.
    """
    keys = (*_LIBRARY_ROOT_CONFIG_KEYS, *_SERVABLE_EXTRA_KEYS, "CHECK_FOLDER")
    if changes is not None and changes.keys().isdisjoint((*keys, "IMPORT_DIR", "ADDITIONAL_LIBRARY_ROOTS")):
        return None
    changes = changes or {}

    def setting(key):
        return changes[key] if key in changes else getattr(config, key, None)

    inbox = _root_text(setting("IMPORT_DIR"))
    if not inbox:
        return None
    real_inbox = Path(os.path.realpath(inbox))
    paths = [_root_text(setting(key)) for key in keys]
    paths.extend(_additional_roots(setting("ADDITIONAL_LIBRARY_ROOTS")))
    for other in paths:
        if other:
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
