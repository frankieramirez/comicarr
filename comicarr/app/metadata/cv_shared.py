#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""ComicVine requests that several series of a library import share.

An add asks ComicVine for the series and then for its issues, 100 at a time.
``SharedReads`` asks both for many waiting series at once, takes the answers
apart, and leaves each series' part in the ComicVine cache, where its add looks
first.

ComicVine does not document how it answers a filter with several series, though
ComicTagger and Kapowarr send it too, so nothing is used unchecked. A series
whose part is not provably whole is left to its add, which asks for it alone. An
answer that is wrong as a whole ends the shared requests for the rest of the run.
So do shared requests that save the adds nothing: an import asks ComicVine at
most ``_MOST_UNPAID`` times more than it would without this module.
"""

import time

from comicarr.app.core import logger, runtime
from comicarr.app.metadata import cv

_SERIES_PER_REQUEST = 100
_PAGE = 100
# What Kapowarr asks for the issues of in one request.
_SERIES_PER_GROUP = 50
# What is held in memory. A longer series saves nothing by sharing its pages.
_MOST_ISSUES = 500
_MOST_FAILURES = 3
# Shared requests ahead of what they saved: the series, five pages of issues and two failures.
_MOST_UNPAID = 8

_ANSWER = (
    "<response><error>OK</error><status_code>1</status_code>"
    "<number_of_total_results>%d</number_of_total_results><results>%s</results></response>"
)


class _Untrusted(Exception):
    """ComicVine's shared answer is not what was asked for."""


def _child(node, *path):
    """The element below ``node`` that the tag names lead to, or None."""
    for tag in path:
        node = next((child for child in node.childNodes if child.nodeName == tag), None)
        if node is None:
            return None
    return node


def _text(node, *path):
    found = _child(node, *path)
    return found.firstChild.wholeText.strip() if found is not None and found.firstChild else ""


def _results(dom, tag):
    """The rows of an answer and how many there are in all."""
    results = _child(dom.documentElement, "results")
    rows = [node for node in results.childNodes if node.nodeName == tag] if results is not None else []
    return rows, int(_text(dom.documentElement, "number_of_total_results"))


class SharedReads:
    """The shared requests of one run of the import worker. ``read_next`` makes one request a call."""

    def __init__(self):
        self._off = False
        self._failures = 0
        self._unpaid = 0  # shared requests, less the requests that adds did not have to make
        self._alone = set()  # series whose add asks for itself
        self._series = {}  # ID: (number of issues, the series' fields as XML)
        self._series_read_at = 0
        self._group = {}  # ID: its issues as XML. The series being read now.
        self._issue_ids = set()
        self._total = None
        self._ready = {}  # ID: the answers its add will look for

    def read_next(self, comicid, waiting):
        """Make the next shared request, if one is needed before ``comicid`` can be added.

        ``waiting`` returns the IDs still to be added, in order. False when the add can go ahead.
        """
        config = runtime.current().config
        if self._off or comicid in self._ready or comicid in self._alone:
            return False
        if not (config and config.CV_ONLY and config.CV_CACHE_ENABLED and runtime.current().cv_cache):
            return False
        if config.COMICVINE_API in (None, "None"):
            return False
        if not self._alone:
            # The first series of a run goes alone: it is there sooner.
            self._alone.add(comicid)
            return False
        try:
            if not self._group:
                ids = [i for i in dict.fromkeys(waiting()) if i not in self._alone]
                if comicid not in ids[:_SERIES_PER_REQUEST]:
                    return False  # A manga, for example: no shared answer will ever hold it.
                if len(ids) < 2:
                    self._alone.add(comicid)
                    return False
                if comicid not in self._series:
                    return self._read_series(ids[:_SERIES_PER_REQUEST])
                self._group = self._next_group(ids)
                if len(self._group) < 2:
                    self._alone.add(comicid)
                    self._group = {}
                    return False
            return self._read_issues()
        except Exception as e:
            logger.warn(
                "[COMICVINE] Reading the series of the import one by one, a shared answer is not usable: %s" % e
            )
            self._stop()
            return False

    def hand_over(self, comicid):
        """Put what was read for ``comicid`` in the cache, where the add that follows finds it.

        It expires as if it had been cached when ComicVine gave it.
        """
        answers, cache = self._ready.pop(comicid, ()), runtime.current().cv_cache
        age = int(time.monotonic() - self._series_read_at) + 1
        for rtype, offset, answer in answers:
            ttl = cv.get_cache_ttl_for_rtype(rtype) - age
            if cache and ttl > 0:
                url = cv.details_url(runtime.current().config.COMICVINE_API, comicid, rtype, None, offset)
                cache.set(url, answer.encode("utf-8"), ttl)
                self._unpaid -= 1

    def _stop(self):
        self._off = True
        self._series, self._group, self._ready = {}, {}, {}

    def _failed(self):
        """Count a request without an answer. The next call asks again, a few times."""
        self._failures += 1
        if self._failures >= _MOST_FAILURES:
            self._stop()
        return True

    def _ask(self, rtype, offset, ids):
        """The answer to one shared request, or None. Every shared request is made here."""
        if self._unpaid >= _MOST_UNPAID:
            raise _Untrusted("the last %d requests saved none" % self._unpaid)
        self._unpaid += 1
        return cv.pulldetails(None, rtype, offset=offset, comicidlist="|".join(ids))

    def _read_series(self, ids):
        self._series_read_at = time.monotonic()
        dom = self._ask("shared_series", 0, ids)
        if dom is None:
            return self._failed()
        rows, total = _results(dom, "volume")
        found = {_text(row, "id"): row for row in rows}
        if not total == len(rows) == len(found) or not found.keys() <= set(ids):
            raise _Untrusted("other series than the ones asked for")
        self._series = {}
        for comicid, row in found.items():
            count = _text(row, "count_of_issues")
            # An add takes another way when one of these is missing.
            needed = (("name",), ("start_year",), ("site_detail_url",), ("first_issue", "id"))
            needed += (("publisher", "name"), ("image", "super_url"))
            if count.isdecimal() and int(count) and all(_text(row, *path) for path in needed):
                # As in the answer for one series: no ID of its own, and sorted, so
                # the ID of the first issue comes first.
                row.removeChild(_child(row, "id"))
                fields = "".join(child.toxml() for child in sorted(row.childNodes, key=lambda child: child.nodeName))
                self._series[comicid] = (int(count), fields)
        self._alone.update(i for i in ids if i not in self._series)
        return True

    def _next_group(self, ids):
        """The next series whose issues fit in the shared pages together."""
        group, issues = {}, 0
        for comicid in ids[:_SERIES_PER_GROUP]:
            issues += self._series.get(comicid, (_MOST_ISSUES + 1,))[0]
            if issues > _MOST_ISSUES:
                break
            group[comicid] = []
        self._issue_ids, self._total = set(), None
        return group

    def _read_issues(self):
        read = len(self._issue_ids)
        dom = self._ask("shared_issues", read, self._group)
        if dom is None:
            return self._failed()
        rows, total = _results(dom, "issue")
        if self._total not in (None, total) or total > 2 * _MOST_ISSUES or len(rows) != min(_PAGE, total - read):
            raise _Untrusted("the number of issues does not add up")
        self._total = total
        for row in rows:
            comicid, issueid = _text(row, "volume", "id"), _text(row, "id")
            if comicid not in self._group or not issueid or issueid in self._issue_ids:
                raise _Untrusted("issue %s of series %s was not asked for" % (issueid, comicid))
            self._issue_ids.add(issueid)
            row.removeChild(_child(row, "volume"))
            self._group[comicid].append(row.toxml())
        if len(self._issue_ids) == total:
            self._take_apart()
        return True

    def _take_apart(self):
        ready = {}
        for comicid, issues in self._group.items():
            count, fields = self._series.pop(comicid)
            if not issues:
                raise _Untrusted("no issues for series %s, which has %d" % (comicid, count))
            answers = [("comic", 1, _ANSWER % (1, _listed(count) + fields))]
            for offset in range(0, count, _PAGE):
                answers.append(("issue", offset, _ANSWER % (count, "".join(issues[offset : offset + _PAGE]))))
            # A carriage return would not survive being written out and read again.
            if len(issues) == count and not any("\r" in answer for _rtype, _offset, answer in answers):
                ready[comicid] = answers
        if 2 * len(ready) < len(self._group):
            raise _Untrusted("most series have another number of issues than ComicVine says")
        self._alone.update(self._group)
        self._group = {}
        self._ready = ready


def _listed(count):
    """The list of issues inside the answer for a series, of which an add uses the length.

    It takes the series' own address to be the one after the addresses of its issues.
    """
    return "<issues>%s</issues>" % ("<issue><site_detail_url/></issue>" * count)
