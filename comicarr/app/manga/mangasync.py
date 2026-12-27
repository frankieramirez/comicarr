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
import unicodedata

from sqlalchemy import select

from comicarr.app.common import series_kind
from comicarr.app.common.library_roots import library_scan_dir
from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import comics, issues
from comicarr.app.imports.scanutil import (
    COMIC_EXTENSIONS,
    find_best_match,
    find_existing_series,
    index_series_titles,
)
from comicarr.app.manga.manga_parser import parse_manga_filename
from comicarr.app.manga.rescan import mark_parsed_files_downloaded, parse_folder_files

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
_IMPORT_ERROR = "Import failed. See the server log for details."

MANGA_EXTENSIONS = COMIC_EXTENSIONS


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

        library = _load_library()

        for series_name, files in series_map.items():
            MANGA_SCAN_PROGRESS["current_series"] = series_name

            try:
                existing_result = _check_existing_series(series_name, files, manga_dir, library)
                if existing_result:
                    results["existing_updated"] += 1
                    results["chapters_marked_downloaded"] += existing_result.get("chapters_downloaded", 0)
                    MANGA_SCAN_PROGRESS["series_imported"] += 1
                else:
                    match_result = _match_series(series_name, files)
                    results["scan_results"].append(match_result)
                    if match_result.get("matched"):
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


def _collect_series_files(manga_dir):
    """Walk manga_dir and group files by series directory.

    Expects structure: manga_dir/Series Name/files.cbz
    Returns dict: {series_name: [(filepath, parsed_info), ...]}
    """
    series_map = {}

    for root, _dirs, files in os.walk(manga_dir):
        for filename in files:
            if not any(filename.lower().endswith(ext) for ext in MANGA_EXTENSIONS):
                continue

            filepath = os.path.join(root, filename)
            parsed = parse_manga_filename(filename)

            rel_path = os.path.relpath(root, manga_dir)
            if rel_path == ".":
                series_name = parsed["series_name"] if parsed else _guess_series_from_filename(filename)
            else:
                series_name = rel_path.split(os.sep)[0]

            if not series_name:
                logger.fdebug("[MANGA-SCAN] Could not determine series for: %s" % filepath)
                continue

            MANGA_SCAN_PROGRESS["total_files"] += 1

            if series_name not in series_map:
                series_map[series_name] = []
            series_map[series_name].append((filepath, parsed))

    return series_map


def _guess_series_from_filename(filename):
    """Extract a series name from a filename when no directory context is available."""
    name = os.path.splitext(filename)[0]
    name = re.sub(r"\s+(v?\d+[\.\d]*)$", "", name).strip()
    return name if name else None


def _find_best_match(series_name, results):
    """Find the best matching result from a search results list."""
    return find_best_match(series_name, results)


def _load_library():
    """Manga series already in the library, indexed by folder, name and title."""
    stmt = select(
        comics.c.ComicID,
        comics.c.ComicName,
        comics.c.ComicSortName,
        comics.c.DynamicComicName,
        comics.c.ComicYear,
        comics.c.ComicLocation,
    ).where(series_kind.manga_sql_clause(comics.c.ComicID, comics.c.ContentType, comics.c.ContentKindSetBy))
    with db.get_engine().connect() as conn:
        rows = [dict(row._mapping) for row in conn.execute(stmt)]

    folders = {}
    names = {}
    real_parents = {}
    for row in rows:
        if row.get("ComicLocation"):
            folders.setdefault(_folder_key(row["ComicLocation"], real_parents), row)
        names.setdefault(row.get("ComicName"), []).append(row)
    return {"folders": folders, "names": names, "titles": index_series_titles(rows), "real_parents": real_parents}


def _folder_key(folder, real_parents):
    """A spelling of ``folder`` that ignores trailing slashes and a symlinked library root.

    Only the parent is resolved, once per parent: resolving every series
    folder costs a round trip each on a network share.
    """
    parent, name = os.path.split(os.path.normpath(folder))
    if parent not in real_parents:
        real_parents[parent] = os.path.realpath(parent)
    return os.path.normcase(os.path.join(real_parents[parent], name))


def _is_same_folder(stored, folder):
    try:
        return bool(stored) and os.path.samefile(stored, folder)
    except OSError:
        return False


def _find_owned_series(series_name, files, manga_dir, library):
    """Return ``(series row, whether to mark its chapters)`` for a scanned folder.

    A folder that only shares its title with a series is known, but its files
    are not where the library reads that series, so they own no chapter.
    """
    scan_root = os.path.normpath(manga_dir)
    folder = None
    # Loose files in the scan root are grouped by the name in the file, not by a folder.
    if any(os.path.normpath(os.path.dirname(path)) != scan_root for path, _parsed in files):
        folder = os.path.join(scan_root, series_name)
        owned = library["folders"].get(_folder_key(folder, library["real_parents"]))
        if owned:
            return owned, True

    named = library["names"].get(series_name, ())
    if len(named) == 1:
        return named[0], True

    if folder:
        # Some file systems spell accents decomposed; the library stores them composed.
        owned = find_existing_series(unicodedata.normalize("NFC", series_name), library["titles"])
        if owned:
            return owned, _is_same_folder(owned.get("ComicLocation"), folder)
    return None, False


def _check_existing_series(series_name, files, manga_dir, library):
    """Check if a manga series already exists in the library.

    If it does, auto-mark chapters as downloaded.
    Returns result dict if series exists, None otherwise.
    """
    owned, mark = _find_owned_series(series_name, files, manga_dir, library)
    if not owned:
        return None
    comic_id = owned["ComicID"]
    if not mark:
        logger.info(
            "[MANGA-SCAN] Series '%s' already in library at %s, leaving its chapter statuses alone"
            % (series_name, owned.get("ComicLocation"))
        )
        return {"chapters_downloaded": 0, "comic_id": comic_id}

    with db.get_engine().connect() as conn:
        existing = next(
            (dict(row._mapping) for row in conn.execute(select(comics).where(comics.c.ComicID == comic_id))), None
        )
        if not existing:
            return None
        issue_rows = [dict(row._mapping) for row in conn.execute(select(issues).where(issues.c.ComicID == comic_id))]

    logger.info("[MANGA-SCAN] Series '%s' already in library, updating chapter statuses" % series_name)
    # Parsed as a series rescan parses them, so that both record the same files.
    parsed = parse_folder_files(existing, sorted(path for path, _parsed in files), issues=issue_rows)
    return {"chapters_downloaded": _mark_chapters_downloaded(comic_id, parsed), "comic_id": comic_id}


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
    return mark_parsed_files_downloaded(comic_id, files)


def import_selected_manga(selected_ids, scan_id):
    """Import user-selected manga series from scan results.

    Args:
        selected_ids: List of provider IDs (md-xxx or mal-xxx) to import
        scan_id: Timestamp of the scan these results came from

    Returns dict with import results.
    """
    global MANGA_SCAN_RESULTS, MANGA_SCAN_ID

    from comicarr.app.series.add import add_manga

    if MANGA_SCAN_ID != scan_id:
        return {
            "success": False,
            "error": "Scan results have changed, please review again",
            "stale": True,
        }

    if not selected_ids:
        return {"success": False, "error": "No series selected"}

    if not MANGA_SCAN_RESULTS:
        return {"success": False, "error": "No scan results available"}

    allowed_ids = {r["match"]["comicid"] for r in MANGA_SCAN_RESULTS if r.get("matched") and r.get("match")}

    imported = 0
    errors = []

    for manga_id in selected_ids:
        if manga_id not in allowed_ids:
            logger.warning("[MANGA-SCAN] Rejected ID not in scan results: %s" % manga_id)
            errors.append({"comicid": manga_id, "error": "ID not found in scan results"})
            continue
        try:
            logger.info("[MANGA-SCAN] Importing series: %s" % manga_id)
            result = add_manga(manga_id)
            if isinstance(result, dict) and result.get("status") != "complete":
                errors.append(
                    {
                        "comicid": manga_id,
                        "error": result.get("error") or result.get("status") or "import refused",
                    }
                )
                continue
            imported += 1
        except Exception as e:
            logger.error("[MANGA-SCAN] Failed to import %s: %s\n%s" % (manga_id, e, traceback.format_exc()))
            errors.append({"comicid": manga_id, "error": _IMPORT_ERROR})

    if not errors:
        MANGA_SCAN_RESULTS = None
        MANGA_SCAN_ID = None

    return {
        "success": len(errors) == 0,
        "imported": imported,
        "errors": errors,
    }


def get_scan_progress():
    """Return current scan progress for UI polling."""
    return {
        "status": MANGA_SCAN_STATUS,
        "progress": MANGA_SCAN_PROGRESS.copy(),
        "scan_id": MANGA_SCAN_ID,
        "results": MANGA_SCAN_RESULTS,
    }
