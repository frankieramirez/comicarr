#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Common helpers bound to the running configuration."""

import os
import re
from collections import deque

from comicarr.app.common.dates import now
from comicarr.app.common.dates import weekly_info as _weekly_info_impl
from comicarr.app.common.filesystem import checkFolder as _checkFolder_impl
from comicarr.app.common.numbers import ISSUE_EXCEPTIONS
from comicarr.app.common.numbers import issuedigits as _issuedigits_impl
from comicarr.app.common.utilities import crc as _crc_impl
from comicarr.app.common.utilities import log_that_exception as _log_that_exception_impl
from comicarr.app.core import db, logger, runtime

# What issuedigits() gives for a text that holds no issue number, such as "FCBD".
_UNREADABLE = (9999999999, 999999999999999)
# What is stored for such an issue. It sorts before issue 0, so it is never taken for the latest one.
NOT_A_NUMBER = -999999999


def issuedigits(issnum):
    try:
        return _issuedigits_impl(issnum, issue_exceptions=ISSUE_EXCEPTIONS, log=logger)
    except ValueError:
        return _UNREADABLE[-1]


def is_numbered(issnum):
    return issuedigits(issnum) not in _UNREADABLE


def stored_issue_number(issnum):
    """The ``Int_IssueNumber`` of an issue. Those without a number share one, so compare the texts too."""
    number = issuedigits(issnum) if is_numbered(issnum) else NOT_A_NUMBER
    # The column takes any number on SQLite and four bytes on the other databases.
    if abs(number) > 2**31 - 1 and db.get_dialect() != "sqlite":
        return NOT_A_NUMBER
    return number


def same_issue_number(one, other):
    """Compare by number, and by the text when there is none: all such texts have one value in issuedigits()."""
    number = issuedigits(one)
    return number == issuedigits(other) and same_words(number, one, other)


def same_words(number, one, other):
    """Whether two issues that share ``number`` in issuedigits() are one issue."""
    return number not in _UNREADABLE or str(one).strip().lower() == str(other).strip().lower()


def issue_words(issnum):
    """The file name part of an issue called "FCBD" or "Alpha", or None when it is named by its number."""
    if re.search("[0-9\xbc\xbd\xbe\u221e]", issnum) and is_numbered(issnum):
        return None
    return re.sub(r"[\\/*]", "-", re.sub("[:,?!\"']", "", issnum)).strip()


def checkFolder(folderpath=None):
    return _checkFolder_impl(folderpath=folderpath, check_folder=runtime.current().config.CHECK_FOLDER)


def weekly_info(week=None, year=None, current=None):
    return _weekly_info_impl(
        week=week,
        year=year,
        current=current,
        weekfolder_loc=runtime.current().config.WEEKFOLDER_LOC,
        destination_dir=runtime.current().config.DESTINATION_DIR,
        weekfolder_format=runtime.current().config.WEEKFOLDER_FORMAT,
        sched_weekly_last=runtime.current().sched_weekly_last,
    )


def crc(filename):
    return _crc_impl(filename, sys_encoding=runtime.current().sys_encoding)


def _log_tail():
    """The last 100 lines of the log, to file beside an exception."""
    with open(os.path.join(runtime.current().config.LOG_DIR, "comicarr.log")) as log:
        return list(deque(log, maxlen=100))


def log_that_exception(except_info):
    return _log_that_exception_impl(
        except_info,
        db=db,
        now_func=now,
        log_dir=runtime.current().config.LOG_DIR,
        tail_func=_log_tail,
    )
