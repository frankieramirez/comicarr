#  Copyright (C) 2025–2026 Comicarr contributors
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

"""Read the release-title shapes the filename parser cannot.

Everything here is anchored on the series being searched for: a prefix is
only dropped when the series name follows it. It must also look like a prefix,
because "1602 Witch Hunter Angela" and "Marvel Two-in-One" are series of their
own.
"""

import html
import re

_SEPARATOR = r"[\s._-]+"

# "059 - ", "059 " or a cover month such as "199603 ".
_READING_ORDER = r"(?:\d{2,4}\s+-\s+|(?:0\d{1,4}|(?:19|20)\d{2}(?:0[1-9]|1[0-2]))[\s._-]+)"

# Publishers seen in front of a series name ("Marvel-Scarlet.Witch...").
_PUBLISHERS = (
    "marvel",
    "dc",
    "image",
    "idw",
    "dark horse",
    "boom",
    "dynamite",
    "valiant",
    "oni press",
    "titan",
    "vertigo",
)

# A bare "webrip" is not in this list on purpose: comic scans are often
# labelled "(Webrip)". It counts as video only next to a video resolution.
_VIDEO = re.compile(
    r"(?<![a-z0-9])(?:"
    r"web[-. ]?dl|blu[-. ]?ray|bd[-. ]?rip|br[-. ]?rip|dvd[-. ]?rip|hdtv|[xh][-. ]?26[45]"
    r"|(?:sd|hd|uhd|\d{3,4}p)[-. ]web[-. ]?rip"
    r"|web[-. ]?rip[-. ](?:sd|hd|uhd|\d{3,4}p)"
    r")(?![a-z0-9])",
    re.IGNORECASE,
)

# How groups on Usenet close the name of a comic: "HYBRID.COMIC.eBook-GRP". A novel says neither
# "comic" nor "manga" there, or names a format that holds text.
_COMIC_EBOOK = re.compile(
    r"(?<![^\W_])(?:comics?|manga)[\s._-]+(?:(?:digital|retail|hybrid)[\s._-]+)*ebook(?![^\W_])", re.IGNORECASE
)
_NOVEL = re.compile(r"(?<![^\W_])(?:epub|mobi|azw3?|novels?)(?![^\W_])", re.IGNORECASE)

# What is left of "&amp;" when an indexer drops the "&" or escapes it twice.
_LOST_AMPERSAND = re.compile(r"(?<!\w)&?amp;", re.IGNORECASE)

_BRACKETED_YEAR = re.compile(r"\[((?:19|20)\d{2})\]")


def _name_pattern(name):
    """Match a series name however its words are joined, or None if empty."""
    words = re.findall(r"[^\W_]+|&", name or "")
    return _SEPARATOR.join(re.escape(word) for word in words) if words else None


def normalize_title(title, series_name, series_year=None):
    """Return ``title`` in the plain "Series 008 (2025)" form where it can be.

    Handles HTML entities, a reading-order number or publisher in front of the
    series name, and "Series 2024 No 08 2025", where the first year is the
    start of the run. A run year other than ``series_year`` is left in place,
    so a release from another run still fails to match.
    """
    title = _LOST_AMPERSAND.sub("&", html.unescape(title))
    name = _name_pattern(series_name)
    if name is None:
        return title
    publishers = "|".join(_name_pattern(publisher) for publisher in _PUBLISHERS)
    title = re.sub(
        r"^\s*%s?(?:(?:%s)(?:[\s._]comics)?\s*-\s*)?(?=%s(?![^\W_]))" % (_READING_ORDER, publishers, name),
        "",
        title,
        flags=re.IGNORECASE,
    )
    run_year = r"(?:%s\(?%s\)?)?" % (_SEPARATOR, re.escape(str(series_year))) if series_year else ""
    numbered = re.match(
        r"(%s)%s%sno[\s._]*(\d+(?:\.\d{1,2}(?!\d))?)(?:%s\(?((?:19|20)\d{2})(?!\d)\)?)?"
        % (name, run_year, _SEPARATOR, _SEPARATOR),
        title,
        flags=re.IGNORECASE,
    )
    if numbered is None:
        return title
    series, number, year = numbered.groups()
    plain = "%s %s" % (series, number) + (" (%s)" % year if year else "")
    return plain + title[numbered.end() :]


def is_comic_ebook(title):
    """Tell whether ``title`` calls itself the eBook of a comic, not of a novel."""
    return bool(_COMIC_EBOOK.search(title)) and not _NOVEL.search(title)


def says_ebook(title):
    """Tell whether ``title`` has the word "eBook". The "ebook" of "Sourcebook" and "The Notebook" is not it."""
    return re.search(r"(?<![^\W_])ebook", title, re.IGNORECASE) is not None


def bracketed_year(title):
    """Return the year of a "[1999]" tag, or None unless exactly one is given."""
    years = set(_BRACKETED_YEAR.findall(title))
    return years.pop() if len(years) == 1 else None


def is_video_release(title, series_name):
    """Tell whether ``title`` carries a video tag the series name does not."""
    return bool(_VIDEO.search(title)) and not _VIDEO.search(series_name or "")
