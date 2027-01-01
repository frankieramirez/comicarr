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

"""
Comic library scanner — walks COMIC_DIR, groups files by series,
matches against ComicVine metadata, and presents results for user
selection before importing.

Mirrors mangasync.py structure but for comic content with a
scan-then-select flow.
"""

import os
import re
import threading
import time
import traceback
import unicodedata
import zipfile

from sqlalchemy import select

from comicarr.app.common import series_kind
from comicarr.app.common.filesystem import without_torrent_copies
from comicarr.app.common.library_roots import library_scan_dir
from comicarr.app.core import db, logger, pacing, runtime
from comicarr.app.core.tables import comics
from comicarr.app.imports.scanutil import (
    COMIC_EXTENSIONS,
    differs_by_a_word,
    normalize_title,
    scanned_folder,
    scanned_folders,
)
from comicarr.app.metadata import comicinfo
from comicarr.app.metadata.metron import METRON_ID_PREFIX
from comicarr.app.series import folder_names
from comicarr.app.series.add import queue_library_import
from comicarr.app.series.library_match import FolderClues
from comicarr.app.series.rescan import rescan_series

COMIC_SCAN_STATUS = None
COMIC_SCAN_PROGRESS = {
    "total_files": 0,
    "processed_files": 0,
    "series_found": 0,
    "series_matched": 0,
    "series_reconciled": 0,
    "current_series": None,
    "errors": [],
}

COMIC_SCAN_RESULTS = None
COMIC_SCAN_ID = None

_SCAN_LOCK = threading.Lock()

_COMICVINE_PAGE = 100
# ComicVine allows 200 requests an hour. Reading on takes none that a folder still
# needs for its first search, and leaves some to add series with.
_REQUESTS_WITH_READING_ON = 150
_MORE_PAGES = 5
_MAX_CHOICES = 25
# How many scans searched for the series of a folder and were not certain of it. These
# folders go last, or a library with many would use up every hour's requests on them.
_SEARCHED_BEFORE = {}

# Scan payloads reach the browser, so they carry these generic messages. The
# exception and its traceback go to the server log instead.
_SERIES_SCAN_ERROR = "Could not process this series. See the server log for details."
_FATAL_SCAN_ERROR = "The scan stopped on an error. See the server log for details."
_REFUSED_ERROR = (
    "Not checked: Comic Vine allows no more requests for now. "
    "Import the series that matched, then scan again in an hour."
)
_IMPORT_ERROR = "Could not queue the import. See the server log for details."


def comicScan(scan_dir=None):
    """Scan a comic directory for existing comic files.

    Walks the directory tree, groups files by series (using parent directory
    name), matches series against ComicVine, and stores results for user
    selection. Does NOT auto-import.

    Returns dict with scan results.
    """
    global COMIC_SCAN_STATUS, COMIC_SCAN_PROGRESS, COMIC_SCAN_RESULTS, COMIC_SCAN_ID

    if not _SCAN_LOCK.acquire(blocking=False):
        logger.warning("[COMIC-SCAN] Scan already in progress, skipping")
        return {"status": "already_running"}

    comic_dir = scan_dir or library_scan_dir(runtime.current().config, "comic")
    if not comic_dir:
        _SCAN_LOCK.release()
        logger.warning("[COMIC-SCAN] No COMIC_DIR configured, skipping comic scan")
        return {"status": "skipped", "reason": "no_comic_dir"}

    if not os.path.isdir(comic_dir):
        _SCAN_LOCK.release()
        logger.warning("[COMIC-SCAN] Cannot find comic directory: %s" % comic_dir)
        return {"status": "error", "reason": "directory_not_found", "path": comic_dir}

    COMIC_SCAN_STATUS = "scanning"
    COMIC_SCAN_PROGRESS = {
        "total_files": 0,
        "processed_files": 0,
        "series_found": 0,
        "series_matched": 0,
        "series_reconciled": 0,
        "current_series": None,
        "errors": [],
    }
    COMIC_SCAN_RESULTS = None
    COMIC_SCAN_ID = None

    logger.info("[COMIC-SCAN] Starting comic library scan: %s" % comic_dir)

    results = {
        "status": "completed",
        "series_found": 0,
        "series_matched": 0,
        "series_reconciled": 0,
        "scan_results": [],
        "errors": [],
    }

    try:
        series_map = _collect_series_files(comic_dir)

        COMIC_SCAN_PROGRESS["series_found"] = len(series_map)
        results["series_found"] = len(series_map)
        logger.info("[COMIC-SCAN] Found %d series directories" % len(series_map))

        existing_series = _load_existing_series()
        tagged_series = _tagged_series(series_map, existing_series)
        requests = 0
        later = []

        for series_key, files in sorted(series_map.items(), key=lambda item: _SEARCHED_BEFORE.get(item[0], 0)):
            pacing.leave_if_stopping()
            series_name = os.path.basename(series_key)
            COMIC_SCAN_PROGRESS["current_series"] = series_name

            try:
                search = []
                match_result = _match_folder(
                    series_key, files, existing_series, tagged_series.get(series_key), search, root=comic_dir
                )
                requests += bool(search)
                if search and not _is_settled(match_result):
                    if series_key in _SEARCHED_BEFORE:
                        requests += _read_on(match_result, *search, spent=requests)
                    else:
                        later.append((series_key, files, match_result, search))
                    _SEARCHED_BEFORE[series_key] = _SEARCHED_BEFORE.get(series_key, 0) + 1
                if match_result.get("matched"):
                    match_result["folder"] = scanned_folder(comic_dir, series_key, files)
                results["scan_results"].append(match_result)
                if match_result.get("error_code") == "comicvine_refused":
                    results["errors"].append({"series": series_name, "error": _REFUSED_ERROR})
                    if _REFUSED_ERROR not in COMIC_SCAN_PROGRESS["errors"]:
                        COMIC_SCAN_PROGRESS["errors"].append(_REFUSED_ERROR)
                if match_result.get("matched"):
                    results["series_matched"] += 1
                    COMIC_SCAN_PROGRESS["series_matched"] += 1
                if match_result.get("reconciled"):
                    results["series_reconciled"] += 1
                    COMIC_SCAN_PROGRESS["series_reconciled"] += 1
            except Exception as e:
                logger.error(
                    "[COMIC-SCAN] Error processing series '%s': %s\n%s" % (series_name, e, traceback.format_exc())
                )
                error_entry = {
                    "series_name": series_name,
                    "file_count": len(files),
                    "matched": False,
                    "error": _SERIES_SCAN_ERROR,
                }
                results["scan_results"].append(error_entry)
                results["errors"].append({"series": series_name, "error": _SERIES_SCAN_ERROR})
                COMIC_SCAN_PROGRESS["errors"].append(_SERIES_SCAN_ERROR)

            COMIC_SCAN_PROGRESS["processed_files"] += len(files)

        for series_key, files, match_result, search in later:
            pacing.leave_if_stopping()
            was_matched = match_result["matched"]
            requests += _read_on(match_result, *search, spent=requests)
            if match_result["matched"] and not was_matched:
                match_result["folder"] = scanned_folder(comic_dir, series_key, files)
                results["series_matched"] += 1
                COMIC_SCAN_PROGRESS["series_matched"] += 1

        COMIC_SCAN_ID = str(int(time.time()))
        COMIC_SCAN_RESULTS = results["scan_results"]

        logger.info(
            "[COMIC-SCAN] Scan complete. Reconciled: %d, matched: %d/%d series"
            % (results["series_reconciled"], results["series_matched"], results["series_found"])
        )
    except pacing.Stopping:
        logger.info("[COMIC-SCAN] Comicarr is stopping, so the scan was left. Start it again to finish it.")
        results["status"] = "error"
    except Exception as e:
        logger.error("[COMIC-SCAN] Fatal error during scan: %s\n%s" % (e, traceback.format_exc()))
        results["status"] = "error"
        results["errors"].append({"series": "scan", "error": _FATAL_SCAN_ERROR})
        COMIC_SCAN_PROGRESS["errors"].append(_FATAL_SCAN_ERROR)
    finally:
        COMIC_SCAN_STATUS = "completed" if results["status"] != "error" else "error"
        COMIC_SCAN_PROGRESS["current_series"] = None
        _SCAN_LOCK.release()

    return results


def _series_folder_depth():
    """Return the folder level under the library root that names a series.

    The default Folder Format "$Series ($Year)" puts series folders at the
    root (level 0). "$Publisher/$Series ($Year)" puts them one level down.
    """
    folder_format = getattr(runtime.current().config, "FOLDER_FORMAT", None) or ""
    parts = [part for part in re.split(r"[\\/]", folder_format) if part.strip()]
    for index, part in enumerate(parts):
        if "$series" in part.lower():
            return index
    return 0


def _collect_series_files(comic_dir):
    """Walk comic_dir and group files by series directory.

    The series directory sits at the level the Folder Format puts $Series:
    comic_dir/Series Name/files.cbz by default, or
    comic_dir/Publisher/Series Name/files.cbz for "$Publisher/$Series".
    A shallower path uses its deepest folder, so a flat library still scans.
    "DC Comics/Batman (2016)" and "B/Batman (2016)" are read whatever the format,
    "DC Comics/Batman" when the format names no folder above the series.
    Returns dict: {series directory relative to comic_dir: [filepath, ...]}
    """
    series_map = {}
    depth = _series_folder_depth()

    for root, dirs, files in os.walk(comic_dir):
        pacing.leave_if_stopping()
        dirs[:] = without_torrent_copies(dirs)
        files = [name for name in files if name.lower().endswith(COMIC_EXTENSIONS)]
        if not files:
            continue
        rel_path = os.path.relpath(root, comic_dir)
        folder_key = None if rel_path == "." else _series_folder(rel_path.split(os.sep), depth, files, series_map)
        for filename in files:
            filepath = os.path.join(root, filename)
            series_key = folder_key or _guess_series_from_filename(filename)

            if not series_key:
                logger.fdebug("[COMIC-SCAN] Could not determine series for: %s" % filepath)
                continue

            COMIC_SCAN_PROGRESS["total_files"] += 1

            if series_key not in series_map:
                series_map[series_key] = []
            series_map[series_key].append(filepath)

    return series_map


def _series_folder(components, depth, files, series_map):
    """The part of a path below the library that is the folder of the series; ``files`` are the comics in it.

    ``series_map`` has the comics of every folder above, because the walk comes to them first.
    """
    level = min(depth, len(components) - 1)
    if level + 1 < len(components):
        folder, below = components[level : level + 2]
        if folder_names.is_shelf(folder, below):
            level += 1
        elif depth == 0:
            series_key = os.path.join(folder, below)
            if series_key in series_map or (
                len(components) == 2
                and folder_names.is_publisher_shelf(folder, below, files, series_map.get(folder, []))
            ):
                level += 1
    return os.path.join(*components[: level + 1])


def _guess_series_from_filename(filename):
    """Extract a series name from a filename when no directory context is available."""
    name = os.path.splitext(filename)[0]
    if not name or name.startswith("."):
        return None
    name = re.sub(r"\s+(#?\d+[\.\d]*)$", "", name).strip()
    name = re.sub(r"\s*\(\d{4}\)\s*$", "", name).strip()
    return name if name else None


def _load_existing_series():
    """Index existing comic series by normalized display names."""
    existing = {}
    try:
        with db.get_engine().connect() as conn:
            stmt = select(
                comics.c.ComicID,
                comics.c.ComicName,
                comics.c.ComicSortName,
                comics.c.DynamicComicName,
                comics.c.ComicYear,
                comics.c.ComicLocation,
            ).where(series_kind.comic_sql_clause(comics.c.ComicID, comics.c.ContentType, comics.c.ContentKindSetBy))
            for row in conn.execute(stmt):
                row_dict = dict(row._mapping)
                for name in (
                    row_dict.get("ComicName", ""),
                    row_dict.get("ComicSortName", ""),
                    row_dict.get("DynamicComicName", ""),
                ):
                    normalized_name = normalize_title(name) if name else ""
                    if not normalized_name:
                        continue
                    candidates = existing.setdefault(normalized_name, [])
                    if not any(candidate["ComicID"] == row_dict["ComicID"] for candidate in candidates):
                        candidates.append(row_dict)
    except Exception as e:
        logger.error("[COMIC-SCAN] Error loading existing series: %s" % e)
    return existing


def _split_trailing_year(series_name):
    """Return a folder's display title and optional trailing series year."""
    match = re.match(r"^(?P<title>.+?)\s*\((?P<year>\d{4})\)\s*$", series_name)
    if not match:
        return series_name, None
    return match.group("title").strip(), match.group("year")


def _series_titled(title, year, existing_series):
    """Every existing series with exactly this title, and of ``year`` if it is given.

    A Mac can store an accent as a character of its own. Only such a title is
    compared without accents too, when no series has it with them.
    """
    for name in (title, "".join(char for char in title if not unicodedata.combining(char))):
        found = existing_series.get(normalize_title(name), [])
        if year:
            found = [series for series in found if str(series.get("ComicYear") or "") == year]
        if found:
            return found
    return []


def _find_existing_series(series_name, existing_series):
    """Return one unambiguous existing series for a scanned folder name."""
    candidates = _series_titled(*_split_trailing_year(series_name), existing_series)
    return candidates[0] if len(candidates) == 1 else None


def _series_directory(files):
    """Return the scanned series directory shared by a group of files."""
    if len(files) == 1:
        return os.path.dirname(files[0])
    return os.path.commonpath(files)


def _not_checked(result):
    """The result of a folder that ComicVine refused to search for."""
    result["error"] = _REFUSED_ERROR
    result["error_code"] = "comicvine_refused"
    return result


def _reconcile_existing_series(existing_series, files):
    """Point an existing series at scanned files, then reuse the issue rescan."""
    comic_id = existing_series["ComicID"]
    scanned_location = _series_directory(files)
    previous_location = existing_series.get("ComicLocation")
    changed_location = os.path.normcase(os.path.normpath(str(previous_location or ""))) != os.path.normcase(
        os.path.normpath(scanned_location)
    )

    if changed_location:
        db.upsert("comics", {"ComicLocation": scanned_location}, {"ComicID": comic_id})

    try:
        rescan_series(comic_id)
    except Exception:
        if changed_location:
            db.upsert("comics", {"ComicLocation": previous_location}, {"ComicID": comic_id})
        raise
    # The scan can come to another folder of this series.
    existing_series["ComicLocation"] = scanned_location


def _is_below(path, folder):
    """Whether ``path`` is ``folder`` or in it."""
    return os.path.join(os.path.realpath(path), "").startswith(os.path.join(os.path.realpath(folder), ""))


def _is_kept_elsewhere(existing, files):
    """Whether a series of the library has a folder of its own that does not hold ``files``."""
    location = existing.get("ComicLocation")
    if not location or not os.path.isdir(location):
        return False
    return not _is_below(_series_directory(files), location)


def _has_comics(folder):
    return any(name.lower().endswith(COMIC_EXTENSIONS) for _, _, names in os.walk(folder) for name in names)


def _is_of_another_year(existing, series_name, files, needs_year=False):
    """Whether files that are not in the folder of this series begin with an issue of another year.

    With ``needs_year`` also when their names do not tell.
    """
    year = str(existing.get("ComicYear") or "")
    if os.path.normpath(existing.get("ComicLocation") or "") == _series_directory(files) or not year.isdecimal():
        return False
    began = FolderClues(series_name, None, files).began
    return abs(began - int(year)) > 1 if began else needs_year


def _keeps_its_folder(existing, series_name, files, root):
    """Whether a series with comics in its own folder stays there when the scan finds it in ``files`` too.

    Not when this scan does not see its folder, as after the library was copied,
    when the folder is a part of the scanned one, or when only the scanned one has the year.
    """
    location = existing["ComicLocation"]
    year = _split_trailing_year(series_name)[1]
    return bool(
        root
        and _is_below(location, root)
        and not _is_below(location, _series_directory(files))
        and (not year or year == _split_trailing_year(os.path.basename(os.path.normpath(location)))[1])
    )


def _match_folder(series_key, files, existing_series, tagged=None, search=None, root=None):
    """``_match_series`` for a folder, also when its name is not "Series" or "Series (Year)".

    A name that has to be read, and a series below a publisher or a letter,
    only count with a ComicVine series of the same title and year. Without one
    the folder is searched for by its whole name, if that can be a title.
    """
    series_name = os.path.basename(series_key)
    name, certain = folder_names.read_name(series_name, files)
    # "DC Comics/Batman" gives no year to compare, so it is matched like "Batman" alone.
    is_sorted = series_key.count(os.sep) > _series_folder_depth()
    on_shelf = is_sorted and folder_names.is_shelf(os.path.basename(os.path.dirname(series_key)), series_name)
    if not on_shelf and (name == series_name or _find_existing_series(series_name, existing_series)):
        return _match_series(series_name, files, existing_series, tagged, search, root, is_sorted)

    result = {
        "series_name": series_name,
        "file_count": len(files),
        "matched": False,
        "already_in_library": False,
        "match": None,
    }
    existing = _find_existing_series(name, existing_series)
    if existing and _is_kept_elsewhere(existing, files):
        logger.info("[COMIC-SCAN] The series of '%s' has another folder in the library" % series_name)
    else:
        result = _match_series(name, files, existing_series, tagged, search, root)
        result["series_name"] = series_name
        if result.get("reconciled") or result.get("error"):
            return result
        title, year = _split_trailing_year(name)
        match = result["match"]
        if match and str(match["year"]) == year and not differs_by_a_word(title, match["name"]):
            return result
        result["matched"], result["match"] = False, None
    if not certain and not on_shelf:
        whole_search = []
        whole = _match_series(series_name, files, existing_series, search=whole_search)
        if whole["matched"] or whole.get("error"):
            if search is not None:
                search[:] = whole_search
            return whole
    return result


_COMICVINE_BATCH = 100


def _tagged_issue_id(title, files):
    """The ComicVine issue id in the tags of one CBZ file of a folder, or None.

    None as well when the tags name another series than ``title``.
    """
    cbz = sorted(path for path in files if path.lower().endswith(".cbz"))
    if not cbz:
        return None
    try:
        # Annuals, specials and collected editions usually sort to an end.
        with zipfile.ZipFile(cbz[len(cbz) // 2]) as archive:
            tags = comicinfo.zip_fields(archive)
    except Exception as e:
        logger.fdebug("[COMIC-SCAN] Could not read the tags of a file in '%s': %s" % (title, e))
        return None
    if normalize_title(tags.get("Series", "")) != normalize_title(title):
        return None
    return comicinfo.comicvine_issue_id(tags)


def _is_tagged_series(title, year, files, row):
    """True when title, year and number of files of a folder agree with a ComicVine series."""
    return bool(
        row
        and normalize_title(title)
        and normalize_title(row["name"]) == normalize_title(title)
        and row["comicyear"] == year
        # A collected edition can share title and year with the issues it collects.
        and len(files) <= int(row["issues"])
    )


def _tagged_series(series_map, existing_series):
    """The ComicVine series of new folders whose files are tagged, by folder.

    Two requests identify up to 100 folders, where a search identifies one. A
    folder is left out, and searched for, unless its title and year are those of
    the series ComicVine names for the tagged issue.
    """
    from comicarr.app.metadata import cv
    from comicarr.app.search import mb

    config = runtime.current().config
    if config.COMICVINE_API in (None, "None") or (config.USE_METRON_SEARCH and runtime.current().metron_api):
        return {}

    tagged = []
    for series_key, files in series_map.items():
        pacing.leave_if_stopping()
        series_name, _certain = folder_names.read_name(os.path.basename(series_key), files)
        title, year = _split_trailing_year(series_name)
        if year and not _find_existing_series(series_name, existing_series):
            COMIC_SCAN_PROGRESS["current_series"] = series_name
            issue_id = _tagged_issue_id(title, files)
            if issue_id:
                tagged.append((series_key, issue_id))

    matches = {}
    for start in range(0, len(tagged), _COMICVINE_BATCH):
        pacing.leave_if_stopping()
        batch = tagged[start : start + _COMICVINE_BATCH]
        if len(batch) < 3:
            # Searching takes no more requests.
            break
        COMIC_SCAN_PROGRESS["current_series"] = os.path.basename(batch[0][0])
        try:
            issues = cv.getComic(None, "import", comicidlist=[issue_id for _key, issue_id in batch])
            series_ids = {issue["IssueID"]: issue["ComicID"] for issue in issues}
            rows = mb.series_by_id(list(dict.fromkeys(series_ids.values()))) if series_ids else {}
            if not rows:
                break
            for series_key, issue_id in batch:
                row = rows.get(series_ids.get(issue_id))
                title, year = _split_trailing_year(
                    folder_names.read_name(os.path.basename(series_key), series_map[series_key])[0]
                )
                if _is_tagged_series(title, year, series_map[series_key], row):
                    matches[series_key] = row
        except Exception as e:
            logger.warn("[COMIC-SCAN] Could not look up tagged files, searching by name: %s" % e)
    logger.info("[COMIC-SCAN] Tagged files identify %d series" % len(matches))
    return matches


def _match_entry(series, confidence, is_certain=True):
    """What the scan results show of a ComicVine series."""
    entry = {
        "comicid": series.get("comicid"),
        "name": series.get("name", ""),
        "year": series.get("comicyear", ""),
        "publisher": series.get("publisher", ""),
        "issues": series.get("issues", "0"),
        "image": series.get("comicthumb") or series.get("comicimage"),
        "confidence": confidence,
    }
    if not is_certain:
        entry["unsure"] = True
    return entry


_CHOICE_FIELDS = (
    ("comicid", "comicid"),
    ("name", "name"),
    ("year", "comicyear"),
    ("publisher", "publisher"),
    ("issues", "issues"),
)


def _is_settled(result):
    return result["matched"] and not result["match"].get("unsure")


def _judge(result, clues, rows, is_all):
    """Put the best of the rows of a search into the result of its folder."""
    certain = clues.certain_match(rows, is_all)
    best, confidence = (certain, 100) if certain else clues.likely_match(rows)
    if best:
        result["matched"] = True
        result["match"] = _match_entry(best, confidence, is_certain=bool(certain))
    result.pop("choices", None)
    choices = [] if certain else clues.choices(rows)[:_MAX_CHOICES]
    if len(choices) > 1:
        # The page offers these instead of the match, which is the first of them.
        result["choices"] = [{field: row.get(name) for field, name in _CHOICE_FIELDS} for row in choices]


def _is_series(existing, choice):
    """Whether a result of the search is this series of the library."""
    comicid = str(choice["comicid"])
    # Metron has ids of its own.
    return comicid == existing["ComicID"] or (
        comicid.startswith(METRON_ID_PREFIX) and str(choice["year"]) == str(existing["ComicYear"])
    )


def _leave_out(result, existing):
    """Do not offer a series that the library has in another folder."""
    choices = [choice for choice in result.pop("choices", ()) if not _is_series(existing, choice)]
    if result["matched"] and _is_series(existing, result["match"]):
        result["matched"] = bool(choices)
        result["match"] = {**result["match"], **choices[0], "image": None} if choices else None
    if len(choices) > 1:
        result["choices"] = choices


def _reconciled(result, existing, files, is_kept=False):
    """The result of a folder whose series is in the library."""
    if is_kept:
        # Its folder is read last, so that an issue in both is Downloaded.
        rescan_series(existing["ComicID"], archive=_series_directory(files))
        rescan_series(existing["ComicID"])
        logger.info("[COMIC-SCAN] '%s' keeps its folder %s" % (result["series_name"], existing["ComicLocation"]))
    else:
        _reconcile_existing_series(existing, files)
    result.update(
        matched=False, match=None, already_in_library=True, existing_comic_id=existing["ComicID"], reconciled=True
    )
    logger.info("[COMIC-SCAN] Reconciled existing series '%s'" % result["series_name"])
    return result


def _newest_year(rows):
    """About the year in which ComicVine got these series. A few can have a later year by mistake."""
    years = sorted((int(row["comicyear"]) for row in rows if str(row["comicyear"]).isdecimal()), reverse=True)
    return years[min(4, len(years) - 1)] if years else 0


def _read_on(result, clues, rows, seen, total, spent):
    """Look for the series of a folder in the rest of its search results. Returns how many requests that took.

    A well-known title has thousands. They are in the order in which ComicVine
    got them, so the year of the folder tells where to look: each request halves
    the pages that are left. ``spent`` is how many requests this scan made before.
    """
    from comicarr.app.search import mb

    requests = 0
    if not clues.can_be_settled or mb.provider_of_series_search() == "metron":
        return requests
    COMIC_SCAN_PROGRESS["current_series"] = result["series_name"]
    first, last = 1, (total - 1) // _COMICVINE_PAGE
    while (
        first <= last
        and requests < _MORE_PAGES
        and spent + requests < _REQUESTS_WITH_READING_ON
        and not _is_settled(result)
    ):
        page = (first + last) // 2
        requests += 1
        try:
            found = mb.findComic(
                clues.title,
                "series",
                issue=None,
                limit=_COMICVINE_PAGE,
                offset=page * _COMICVINE_PAGE,
                sort="id:asc",
                strict=True,
                plain=True,
            )["results"]
            seen.update(row["comicid"] for row in found)
            rows.extend(clues.same_title(found))
            if rows:
                _judge(result, clues, rows, is_all=len(seen) >= total)
        except mb.ComicVineRefused as e:
            logger.warn("[COMIC-SCAN] ComicVine refused to go on with '%s': %s" % (clues.title, e))
            # Enough for no other folder to read on in this scan.
            return _REQUESTS_WITH_READING_ON
        except Exception as e:
            logger.warn("[COMIC-SCAN] Could not read on for '%s': %s" % (clues.title, e))
            break
        if _newest_year(found) < clues.began:
            first = page + 1
        else:
            last = page - 1
    return requests


def _match_series(series_name, files, existing_series, tagged=None, search=None, root=None, needs_year=False):
    """Match a series folder against ComicVine and return structured result.

    ``tagged`` is the ComicVine series its files are tagged with, when known.
    ``search`` is a list that takes what ``_read_on`` needs, when ComicVine answered a search.
    ``root`` is the folder that is scanned.
    ``needs_year`` links a library series to another folder only if a file name says that it is this run.
    """
    from comicarr.app.search import mb

    result = {
        "series_name": series_name,
        "file_count": len(files),
        "matched": False,
        "already_in_library": False,
        "match": None,
    }

    # A "Series (2016)" folder searches ComicVine for "Series"; the year
    # then picks between volumes that share the title.
    search_title, folder_year = _split_trailing_year(series_name)
    existing = _find_existing_series(series_name, existing_series)
    if not existing and not folder_year:
        # With several runs in the library, the folder is that of the one that has it.
        located = [
            series
            for series in _series_titled(series_name, None, existing_series)
            if series.get("ComicLocation") and os.path.normpath(series["ComicLocation"]) == _series_directory(files)
        ]
        existing = located[0] if len(located) == 1 else None
    if existing:
        has_own = _is_kept_elsewhere(existing, files) and _has_comics(existing["ComicLocation"])
        is_kept = has_own and _keeps_its_folder(existing, series_name, files, root)
        # Without a year in its name, another folder can hold another run of the title. The search tells.
        if folder_year or not (has_own or _is_of_another_year(existing, series_name, files, needs_year)):
            return _reconciled(result, existing, files, is_kept)

    if tagged:
        logger.info("[COMIC-SCAN] The tags in '%s' name ComicVine series %s" % (series_name, tagged["comicid"]))
        result["matched"] = True
        result["match"] = _match_entry(tagged, 100)
        return result

    if _REFUSED_ERROR in COMIC_SCAN_PROGRESS["errors"]:
        # ComicVine refused an earlier search of this scan, and its limit is counted by the hour.
        return _not_checked(result)
    logger.info("[COMIC-SCAN] Searching ComicVine for: %s" % search_title)
    # Metron's results are read to the end for every search.
    limit = 10000 if mb.provider_of_series_search() == "metron" else _COMICVINE_PAGE
    try:
        search_results = mb.findComic(
            search_title,
            "series",
            issue=None,
            limit=limit,
            strict=True,
            plain=True,
        )
    except mb.ComicVineRefused as e:
        logger.warn("[COMIC-SCAN] ComicVine refused the search for '%s': %s" % (series_name, e))
        return _not_checked(result)
    except Exception as e:
        logger.error("[COMIC-SCAN] ComicVine search failed for '%s': %s" % (series_name, e))
        result["error"] = "ComicVine search failed. See the server log for details."
        return result

    if (search_results or {}).get("error"):
        # Metron did not answer, which is not the same as no match.
        result["error"] = search_results["error"]
        return result

    comic_list = (search_results or {}).get("results", [])
    total = (search_results or {}).get("pagination", {}).get("total", len(comic_list))
    clues = FolderClues(search_title, folder_year, files)
    _judge(result, clues, comic_list, is_all=total <= limit)
    if search is not None:
        search += [clues, clues.same_title(comic_list), {row["comicid"] for row in comic_list}, total]

    if existing:
        if _is_settled(result) and _is_series(existing, result["match"]):
            return _reconciled(result, existing, files, is_kept)
        _leave_out(result, existing)
        if search:
            # Reading on would offer it again.
            search[-1] = 0
    match = result["match"]
    if not match:
        logger.info("[COMIC-SCAN] No match found for: %s" % series_name)
    else:
        logger.info(
            "[COMIC-SCAN] %s '%s' to ComicVine: %s (%s, %s)"
            % (
                "Matched" if _is_settled(result) else "Not certain, matched",
                series_name,
                match["name"],
                match["year"],
                match["comicid"],
            )
        )

    return result


def _with_choices(results, folders):
    """The scan results with the series that a person chose for a folder as its match.

    ``folders`` gives the folder of each chosen series, "" for loose files. None when the scan did
    not offer it for that folder.
    """
    results = [dict(result) for result in results]
    for series_id, folder in folders.items():
        for result in results:
            choice = next((row for row in result.get("choices", ()) if row["comicid"] == series_id), None)
            if choice and (result.get("folder") or "") == folder:
                result["match"] = choice
                break
        else:
            return None
    return results


def import_selected_series(selected_ids, scan_id, chosen_folders=None):
    """Import user-selected series from scan results.

    Args:
        selected_ids: List of ComicVine IDs to import
        scan_id: Timestamp of the scan these results came from
        chosen_folders: The folder of each selected series that a person chose instead of the match

    Queues them for the mass-add worker and returns how many were queued.
    """
    global COMIC_SCAN_RESULTS, COMIC_SCAN_ID

    if COMIC_SCAN_ID != scan_id:
        return {
            "success": False,
            "error": "Scan results have changed, please review again",
            "stale": True,
        }

    if not selected_ids:
        return {"success": False, "error": "No series selected"}

    results = COMIC_SCAN_RESULTS
    if not results:
        return {"success": False, "error": "No scan results available"}
    results = _with_choices(results, chosen_folders or {})
    if results is None:
        return {"success": False, "error": "Some selected series are not in the scan results"}

    matches = {r["match"]["comicid"]: r["match"] for r in results if r.get("matched") and r.get("match")}
    folders = scanned_folders(results)
    selected = list(dict.fromkeys(selected_ids))
    if not all(series_id in matches for series_id in selected):
        return {"success": False, "error": "Some selected series are not in the scan results"}

    try:
        queue_library_import(
            [
                {
                    "comicid": series_id,
                    "comicname": matches[series_id].get("name"),
                    "seriesyear": matches[series_id].get("year"),
                    "folder": folders[series_id],
                }
                for series_id in selected
            ]
        )
    except Exception as e:
        logger.error("[COMIC-SCAN] Failed to queue the import: %s\n%s" % (e, traceback.format_exc()))
        return {"success": False, "error": _IMPORT_ERROR}

    logger.info("[COMIC-SCAN] Queued %d series to import" % len(selected))
    COMIC_SCAN_RESULTS = None
    COMIC_SCAN_ID = None

    return {"success": True, "queued": len(selected)}


def get_scan_progress():
    """Return current scan progress for UI polling."""
    return {
        "status": COMIC_SCAN_STATUS,
        "progress": COMIC_SCAN_PROGRESS.copy(),
        "scan_id": COMIC_SCAN_ID,
        "results": COMIC_SCAN_RESULTS,
    }
