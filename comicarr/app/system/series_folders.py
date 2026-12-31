#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""How many series folders this install can see.

A library that comes from Mylar3 brings the folder of every series along. When
the comics are mounted at another path here, none of those folders exist and
the comics in them count as missing. The page that ends the pause after an
import shows this count, so that it is noticed before anything is searched for.
"""

import os
import threading

from sqlalchemy import select

from comicarr.app.core import db, runtime
from comicarr.app.core.tables import comics

# A share that is gone may never answer. The page does not wait longer than this.
WAIT_SECONDS = 8

_looking = threading.Lock()


def _with_comics():
    """The folders of the series that have at least one comic; the others may have no folder yet."""
    rows = db.select_all(select(comics.c.ComicLocation).where(comics.c.Have > 0).order_by(comics.c.ComicSortName))
    locations = (str(row["ComicLocation"] or "").strip() for row in rows)
    return [location for location in locations if location and location != "None"]


def look(wait=WAIT_SECONDS):
    """Count the folders that are not there. ``checked`` is below ``total`` when the disk did not answer in time."""
    folders = _with_comics()
    found = {"total": len(folders), "checked": 0, "missing": 0, "example": None}
    # A look that still hangs on a dead share must not be joined by one more per visit.
    if not folders or not _looking.acquire(timeout=wait):
        return found

    def count():
        try:
            for folder in folders:
                there = os.path.isdir(folder)
                if not there:
                    found["missing"] += 1
                    found["example"] = found["example"] or folder
                found["checked"] += 1
        finally:
            _looking.release()

    try:
        # It only reads, so a stop does not wait for a share that never answers.
        worker = runtime.current().background_workers.start(count, name="SERIES-FOLDERS", daemon=True, drain=False)
    except RuntimeError:  # Comicarr is stopping.
        _looking.release()
        return found
    worker.join(wait)
    return dict(found)
