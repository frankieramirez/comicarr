#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Which file hosts let a direct download wait until it timed out.

One worker does every direct download, so each issue that asks a silent host
first holds up the queue for a full timeout. The worker tries such a host last
for a while. It never leaves it out: it can be the only one with the file.

Only a timeout counts. A host that refuses or answers with an error costs no
time, and may well have the next file.
"""

from time import monotonic

import requests
from urllib3.exceptions import ReadTimeoutError

SILENT_FOR_SECONDS = 15 * 60

_silent_until = {}


def _timed_out(error):
    while error is not None:
        # requests reports a timeout in the middle of a file as a plain ConnectionError around urllib3's.
        if isinstance(error, requests.Timeout) or any(isinstance(arg, ReadTimeoutError) for arg in error.args):
            return True
        error = error.__cause__
    return False


def note_failure(link_type, error):
    """Remember that ``link_type`` did not answer, if that is what ``error`` says."""
    if _timed_out(error):
        _silent_until[link_type] = monotonic() + SILENT_FOR_SECONDS


def note_success(link_type):
    _silent_until.pop(link_type, None)


def silent():
    """Return the link types that did not answer lately."""
    now = monotonic()
    return [link_type for link_type, until in _silent_until.items() if until > now]
