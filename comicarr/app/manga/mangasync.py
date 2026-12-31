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
Manga library scanner — walks MANGA_DIR, groups files by series,
matches against MangaDex metadata, and populates the library.

Provides the manga-specific counterpart to the retired comic library scanner.
"""

import os
import re
import threading
import time
import traceback

from sqlalchemy import select

from comicarr.app.common import series_kind
from comicarr.app.common.filesystem import without_torrent_copies
from comicarr.app.common.library_roots import library_scan_dir
from comicarr.app.core import db, logger, pacing, runtime
from comicarr.app.core.tables import comics, issues
from comicarr.app.imports.scanutil import COMIC_EXTENSIONS, find_best_match, scanned_folder, scanned_folders
from comicarr.app.manga.manga_parser import parse_manga_filename
from comicarr.app.manga.rescan import parse_folder_files
from comicarr.app.series.add import queue_library_import

MANGA_SCAN_STATUS = None
MANGA_SCAN_PROGRESS = {
    "total_files": 0,
    "processed_files": 0,
    "series_found": 0,
    "series_matched": 0,
    "series_imported": 0,
    "current_series": None,
    "errors": [],
}

MANGA_SCAN_RESULTS = None
MANGA_SCAN_ID = None

_SCAN_LOCK = threading.Lock()

# Scan payloads reach the browser, so they carry these generic messages. The
# exception and its traceback go to the server log instead.
_SERIES_SCAN_ERROR = "Could not process this series. See the server log for details."
_FATAL_SCAN_ERROR = "The scan stopped on an error. See the server log for details."
_IMPORT_ERROR = "Could not queue the import. See the server log for details."

MANGA_EXTENSIONS = COMIC_EXTENSIONS

# "Title (2019)" as Comicarr names a folder, and not a part of a series such as "Season 2 (2019)".
_SERIES_FOLDER = re.compile(
    r"(?!(?:volumes?|vol|v|chapters?|ch|books?|parts?|seasons?|specials?|extras?)\b).+ \(\d{4}\)", re.I
)


def mangaScan(scan_dir=None, queue=None):
    """Scan a manga directory for existing manga files.

    Walks the directory tree, groups files by series (using parent directory
    name), parses filenames for chapter/volume info, matches series against
    MangaDex/MAL metadata.

    Series already in the library have their chapters auto-marked as downloaded.
    New/unmatched series are collected into MANGA_SCAN_RESULTS for user
    selection instead of auto-importing.

    Returns dict with scan results.
    """
    global MANGA_SCAN_STATUS, MANGA_SCAN_PROGRESS, MANGA_SCAN_RESULTS, MANGA_SCAN_ID

    if not _SCAN_LOCK.acquire(blocking=False):
        logger.warning("[MANGA-SCAN] Scan already in progress, skipping")
        return {"status": "already_running"}

    manga_dir = scan_dir or library_scan_dir(runtime.current().config, "manga")
    if not manga_dir:
        _SCAN_LOCK.release()
        logger.warning("[MANGA-SCAN] No MANGA_DIR configured, skipping manga scan")
        return {"status": "skipped", "reason": "no_manga_dir"}

    if not os.path.isdir(manga_dir):
        _SCAN_LOCK.release()
        logger.warning("[MANGA-SCAN] Cannot find manga directory: %s" % manga_dir)
        return {"status": "error", "reason": "directory_not_found", "path": manga_dir}

    MANGA_SCAN_STATUS = "scanning"
    MANGA_SCAN_PROGRESS = {
        "total_files": 0,
        "processed_files": 0,
        "series_found": 0,
        "series_matched": 0,
        "series_imported": 0,
        "current_series": None,
        "errors": [],
    }
    MANGA_SCAN_RESULTS = None
    MANGA_SCAN_ID = None

    logger.info("[MANGA-SCAN] Starting manga library scan: %s" % manga_dir)

    results = {
        "status": "completed",
        "series_found": 0,
        "series_matched": 0,
        "existing_updated": 0,
        "chapters_marked_downloaded": 0,
        "scan_results": [],
        "unmatched_series": [],
        "errors": [],
    }

    try:
        series_map = _collect_series_files(manga_dir)

        MANGA_SCAN_PROGRESS["series_found"] = len(series_map)
        results["series_found"] = len(series_map)
        logger.info("[MANGA-SCAN] Found %d series directories" % len(series_map))

        for series_name, files in series_map.items():
            pacing.leave_if_stopping()
            MANGA_SCAN_PROGRESS["current_series"] = series_name

            try:
                existing_result = _check_existing_series(series_name, files)
                if existing_result:
                    results["existing_updated"] += 1
                    results["chapters_marked_downloaded"] += existing_result.get("chapters_downloaded", 0)
                    MANGA_SCAN_PROGRESS["series_imported"] += 1
                elif _is_library_folder(series_name, files, manga_dir):
                    # Only the lookup is skipped: refreshing the series is what reads its files.
                    logger.info("[MANGA-SCAN] Folder '%s' already belongs to a series in the library" % series_name)
                else:
                    match_result = _match_series(os.path.basename(series_name), files)
                    results["scan_results"].append(match_result)
                    if match_result.get("matched"):
                        paths = [path for path, _parsed in files]
                        match_result["folder"] = scanned_folder(manga_dir, series_name, paths)
                        results["series_matched"] += 1
                        MANGA_SCAN_PROGRESS["series_matched"] += 1
                    else:
                        results["unmatched_series"].append(series_name)
            except Exception as e:
                logger.error(
                    "[MANGA-SCAN] Error processing series '%s': %s\n%s" % (series_name, e, traceback.format_exc())
                )
                error_entry = {
                    "series_name": series_name,
                    "file_count": len(files),
                    "matched": False,
                    "error": _SERIES_SCAN_ERROR,
                }
                results["scan_results"].append(error_entry)
                results["errors"].append({"series": series_name, "error": _SERIES_SCAN_ERROR})
                MANGA_SCAN_PROGRESS["errors"].append(_SERIES_SCAN_ERROR)

            MANGA_SCAN_PROGRESS["processed_files"] += len(files)

        MANGA_SCAN_ID = str(int(time.time()))
        MANGA_SCAN_RESULTS = results["scan_results"]

        logger.info(
            "[MANGA-SCAN] Scan complete. Existing updated: %d, New matched: %d/%d, %d chapters marked downloaded"
            % (
                results["existing_updated"],
                results["series_matched"],
                results["series_found"],
                results["chapters_marked_downloaded"],
            )
        )
    except pacing.Stopping:
        logger.info("[MANGA-SCAN] Comicarr is stopping, so the scan was left. Start it again to finish it.")
        results["status"] = "error"
    except Exception as e:
        logger.error("[MANGA-SCAN] Fatal error during scan: %s\n%s" % (e, traceback.format_exc()))
        results["status"] = "error"
        results["errors"].append({"series": "scan", "error": _FATAL_SCAN_ERROR})
        MANGA_SCAN_PROGRESS["errors"].append(_FATAL_SCAN_ERROR)
    finally:
        MANGA_SCAN_STATUS = "completed" if results["status"] != "error" else "error"
        MANGA_SCAN_PROGRESS["current_series"] = None
        _SCAN_LOCK.release()

    return results


def _library_folders(manga_dir):
    """The library's manga folders below manga_dir, or None if the Folder Format puts them all directly there."""
    folder_format = getattr(runtime.current().config, "FOLDER_FORMAT", None) or ""
    if not re.search(r"[^\\/][\\/]+[^\\/]", folder_format):
        return None
    stmt = select(comics.c.ComicLocation).where(
        comics.c.ComicLocation.is_not(None),
        series_kind.manga_sql_clause(comics.c.ComicID, comics.c.ContentType, comics.c.ContentKindSetBy),
    )
    with db.get_engine().connect() as conn:
        folders = [os.path.normpath(location) for location in conn.execute(stmt).scalars() if location]
    root = os.path.normpath(manga_dir) + os.sep
    return {folder[len(root) :] for folder in folders if folder.startswith(root)}


def _series_folder(components, held):
    """The folder of a series in a path: "Aki Mori/Moon Garden (2019)" when the Folder Format is "$Publisher/$Series ($Year)".

    ``held`` are the folders of the library, or None for a format of one level.
    """
    if held is None or len(components) < 2:
        return components[0]
    for end in range(len(components), 0, -1):
        if os.path.join(*components[:end]) in held:
            return os.path.join(*components[:end])
    above, folder = components[:2]
    book = parse_manga_filename("%s.cbz" % folder)
    if (
        _SERIES_FOLDER.fullmatch(folder)
        and not folder.lower().startswith(re.sub(r" \(\d{4}\)$", "", above).lower())
        and (book is None or book["volume_number"] is None)
    ):
        return os.path.join(above, folder)
    return above


def _collect_series_files(manga_dir):
    """Walk manga_dir and group files by series directory.

    Expects structure: manga_dir/Series Name/files.cbz, or a folder of the
    author above it when the Folder Format makes one.
    Returns dict: {series directory relative to manga_dir: [(filepath, parsed_info), ...]}
    """
    series_map = {}
    held = _library_folders(manga_dir)

    for root, dirs, files in os.walk(manga_dir):
        pacing.leave_if_stopping()
        dirs[:] = without_torrent_copies(dirs)
        for filename in files:
            if not any(filename.lower().endswith(ext) for ext in MANGA_EXTENSIONS):
                continue

            filepath = os.path.join(root, filename)
            parsed = parse_manga_filename(filename)

            rel_path = os.path.relpath(root, manga_dir)
            if rel_path == ".":
                series_name = parsed["series_name"] if parsed else _guess_series_from_filename(filename)
            else:
                series_name = _series_folder(rel_path.split(os.sep), held)

            if not series_name:
                logger.fdebug("[MANGA-SCAN] Could not determine series for: %s" % filepath)
                continue

            MANGA_SCAN_PROGRESS["total_files"] += 1

            if series_name not in series_map:
                series_map[series_name] = []
            series_map[series_name].append((filepath, parsed))

    return series_map


def _reparse_series_files(series_name, files, series=None, issues=None):
    """Re-parse a folder with the series BareNumberMode and sibling counts."""
    return parse_folder_files(series, [path for path, _ignored in files], issues=issues, series_name=series_name)


def _guess_series_from_filename(filename):
    """Extract a series name from a filename when no directory context is available."""
    name = os.path.splitext(filename)[0]
    name = re.sub(r"\s+(v?\d+[\.\d]*)$", "", name).strip()
    return name if name else None


def _find_best_match(series_name, results):
    """Find the best matching result from a search results list."""
    return find_best_match(series_name, results)


def _check_existing_series(series_name, files):
    """Check if a manga series already exists in the library.

    If it does, auto-mark chapters as downloaded.
    Returns result dict if series exists, None otherwise.
    """
    with db.get_engine().connect() as conn:
        stmt = select(comics).where(
            comics.c.ComicName == series_name,
            series_kind.manga_sql_clause(comics.c.ComicID, comics.c.ContentType, comics.c.ContentKindSetBy),
        )
        existing = next((dict(row._mapping) for row in conn.execute(stmt)), None)

    if existing:
        logger.info("[MANGA-SCAN] Series '%s' already in library, updating chapter statuses" % series_name)
        with db.get_engine().connect() as issues_conn:
            issue_rows = [
                dict(row._mapping)
                for row in issues_conn.execute(select(issues).where(issues.c.ComicID == existing["ComicID"]))
            ]
        files = _reparse_series_files(series_name, files, series=existing, issues=issue_rows)
        chapters_downloaded = _mark_chapters_downloaded(existing["ComicID"], files)
        return {"chapters_downloaded": chapters_downloaded, "comic_id": existing["ComicID"]}

    return None


def _is_library_folder(series_name, files, manga_dir):
    """True when a manga series in the library is stored in exactly this folder.

    Names are not compared, so a series with a similar title is never taken
    for this one. Anything else is looked up as a new series.
    """
    root = os.path.normpath(manga_dir)
    # Loose files in the scan root are grouped by the name in the file, not by a folder.
    if any(os.path.normpath(os.path.dirname(path)) == root for path, _parsed in files):
        return False
    folder = os.path.join(root, series_name)
    stmt = select(comics.c.ComicLocation).where(
        comics.c.ComicLocation.in_((folder, folder + os.sep)),
        # An add that stopped half way is offered again.
        comics.c.Status != "Loading",
        series_kind.manga_sql_clause(comics.c.ComicID, comics.c.ContentType, comics.c.ContentKindSetBy),
    )
    with db.get_engine().connect() as conn:
        # Some databases also match other capitals or accents, which can be another folder.
        return any(os.path.normpath(location) == folder for location in conn.execute(stmt).scalars())


def _match_series(series_name, files):
    """Match a series against MAL/MangaDex and return structured result.

    Does NOT import — returns match information for user selection.
    """
    from comicarr.app.manga import mangadex

    result = {
        "series_name": series_name,
        "file_count": len(files),
        "matched": False,
        "match": None,
    }

    mal_enabled = getattr(runtime.current().config, "MAL_ENABLED", False)
    mal_client_id = getattr(runtime.current().config, "MAL_CLIENT_ID", None)

    if mal_enabled and mal_client_id:
        from comicarr.app.manga import myanimelist

        logger.info("[MANGA-SCAN] Searching MAL for: %s" % series_name)
        try:
            search_results = myanimelist.search_manga(series_name, limit=5)
            if search_results and search_results.get("results"):
                best_match, best_score = _find_best_match(series_name, search_results["results"])
                if best_match and best_score >= 0.6:
                    manga_id = best_match.get("comicid", "")
                    if manga_id:
                        confidence = int(best_score * 100)
                        if best_score < 1.0:
                            logger.info(
                                "[MANGA-SCAN] MAL fuzzy match for '%s' -> '%s' (%d%%)"
                                % (series_name, best_match.get("name", ""), confidence)
                            )
                        result["matched"] = True
                        result["match"] = {
                            "comicid": manga_id,
                            "name": best_match.get("name", ""),
                            "year": best_match.get("comicyear", ""),
                            "image": best_match.get("comicthumb") or best_match.get("comicimage"),
                            "confidence": confidence,
                            "source": "mal",
                        }
                        return result
        except Exception as e:
            logger.error("[MANGA-SCAN] MAL search failed for '%s': %s" % (series_name, e))

    logger.info("[MANGA-SCAN] Searching MangaDex for: %s" % series_name)
    try:
        search_results = mangadex.search_manga(series_name, limit=5)
    except Exception as e:
        logger.error("[MANGA-SCAN] MangaDex search failed for '%s': %s" % (series_name, e))
        return result

    if not search_results or not search_results.get("results"):
        logger.info("[MANGA-SCAN] No match found for: %s" % series_name)
        return result

    best_match, best_score = _find_best_match(series_name, search_results["results"])

    if not best_match or best_score < 0.6:
        logger.info("[MANGA-SCAN] No confident match for '%s' (best score: %.1f%%)" % (series_name, best_score * 100))
        return result

    manga_id = best_match.get("comicid", "")
    if not manga_id:
        return result

    confidence = int(best_score * 100)
    if best_score < 1.0:
        logger.info(
            "[MANGA-SCAN] Fuzzy match for '%s' -> '%s' (%d%%)" % (series_name, best_match.get("name", ""), confidence)
        )
    else:
        logger.info(
            "[MANGA-SCAN] Matched '%s' to MangaDex: %s (%s)" % (series_name, best_match.get("name", ""), manga_id)
        )

    result["matched"] = True
    result["match"] = {
        "comicid": manga_id,
        "name": best_match.get("name", ""),
        "year": best_match.get("comicyear", ""),
        "image": best_match.get("comicthumb") or best_match.get("comicimage"),
        "confidence": confidence,
        "source": "mangadex",
    }
    return result


def _mark_chapters_downloaded(comic_id, files):
    """Mark chapters as Downloaded based on files found on disk."""
    from comicarr.app.manga.rescan import mark_parsed_files_downloaded

    return mark_parsed_files_downloaded(comic_id, files)


def import_selected_manga(selected_ids, scan_id):
    """Import user-selected manga series from scan results.

    Args:
        selected_ids: List of provider IDs (md-xxx or mal-xxx) to import
        scan_id: Timestamp of the scan these results came from

    Queues them for the mass-add worker and returns how many were queued.
    """
    global MANGA_SCAN_RESULTS, MANGA_SCAN_ID

    if MANGA_SCAN_ID != scan_id:
        return {
            "success": False,
            "error": "Scan results have changed, please review again",
            "stale": True,
        }

    if not selected_ids:
        return {"success": False, "error": "No series selected"}

    results = MANGA_SCAN_RESULTS
    if not results:
        return {"success": False, "error": "No scan results available"}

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
        logger.error("[MANGA-SCAN] Failed to queue the import: %s\n%s" % (e, traceback.format_exc()))
        return {"success": False, "error": _IMPORT_ERROR}

    logger.info("[MANGA-SCAN] Queued %d series to import" % len(selected))
    MANGA_SCAN_RESULTS = None
    MANGA_SCAN_ID = None

    return {"success": True, "queued": len(selected)}


def get_scan_progress():
    """Return current scan progress for UI polling."""
    return {
        "status": MANGA_SCAN_STATUS,
        "progress": MANGA_SCAN_PROGRESS.copy(),
        "scan_id": MANGA_SCAN_ID,
        "results": MANGA_SCAN_RESULTS,
    }
