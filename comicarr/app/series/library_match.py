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

"""Which series of a search is the one in a scanned folder, and whether that is certain.

Many series share a title: four are called "Batman", and their collected and
translated editions are too. The year and the issue numbers on disk tell them
apart. A match that they do not settle is still offered, but not as certain.
"""

import os
import re
import unicodedata
from collections import Counter
from itertools import pairwise

from comicarr.app.imports.scanutil import find_best_match, normalize_title
from comicarr.app.metadata import cv

# What a match that is not certain shows at most, in percent.
_UNSURE_CONFIDENCE = 70

_YEAR = re.compile(r"[(\[](?:[A-Za-z]+\.? )?((?:19|20)\d{2})(?:-\d{1,2}){0,2}[)\]]")
_NUMBER = re.compile(r"(?<![\w.])#?(\d{1,4})(?!\w)")
_VOLUME = re.compile(r"\b(?:v|vol\.?|volume)\s*\d{1,4}\b", re.I)
_BOOK = re.compile(r"\b(?:tpb|hc|gn|ogn|omnibus|hardcover|paperback)\b", re.I)
_NO_ISSUE = re.compile(r"\b(?:annual|special)\b", re.I)
_OTHER_EDITION = re.compile(r"\b(?:translat|reprint)", re.I)


def _title_words(title):
    plain = unicodedata.normalize("NFKD", title.replace("_", " "))
    plain = normalize_title("".join(char for char in plain if not unicodedata.combining(char)))
    return [word for word in plain.split() if word not in ("the", "a", "an", "and")] or plain.split()


def _same_title(title, other):
    """Whether two titles differ in nothing but spelling, "The" and word order."""
    words, others = _title_words(title), _title_words(other)
    return bool(words) and (sorted(words) == sorted(others) or "".join(words) == "".join(others))


def _whole_number(value):
    value = str(value or "").strip()
    return int(value) if value.isascii() and value.isdecimal() else 0


def _start_year(row):
    year = _whole_number(row.get("comicyear"))
    return year if year > 1000 else None


def _last_number(row):
    """The highest issue number that the series can have. A relaunch can start at 934."""
    return max(_whole_number(row.get("issues")), _whole_number(row.get("lastissue")))


def _is_other_edition(row):
    """Whether the series collects or translates another one, which has its title and often its year."""
    description, deck = row.get("description"), row.get("deck")
    kind = cv.get_imprint_volume_and_booktype(
        False, str(row.get("comicyear") or ""), row.get("publisher"), None, description, deck
    )["Type"]
    return kind in ("TPB", "HC", "GN") or bool(_OTHER_EDITION.search("%s %s" % (deck, str(description)[:200])))


class FolderClues:
    """What a folder's title and year and its file names say about the series in it."""

    def __init__(self, title, year, files):
        self.title = title
        self.year = int(year) if year else None
        books = 0
        dated = []  # (issue number, year) of the files that have both
        self.highest = 0
        file_years = []
        lead = re.compile(r"\W*" + r"\W+".join(map(re.escape, re.findall(r"[^\W_]+", title))) + r"(?![^\W_])", re.I)
        for path in files:
            name = os.path.splitext(os.path.basename(path))[0].replace("_", " ")
            name = name if " " in name else name.replace(".", " ")
            if _NO_ISSUE.search(name):
                continue
            years = _YEAR.findall(name)
            file_years.extend(int(found) for found in years[-1:])
            rest = re.sub(r"[(\[].*?[)\]]", " ", name)
            rest = rest[lead.match(rest).end() :] if lead.match(rest) else rest
            # From 1900 it is a year.
            number = next((int(found) for found in _NUMBER.findall(_VOLUME.sub(" ", rest)) if int(found) < 1900), None)
            if _BOOK.search(name) or (number is None and _VOLUME.search(rest)):
                books += 1
            elif number is not None:
                self.highest = max(self.highest, number)
                if years:
                    dated.append((number, int(years[-1])))
        self.has_books = books * 2 > len(files)
        self.first_dated = min(dated, default=None)
        self.first_issue_year = self.first_dated[1] if self.first_dated and self.first_dated[0] <= 1 else None
        # Several runs in one folder: number 5 is there from 2011 and from 2016, or number 1 is newer than number 5.
        dated.sort()
        self.is_mixed = any(
            later < found - 1 or (number == next_number and later > found + 1)
            for (number, found), (next_number, later) in pairwise(dated)
        )
        if self.year:
            older = sum(found < self.year - 1 for found in file_years)
            self.is_mixed = older * 2 > len(file_years)

    @property
    def began(self):
        """The year the series began in, when a folder or the first issue names it."""
        if self.year:
            return self.year
        return None if self.is_mixed else self.first_issue_year

    def _has_room(self, row):
        """Whether the series has the highest number on disk. ComicVine can lack the newest issue."""
        return self.highest <= _last_number(row) + 1

    def _pick(self, rows):
        """The one of ``rows`` that has these files, and whether nothing else could be.

        The numbers on disk rule out the shorter ones. A series that collects or
        translates another has fewer issues than the original.
        """
        room = [row for row in rows if self._has_room(row)]
        originals = [row for row in room if not _is_other_edition(row)]
        room = room if self.has_books else originals or room
        if not room:
            return None, False
        longest = max(room, key=lambda row: _whole_number(row.get("issues")))
        others = [_whole_number(row.get("issues")) for row in room if row is not longest]
        clear = self.has_books == _is_other_edition(longest)
        if others:
            clear = clear and not self.has_books and _whole_number(longest.get("issues")) > max(others)
        return longest, clear

    @property
    def can_be_settled(self):
        """Whether one of many results could be certain."""
        return bool(self.began) and not self.is_mixed

    def same_title(self, rows):
        return [row for row in rows if _same_title(self.title, row.get("name") or "")]

    def certain_match(self, rows, is_all):
        """``_settled_match``, unless another publisher has more series of this title.

        Then it may be a translation, which has the title and often the year of the original.
        """
        found = self._settled_match(rows, is_all)
        if found:
            publishers = Counter(row.get("publisher") for row in self.same_title(rows))
            if publishers[found.get("publisher")] < max(publishers.values()):
                return None
        return found

    def _settled_match(self, rows, is_all):
        """The series that title, year and numbers all point to, or None.

        ``is_all`` says that the search has no other results than ``rows``.
        """
        if self.is_mixed:
            return None
        named = self.same_title(rows)
        only_one = is_all and len(named) == 1
        no_books = is_all and not any(_is_other_edition(row) for row in named)
        if self.began:
            same_year = [row for row in named if _start_year(row) == self.began]
            row, clear = self._pick(same_year)
            if row:
                # Manga are numbered "v01" and are no other edition of anything.
                clear = clear or (self.has_books and no_books and len(same_year) == 1)
                # The folder can name the year of a relaunch and the first issue the one of the series before it.
                clear = clear and not any(
                    _start_year(other) == self.first_issue_year == self.began - 1 for other in named
                )
                return row if clear or only_one else None
            if not is_all:
                return None
            # The first issue can be dated the year after the series began, or before.
            named = [row for row in named if abs((_start_year(row) or 0) - self.began) == 1]
        elif not is_all:
            return None
        elif self.first_dated:
            # Number 13 comes out one year after number 1, or two when issues are late.
            number, year = self.first_dated
            named = [row for row in named if year - number / 6 - 1 <= (_start_year(row) or 0) <= year]
        named = [row for row in named if self._has_room(row)]
        if len(named) > 1 and not self.has_books:
            named = [row for row in named if not _is_other_edition(row)]
        if len(named) != 1:
            return None
        fits = _is_other_edition(named[0]) == self.has_books or not self.highest and not self.has_books
        return named[0] if fits or only_one else None

    def choices(self, rows):
        """The series of this title, likely ones first."""

        def order(row):
            far = abs((_start_year(row) or 0) - self.began) if self.began else 0
            return (
                not self._has_room(row),
                _is_other_edition(row) != self.has_books,
                far,
                -_whole_number(row.get("issues")),
            )

        return sorted(self.same_title(rows), key=order)

    def likely_match(self, rows):
        """The best guess and its confidence in percent, or None and 0."""
        named = self.choices(rows)
        if named:
            return named[0], _UNSURE_CONFIDENCE
        if self.began:
            rows = sorted(rows, key=lambda row: _start_year(row) != self.began)
        row, score = find_best_match(self.title, rows)
        return (row, min(_UNSURE_CONFIDENCE, int(score * 100))) if row and score >= 0.5 else (None, 0)
