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

"""Release and file names of a book that ComicVine lists as a series of its own.

ComicVine calls the second book of a run "Green Lantern Corps: Alpha War" and
gives it one issue. Its files are called "Green Lantern Corps v02 - Alpha War".
"""

import re

from sqlalchemy import select

from comicarr.app.common import series_kind
from comicarr.app.core import db
from comicarr.app.core.tables import comics, issues

BOOK_TYPES = ("TPB", "HC", "GN")

_BETWEEN = r"[\s._:,!?\u2013\u2014-]+"
_PARTS = re.compile(r"\s*:\s+|\s+[-\u2013\u2014]\s+")
_WORD = re.compile(r"[^\W_]+(?:['\u2019][^\W_]+)*|&")
# What may follow the name of the book. Anything else can be another book: "Alpha War Omnibus".
_NAME_ENDS = r"(?=[\s._!?-]*(?:$|[(\[]|(?:(?:19|20)\d\d|tpb|hc|gn|digital|cb[rz7]|pdf)(?![^\W_])))"
# The second "Omnibus" of a run is another book than the first.
_EDITION_WORDS = frozenset(
    "a the of and book part volume vol series edition editions collection collected collections complete omnibus "
    "compendium deluxe library absolute ultimate epic treasury masterworks box set special anniversary tpb hc gn sc "
    "hardcover softcover paperback trade graphic novel color colour comic comics "
    "one two three four five six seven eight nine ten i ii iii iv v vi vii viii ix x".split()
)


def _pattern(name):
    words = [re.sub("['\u2019]", "['\u2019]?", word) for word in _WORD.findall(name)]
    return _BETWEEN.join("(?:&|and)" if word == "&" else word for word in words)


def _names_a_book(name):
    return any(word.lower() not in _EDITION_WORDS and not word.isdigit() for word in _WORD.findall(name))


def _split(title, series_name):
    """``title`` without the volume number before the book's own name, and that number, else None."""
    for part in _PARTS.finditer(series_name or ""):
        series, name = series_name[: part.start()], series_name[part.end() :]
        if not _WORD.search(series) or not _names_a_book(name):
            continue
        found = re.match(
            rf"\s*({_pattern(series)})({_BETWEEN})(?:v|vol|volume)[\s._]*(\d{{1,3}}){_BETWEEN}(?={_pattern(name)}{_NAME_ENDS})",
            title,
            re.IGNORECASE,
        )
        if found:
            joined = "." if "." in found[2] else " - "
            return found[1] + joined + title[found.end() :], int(found[3])
    return None


def without_volume(title, series_name, comic_id):
    """``title`` as the name of the one book ``comic_id``, or as it is.

    Only when the words before and after the volume number are the whole series
    name: "Series v02 - Name (2013)" is "Series - Name (2013)" for "Series: Name".
    """
    split = _split(title, series_name)
    if split is None:
        return title
    row = db.select_one(select(comics).where(comics.c.ComicID == str(comic_id)))
    if not row or (row["Corrected_Type"] or row["Type"]) not in BOOK_TYPES or series_kind.is_manga(row):
        return title
    recorded = re.fullmatch(r"v?0*(\d{1,3})", str(row["ComicVersion"] or ""), re.IGNORECASE)
    if recorded and int(recorded[1]) != split[1]:
        return title
    listed = db.select_all(select(issues.c.IssueID).where(issues.c.ComicID == str(comic_id)).limit(2))
    return split[0] if len(listed) == 1 else title


def unread_books(series, unread):
    """The ``unread`` files of FileChecker that are the one book ``series``, as the rescan lists files."""
    return [
        {
            "ComicFilename": entry["comicfilename"],
            "ComicLocation": entry["comiclocation"],
            "sub": entry["sub"],
            "ComicSize": entry["comicsize"],
            "JusttheDigits": None,
            "AnnualComicID": None,
        }
        for entry in unread
        if without_volume(entry["comicfilename"], series["ComicName"], series["ComicID"]) != entry["comicfilename"]
    ]
