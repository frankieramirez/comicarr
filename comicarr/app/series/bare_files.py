#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Files in a series' own folder that are named by their issue number, not by the series.

FileChecker matches a file by the series title in its name, so "001.cbz",
"Issue 001.cbz" and Kapowarr's default "Series (2016) Volume 01 Issue 001.cbz"
match nothing. In a folder that belongs to one series the number is enough,
unless something says that the folder holds anything else. Then no file is
taken, as before. Manga have rules of their own in ``app/manga/bare_numbers.py``.
"""

import os
import re
import unicodedata
from typing import NamedTuple

from comicarr.app.common.library_roots import configured_library_roots
from comicarr.app.core import logger, runtime
from comicarr.app.series import queries
from comicarr.app.series.location import retained_locations

_NUMBER = re.compile(
    r"(?:-\s+)?"
    r"(?:(?:v|vol\.?|volume)\s*(?P<volume>\d{1,4})\b[\s-]+)?"
    r"(?:issue|no\.?)?\s*#?(?P<number>\d{1,4})"
    r"(?:\s+of\s+(?P<total>\d{1,3}))?"
    r"(?:\s+-\s+(?P<title>\D+))?",
    re.I,
)
_BRACKETS = re.compile(r"[(\[]([^)\]]*)[)\]]")
_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
_NOT_AN_ISSUE = re.compile(
    r"\b(?:annuals?|specials?|omnibus|tpb|hc|gn|hardcover|graphic novel|previews?|variants?|covers?|ashcan)\b", re.I
)


# The rescan archives an issue whose file has a name that it cannot read, and keeps the file's name.
_HELD = ("Downloaded", "Archived")


class _Reading(NamedTuple):
    number: int
    volume: int | None
    years: frozenset
    total: int | None
    titled: bool


def _plain(text):
    text = unicodedata.normalize("NFKD", text).replace("_", " ")
    return re.sub(r"[\u0300-\u036f'\u2019]", "", text)


def _without_title(name, series_name):
    """``name`` without the series title in front, and whether it was there."""
    name = _plain(name).strip()
    words = re.findall(r"\w+", _plain(series_name or ""))
    if len(words) > 1 and words[0].lower() == "the":
        words = words[1:]
    if not words:
        return name, False
    title = r"^(?:the\s+)?" + r"\W+".join(map(re.escape, words)) + r"\b"
    name, titled = re.subn(title, "", name, flags=re.I)
    return name, bool(titled)


def _read(filename, series_name):
    """What a name says when it holds an issue number and at most the series' own title, else None."""
    name, titled = _without_title(os.path.splitext(filename)[0], series_name)
    if _NOT_AN_ISSUE.search(name):
        return None
    brackets = _BRACKETS.findall(name)
    if any(re.fullmatch(r"\s*\d{1,3}\s*", inside) for inside in brackets):
        # "001 (1).cbz" is a second copy.
        return None
    found = _NUMBER.fullmatch(re.sub(r"\s+", " ", _BRACKETS.sub(" ", name)).strip())
    # Books that collect a series are often called "01 - Title", issues "001 - Title".
    if not found or (found["title"] and len(found["number"]) < 3) or _YEAR.fullmatch(found["number"]):
        return None
    years = {int(year) for year in _YEAR.findall(" ".join(brackets))}
    volume = int(found["volume"]) if found["volume"] else None
    if volume and _YEAR.fullmatch(found["volume"]):
        years.add(volume)
        volume = None
    total = found["total"] or next(
        (m[1] for m in (re.search(r"\bof\s*(\d+)", inside) for inside in brackets) if m), None
    )
    return _Reading(int(found["number"]), volume, frozenset(years), int(total) if total else None, titled)


def _whole(number):
    text = str(number or "").strip(" #'")
    return int(text) if text.isdecimal() else None


def _year(text):
    text = str(text or "")[:4]
    return int(text) if _YEAR.fullmatch(text) else None


def _folder(path):
    return os.path.normcase(os.path.normpath(path)).casefold()


def _is_shared(series):
    """Whether the folder is a library root, or another series keeps files in it."""
    own = _folder(series["ComicLocation"])
    if own in {_folder(root) for root in configured_library_roots(runtime.current().config)}:
        return True
    return any(
        _folder(folder) == own
        for other in queries.list_other_series_locations(series["ComicID"])
        for folder in [other["ComicLocation"], *retained_locations(other)]
        if folder
    )


def _doubt(series, files, last):
    """Why ``files``, (entry, reading) pairs, may not all be issues of ``series``, or None."""
    folder = os.path.basename(os.path.normpath(series["ComicLocation"]))
    folder_year = _YEAR.search(_without_title(folder, series["ComicName"])[0])
    if folder_year and int(folder_year[0]) != _year(series["ComicYear"]):
        return "the folder is named after another year"
    # An import may have chosen another run of the same name. Without a year nothing would tell.
    if not folder_year and not all(reading.years for _, reading in files):
        return "neither the folder nor the files name the year of the series"
    if any(reading.number > last for _, reading in files):
        return "a number is higher than the last known issue"
    if len({reading.volume for _, reading in files if reading.volume}) > 1:
        return "the names give several volumes"
    stems = {}
    for entry, reading in files:
        stem = os.path.splitext(entry["comicfilename"])[0].casefold()
        if stems.setdefault(reading.number, stem) != stem:
            return "two files have the number %s" % reading.number
    if _is_shared(series):
        return "another series uses the folder"
    return None


def bare_files(series, roster, annual_rows, unread, recognized, holds_file):
    """The ``unread`` files of FileChecker that are issues of ``series``, as the rescan lists files.

    A number that a recognized file carries is left alone, and so is an issue
    that is being downloaded or whose own file is still there (``holds_file(location)``).
    """
    by_number = {}
    for row in roster:
        number = _whole(row["Issue_Number"])
        if number is not None:
            by_number.setdefault(number, []).append(row)
    taken = {_whole(entry["JusttheDigits"]) for entry in recognized}
    recorded = {row["Location"] for row in [*roster, *annual_rows] if row["Status"] in _HELD}

    found, new = [], []
    for entry in unread:
        reading = _read(entry["comicfilename"], series["ComicName"])
        if reading is None:
            continue
        # A folder inside may hold annuals, books or another run. Kapowarr has one for each run by default,
        # and its files name the series and the year.
        of_this_run = _year(series["ComicYear"]) in reading.years
        if entry["sub"] and not (reading.titled and of_this_run):
            continue
        # The year beside a volume is the year of the run, not of the issue.
        if reading.volume and reading.years and not of_this_run:
            continue
        rows = by_number.get(reading.number, ())
        if entry["comicfilename"] in recorded:
            if len(rows) == 1 and rows[0]["Location"] == entry["comicfilename"]:
                found.append((entry, reading))
            continue
        if reading.total and reading.total != len(roster):
            continue
        dated = {_year(series["ComicYear"])}
        dated.update(_year(row[field]) for row in rows for field in ("IssueDate", "ReleaseDate"))
        if reading.years <= dated:
            new.append((entry, reading, rows))

    if new:
        doubt = _doubt(series, [(entry, reading) for entry, reading, _ in new], max(by_number, default=0))
        if doubt:
            logger.info(
                "[FILE-RESCAN] %s of the files in %s are named by a number only and were not linked: %s"
                % (len(new), series["ComicLocation"], doubt)
            )
            new = []
    for entry, reading, rows in new:
        if len(rows) != 1 or reading.number in taken:
            continue
        if rows[0]["Status"] in _HELD and holds_file(rows[0]["Location"]):
            continue
        if rows[0]["Status"] == "Snatched":
            # The download on its way decides. If it fails, a later rescan links the file.
            continue
        found.append((entry, reading))

    return [
        {
            "ComicFilename": entry["comicfilename"],
            "ComicLocation": entry["comiclocation"],
            "sub": entry["sub"],
            "ComicSize": entry["comicsize"],
            "JusttheDigits": str(reading.number),
            "AnnualComicID": None,
        }
        for entry, reading in found
    ]
