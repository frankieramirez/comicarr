#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Match a newly added series against the weekly pull list.

The scheduled pull itself is ``pull_runner.Weekly().run()``; fetching and
matching live in ``pull_list``.
"""

from __future__ import annotations

from comicarr.app.common import dates as common_dates
from comicarr.app.core import runtime


def match_new_series(comic_name: str, comic_id: str, issue: str | None = None) -> None:
    """Match one newly added series against the current pull list.

    Moved from ``updater.newpullcheck`` (#1461). With the default source it
    rechecks the stored pull list for this series; with the alternate source
    it matches the current week.
    """
    from comicarr.app.weekly import pull_list

    if runtime.current().config.ALT_PULL != 2 or runtime.current().pullbyfile is True:
        pull_list.pullitcheck(comic1off_name=comic_name, comic1off_id=comic_id, issue=issue)
    else:
        week, year = common_dates.current_week()
        pull_list.new_pullcheck(
            # Stored without a leading zero.
            weeknumber=str(int(week)),
            pullyear=year,
            comic1off_name=comic_name,
            comic1off_id=comic_id,
            issue=issue,
        )
