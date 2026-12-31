#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Tell a library whose disk or share is gone from one that is new.

An unmounted share leaves an empty folder. Comicarr used to make the series
folders again in it and move downloads there, where nobody finds them once the
share is back. So nothing is made in a library folder that holds nothing while
the library lists comics in it. One visible file or folder is enough to go on.
"""

import os

from sqlalchemy import select

from comicarr.app.common.library_roots import configured_library_roots
from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import comics, issues, manga_volumes

# Folders inside the library that Comicarr makes by itself, also while the share is gone.
_OWN_FOLDERS = ("STORYARC_LOCATION", "GRABBAG_DIR", "DDL_LOCATION")
_SAMPLE = 20


def library_is_missing(folder):
    """True when the series folder ``folder`` is not there because its whole library is not.

    Costs one look at ``folder``, and one listing of the library folder when it
    is not there. Any doubt answers False: then all goes on as before.
    """
    try:
        if not folder or os.path.isdir(folder):
            return False
        root = _root_of(os.path.normpath(folder))
        return root is not None and _looks_empty(root)
    except Exception as e:
        logger.warn("[LIBRARY] Could not check the library of %s: %s" % (folder, type(e).__name__))
        return False


def look_again():
    """Forget the libraries that were found missing and are back, or are no longer in use."""
    missing = runtime.current().missing_libraries
    for root in list(missing):
        try:
            if root not in _roots() or not _looks_empty(root):
                missing.discard(root)
        except Exception as e:
            logger.warn("[LIBRARY] Could not check %s again: %s" % (root, type(e).__name__))


def _roots():
    config = runtime.current().config
    # With a second folder for each series, the first may be empty on purpose.
    if _has_second_folders(config):
        return []
    return [os.path.normpath(root) for root in configured_library_roots(config)]


def _has_second_folders(config):
    return str(getattr(config, "MULTIPLE_DEST_DIRS", None) or "None").strip() not in ("", "None")


def _root_of(folder):
    roots = [root for root in _roots() if folder.startswith(os.path.join(root, ""))]
    return max(roots, key=len, default=None)


def _looks_empty(root):
    missing = runtime.current().missing_libraries
    if _holds_something(root) or not _lists_files(root):
        missing.discard(root)
        return False
    if root not in missing:
        missing.add(root)
        logger.warn(
            "[LIBRARY] %s is empty, but the library lists comics in it. Is its disk or share connected? Nothing is "
            "written there until it is. If it is empty on purpose, put any file or folder in it." % root
        )
    return True


def _holds_something(root):
    own = _own_folders(root)
    try:
        with os.scandir(root) as entries:
            return any(not entry.name.startswith(".") and entry.name not in own for entry in entries)
    except PermissionError:
        # It may still be writable, and it says nothing about what is in it.
        return True
    except OSError:
        return False


def _own_folders(root):
    config = runtime.current().config
    inside = os.path.join(root, "")
    paths = [getattr(config, key, None) for key in _OWN_FOLDERS]
    paths = [os.path.normpath(path) for path in paths if isinstance(path, str) and path.strip()]
    return {path[len(inside) :].split(os.sep)[0] for path in paths if path.startswith(inside)}


def _lists_files(root):
    """True when the library lists a downloaded file inside ``root``. A file kept elsewhere has a full path."""
    inside = os.path.join(root, "")
    for table in (issues, manga_volumes):
        rows = db.select_all(
            select(comics.c.ComicLocation, table.c.Location)
            .join(table, table.c.ComicID == comics.c.ComicID)
            .where(
                comics.c.ComicLocation.startswith(inside, autoescape=True),
                table.c.Status == "Downloaded",
                table.c.Location != "",
                table.c.Location.notlike("/%"),
            )
            .limit(_SAMPLE)
        )
        if any(os.path.join(row["ComicLocation"], row["Location"]).startswith(inside) for row in rows):
            return True
    return False
