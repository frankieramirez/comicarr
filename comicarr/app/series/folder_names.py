#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  Comicarr is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with Comicarr.  If not, see <http://www.gnu.org/licenses/>.

"""What the name of a folder in an existing library says about the series in it."""

import os
import re
import time

from comicarr.app.imports.scanutil import normalize_title

_YEAR = r"(?:19|20)\d{2}"
# "Series (2012-2018)", "Series [2012]", "Series (2012) (Digital) (Group)"
_DATED_NAME = re.compile(
    r"^(?P<title>.+?)\s*[(\[](?P<year>%s)(?:\s*[-\u2013]\s*(?:\d{2}|%s|present)?)?[)\]]"
    r"(?P<rest>(?:\s*[(\[][^()\[\]]*[)\]])*)\s*$" % (_YEAR, _YEAR),
    re.I,
)
_YEAR_LAST = re.compile(r"^(?P<title>.+?)\s+-\s+(?P<year>%s)$" % _YEAR)
_YEAR_FIRST = re.compile(r"^(?P<year>%s)\s+-\s+(?P<title>.+)$" % _YEAR)
_VOLUME_LAST = re.compile(
    r"^(?P<title>.+?)(?:,|\s+-)?\s+(?:v|vol\.?\s*|volume\s+)(?P<number>\d{1,2}|%s)$" % _YEAR, re.I
)
_VOLUME = re.compile(r"\b(?:v|vol\.?\s*|volume\s+)\d+\b", re.I)
_ISSUES_LAST = re.compile(r"^(?P<title>.+?)\s+#?(?P<first>\d{1,4})\s*-\s*#?(?P<last>\d{1,4})$")
# In a bracket after the year: other books than the issues of the series.
_OTHER_BOOKS = re.compile(
    r"\b(?:annuals?|specials?|one-?shots?|tpbs?|trades?|gn|graphic novels?|hc|hardcovers?|omnibus|collect\w*|deluxe"
    r"|compendium|fr|french|fran\u00e7ais|vf|german|deutsch|spanish|espa\u00f1ol|italian|italiano|portuguese|dutch)\b",
    re.I,
)
_PUBLISHERS = frozenset(
    "marvel dc vertigo image idw boom dynamite valiant oni titan wildstorm aftershock vault zenescope avatar skybound"
    " fantagraphics rebellion humanoids delcourt dargaud dupuis casterman panini".split()
    + ["dark horse", "top cow", "mad cave", "black mask", "action lab"]
)
_PART = re.compile(r"(?:volume|vol|v|book|part|season|annuals?|specials?)\b *\d*$")
_PUBLISHER_SUFFIX = re.compile(r" (?:comics|publishing|press|books|entertainment|studios|productions)$")


def is_shelf(folder, below):
    """Whether ``folder`` only sorts series, as in "DC Comics/Batman (2016)" and "B/Batman (2016)"."""
    dated = _DATED_NAME.match(below)
    title = normalize_title(dated.group("title")) if dated and not _OTHER_BOOKS.search(dated.group("rest")) else ""
    if not title or _PART.match(title):
        return False
    if len(folder) == 1 and folder.isalpha():
        return re.sub(r"^(?:the|an|a) ", "", title).startswith(folder.lower())
    return _is_publisher(folder)


def _is_publisher(folder):
    return _PUBLISHER_SUFFIX.sub("", normalize_title(folder)) in _PUBLISHERS


def is_publisher_shelf(folder, below, files, loose):
    """Whether ``below`` is a series of the publisher ``folder``, as in "DC Comics/Batman", which has no year.

    ``files`` are the comics in ``below``, and one has to carry its name:
    "Batman 001". ``loose`` are the comics in ``folder`` itself. A series can
    have the name of a publisher, and then those carry it: "Marvel 001".
    """
    return (
        _is_publisher(folder)
        and not _PART.match(normalize_title(below))
        and _has_issues_of(below, files)
        and not _has_issues_of(folder, loose)
    )


def _has_issues_of(title, files):
    """Whether a file is named ``title`` and a number, not only a number."""
    return len(_numbered_files(title, files)) > len(_numbered_files("", files))


def _numbered_files(title, files):
    """The issue number and the year, or None, in each file name that is ``title`` or nothing, and a number."""
    found = []
    for path in files:
        name = os.path.splitext(os.path.basename(path))[0].replace("_", " ")
        years = re.findall(r"[(\[](?:[A-Za-z]+\.? )?(%s)(?:-\d{1,2}){0,2}[)\]]" % _YEAR, name)
        name = re.sub(r"[(\[][^()\[\]]*[)\]]", " ", name)
        name = re.sub(r"\bissue\b", " ", _VOLUME.sub(" ", name), flags=re.I)
        number = re.match(r"^(.*?)(?:\s-)?\s*#?\b(\d{1,4})(?:\.\d+)?(?:\s+-\s.*)?$", name.strip())
        if number and normalize_title(number.group(1)) in ("", normalize_title(title)):
            found.append((int(number.group(2)), int(years[-1]) if years else None))
    return found


def read_name(series_name, files):
    """The name of a series folder as Comicarr writes it, "Series (Year)", and whether nothing else can be meant.

    Returns the name as it is unless it gives a title and a year in another
    way. A title may look like one of those ways, as "Space - 1999" does: then
    the second value is False.
    """
    unread = series_name, True
    certain = False
    dated = _DATED_NAME.match(series_name)
    if dated:
        if _OTHER_BOOKS.search(dated.group("rest")):
            return unread
        # "Free Comic Book Day [2012]" is also "Free Comic Book Day 2012".
        certain = normalize_title(series_name) != normalize_title("%s %s" % dated.group("title", "year"))
    else:
        dated = _YEAR_LAST.match(series_name) or _YEAR_FIRST.match(series_name)
    title, year = (dated.group("title"), int(dated.group("year"))) if dated else (series_name, None)

    issues = _ISSUES_LAST.match(title) if year else None
    if issues and int(issues.group("first")) <= int(issues.group("last")):
        title, certain = issues.group("title"), False
    volume = _VOLUME_LAST.match(title)
    if volume:
        title, certain = volume.group("title"), False
        if year is None and len(volume.group("number")) == 4:
            year = int(volume.group("number"))
    if not dated and not volume:
        return unread

    numbered = _numbered_files(title, files)
    if not numbered and (volume or any(_VOLUME.search(os.path.basename(path).replace("_", " ")) for path in files)):
        # "Saga Vol. 1" can be a book that collects the series.
        return unread
    began = {file_year for number, file_year in numbered if number == 1 and file_year}
    if year is None and len(began) == 1:
        year = min(began)
    if year is None or year > time.localtime().tm_year + 1 or any(abs(first - year) > 1 for first in began):
        # No year, or a second run of the series is in the folder.
        return unread
    return "%s (%d)" % (title.strip(), year), certain
