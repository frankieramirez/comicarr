#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Whether an issue that ComicVine lists only now came out while its series was followed."""

import datetime

from sqlalchemy import select

from comicarr.app.core import db
from comicarr.app.core.tables import comics

# ComicVine lists some issues days or weeks after they came out. An older one is a back issue.
LATE_DAYS = 60


def listed_late(comicid, released, conn=None):
    """Whether an issue that was not known before, released on ``released`` (YYYYMMDD), is a new one.

    The series may have been refreshed between the release and the day ComicVine listed the issue,
    so the last refresh does not tell. What came out before the series was added is not new.
    """
    if int(released) < int((datetime.date.today() - datetime.timedelta(days=LATE_DAYS)).strftime("%Y%m%d")):
        return False
    stmt = select(comics.c.DateAdded).where(comics.c.ComicID == comicid)
    row = db.select_one(stmt) if conn is None else conn.execute(stmt).mappings().first()
    added = str((row or {}).get("DateAdded") or "").replace("-", "")[:8]
    return added.isdigit() and int(added) <= int(released)
