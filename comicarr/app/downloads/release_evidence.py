#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""When the name of a release may stand in for the name of the file it held.

The search accepts a release for one issue by its name. The file inside is
often called something else: a random name, the number alone, the name without
its year. Everything the file itself says comes first. If it names another
series, issue, volume or year, or says something this cannot place, the answer
is no and the download goes to a person.
"""

import os
import re
import unicodedata
import zipfile

from sqlalchemy import select

from comicarr.app.common import configured, series_kind
from comicarr.app.common.filesystem import is_torrent_copy
from comicarr.app.core import db
from comicarr.app.core.tables import annuals, comics, issues, pipeline_journal
from comicarr.app.downloads import journal
from comicarr.app.library import filechecker
from comicarr.app.search import _release_title

_NOT_THE_COMIC = re.compile(r"(?<![a-z])sample(?![a-z])|covers?[\W_]*only", re.IGNORECASE)
_UUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_LETTER_BESIDE_DIGIT = re.compile(r"[a-z](?=\d)|\d(?=[a-z])", re.IGNORECASE)
_RANDOM_LENGTH = 20


def grabbed_release(release_key, issue_id):
    """The name of the release that was grabbed for this one issue, or None.

    None too when another open grab has the same name: the download may then
    be a pack, or the comic of the other issue.
    """
    row = pipeline_journal.c
    grab = journal.read_one(release_key) if release_key and issue_id else None
    if not grab or not grab["nzbname"] or str(grab["issueid"]) != str(issue_id):
        return None
    shared = select(row.release_key).where(
        row.nzbname == grab["nzbname"], row.issueid != str(issue_id), row.stage.in_(journal.OPEN_STAGES)
    )
    return None if db.select_one(shared) else grab["nzbname"]


def is_comic_name(name):
    """Whether ``name`` is that of a comic file, and not of a release or a folder."""
    from comicarr.app.downloads.postprocess_pipeline import DEFAULT_EXTENSIONS

    return str(name or "").strip().lower().endswith(DEFAULT_EXTENSIONS)


def missing_issue(issue_id):
    """The library's row of an issue or annual that has no file yet, or None.

    A person can say which file it is. Manga goes by its own rules, and a comic
    that the library has is not replaced that way.
    """
    kind = [comics.c[name] for name in ("ContentType", "ContentKindSetBy")]
    for table in (issues, annuals):
        row = db.select_one(
            select(table.c.ComicID, table.c.Issue_Number, table.c.Status, comics.c.ComicName, *kind)
            .select_from(table.join(comics, comics.c.ComicID == table.c.ComicID))
            .where(table.c.IssueID == str(issue_id), *([table.c.Deleted != 1] if table is annuals else []))
        )
        if row:
            return None if row["Status"] in ("Downloaded", "Archived") or series_kind.is_manga(row) else row
    return None


def waiting_comics(row, name, folder):
    """The comics of a download under Needs you, whose journal row is ``row``."""
    from comicarr.app.downloads.postprocess_pipeline import DEFAULT_EXTENSIONS

    # An import that failed has a row of its own. The name of the release is on the grab's.
    grab = journal.read_one(str(row["release_key"]).split("|import:", 1)[0]) or row
    release = grab["nzbname"] or name
    if not (name and folder and release):
        return []
    # The name may be that of the job, or somebody renamed the file since.
    return comics_of(name, folder, release, DEFAULT_EXTENSIONS) or comics_of("", folder, release, DEFAULT_EXTENSIONS)


def only_comic(name, folder, release, extensions):
    """The one comic that the download of ``release`` left in ``folder``, or None."""
    found = comics_of(name, folder, release, extensions)
    return found[0] if len(found) == 1 else None


def comics_of(name, folder, release, extensions):
    """The comics that the download of ``release`` left in ``folder``.

    ``name`` is the file itself when the client said which one it is. Otherwise
    the folder has to be the job's own, named after the release.
    """
    from comicarr.app.downloads.sabnzbd import normalize_release_name

    if name.lower().endswith(extensions):
        path = os.path.join(folder, name)
        return [path] if os.path.isfile(path) and not _NOT_THE_COMIC.search(name) else []
    # SABnzbd appends ".1", ".2" when the folder already exists.
    job = os.path.basename(os.path.normpath(folder))
    if normalize_release_name(release) not in {
        normalize_release_name(job),
        normalize_release_name(re.sub(r"\.\d{1,3}$", "", job)),
    }:
        return []
    return [
        os.path.join(root, file)
        for root, _dirs, files in os.walk(folder)
        for file in files
        if file.lower().endswith(extensions) and not _NOT_THE_COMIC.search(file)
    ]


def _as_searched(name, series):
    """``name`` as the search reads and records it: "DC-Series.2024.No.08.2025.COMIC" is "Series 08 (2025)"."""
    return _release_title.normalize_title(name, series.get("ComicName"), series["ComicYear"])


def name_of_job(folder, release):
    """The name that the folder of the job must have: ``release``, or that of the copy Comicarr made of its torrent."""
    name = os.path.basename(os.path.normpath(folder))
    return name if is_torrent_copy(name) else release


def nothing_against(path, release, series):
    """Whether the comic at ``path`` can be the ``release`` that was grabbed from ``series``."""
    asked = _read(release)
    key, number = _plain(asked["series_name"]), _number(asked["issue_number"])
    if not key or number is None:
        return False
    stem = _as_searched(os.path.splitext(os.path.basename(path))[0].strip(), series)
    return _name_agrees(stem, release, asked, key, number, series) and _tags_agree(path, key, number)


def _name_agrees(stem, release, asked, key, number, series):
    text = _plain(stem)
    if _contains(text, _plain(release)) or (text == key and not key.isdigit()):
        return True
    if stem.isalnum():
        # One word: the number, "batman125", or no word at all.
        numbers = [part for part in (text, text.removeprefix(key)) if part.isdigit()]
        if numbers:
            return number in map(_number, numbers)
        return _is_random(stem)
    if _UUID.fullmatch(stem):
        return True
    said = _read(stem)
    if _plain(said["series_name"]) != key or _number(said["issue_number"]) != number:
        return False
    years = {None, "", "None", asked["issue_year"], str(series["ComicYear"])}
    volumes = {_digits(asked["series_volume"]), _digits(series["ComicVersion"]), str(series["ComicYear"]), ""}
    return (
        said["issue_year"] in years
        and _digits(said["series_volume"]) in volumes
        and said["booktype"] == asked["booktype"]
    )


def _contains(text, part):
    """Whether ``part`` is in ``text`` with its numbers whole: "batman1" is not in "batman125"."""
    before = r"(?<!\d)" if part[:1].isdigit() else ""
    after = r"(?!\d)" if part[-1:].isdigit() else ""
    return bool(part) and re.search(before + part + after, text) is not None


def _is_random(stem):
    """Letters and digits in turns, as in "6f2a9c0be71d4f35a8c1": no words, nothing to go by."""
    return len(stem) >= _RANDOM_LENGTH and len(_LETTER_BESIDE_DIGIT.findall(stem)) * 4 >= len(stem)


def _tags_agree(path, key, number):
    """False when the comic's own ComicInfo.xml names another series or issue."""
    from comicarr.app.metadata import comicinfo

    try:
        tags = comicinfo.read_tags(path)["cr"] if zipfile.is_zipfile(path) else None
    except Exception:
        # What cannot be read says nothing.
        return True
    fields = tags.fields if tags else {}
    series = _plain(fields.get("Series"))
    if series and key not in series and series not in key:
        return False
    return not fields.get("Number") or _number(fields["Number"]) == number


def _read(name):
    return filechecker.FileChecker("", file="%s.cbz" % name, pp_mode=True).listFiles()


def _plain(text):
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", text or "").lower().replace("&", "and"))


def _digits(text):
    return re.sub(r"\D", "", str(text or "")).lstrip("0")


def _number(text):
    text = str(text or "")
    number = configured.issuedigits(str(int(text)) if text.isdecimal() else text) if text else None
    # What the rules cannot read as a number, they call all nines.
    return None if number is None or number >= 9999999999 else number
