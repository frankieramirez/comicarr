#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""NZB downloads that an indexer refuses because its download limit is reached.

It answers with HTTP 429 and often a time to wait, which can be a day: Prowlarr's
grab limit, for one. A few seconds are waited out. For longer the downloads of
that indexer rest, while the search goes on with the next release and the next
issue. One thread does every search, so waiting there would stop them all.

A restart forgets the rests, and the next download asks again.
"""

import threading
import time
from urllib.parse import urlsplit

from comicarr.app.core import pacing
from comicarr.app.search import prowlarr

REASON = "download_limit_reached"
# The longest wait inside a search, for all tries of one download together.
WAIT_SECONDS = 10
TRIES = 3
# For an answer that names no time: first a short wait, as it may be about the pace, then a rest.
UNNAMED_WAIT_SECONDS = 2
UNNAMED_REST_SECONDS = 900
LONGEST_REST_SECONDS = 86400

_rests = {}
_told = {}
_lock = threading.Lock()


def _indexer_of(link):
    parts = urlsplit(str(link))
    # All indexers behind one Prowlarr share its address. The number in the path tells them apart.
    return parts.netloc.lower(), parts.path if prowlarr.is_download_link(link) else ""


def resting(link):
    """The seconds that the indexer behind *link* still wants no download, or 0."""
    with _lock:
        return max(0, _rests.get(_indexer_of(link), 0) - time.monotonic())


def download(link, get, seconds_asked):
    """The answer to ``get()``, asked again after a refusal that ends within ``WAIT_SECONDS``.

    When the last answer is a refusal too, the indexer rests as long as it asks.
    ``seconds_asked(answer)`` is that time, or None when the answer names none.
    """
    waited = 0
    for left in reversed(range(TRIES)):
        answer = get()
        if answer.status_code != 429:
            with _lock:
                _rests.pop(_indexer_of(link), None)
            return answer
        asked = seconds_asked(answer)
        wait = UNNAMED_WAIT_SECONDS if asked is None else asked
        if not left or waited + wait > WAIT_SECONDS:
            break
        pacing.wait(wait)
        waited += wait
    rest = UNNAMED_REST_SECONDS if asked is None else min(asked, LONGEST_REST_SECONDS)
    with _lock:
        _rests[_indexer_of(link)] = time.monotonic() + rest
    return answer


def tell_once_a_day(link):
    """Whether nobody was told about the limit of this indexer in the last day. Counts as told from now on."""
    now = time.monotonic()
    indexer = _indexer_of(link)
    with _lock:
        if now - _told.get(indexer, float("-inf")) < 86400:
            return False
        _told[indexer] = now
    return True
