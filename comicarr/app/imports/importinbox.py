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
Import Inbox scanner — monitors IMPORT_DIR for new comic/manga files,
auto-imports high-confidence matches against library series, and queues
unmatched/low-confidence files into importresults for manual review.
"""

import hashlib
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from sqlalchemy import select

from comicarr.app.common import series_kind
from comicarr.app.common.filesystem import NOT_UTF8, is_utf8, skipped_lines, without_torrent_copies
from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import comics
from comicarr.app.imports.arriving import is_arriving, may_still_grow
from comicarr.app.imports.scanutil import (
    COMIC_EXTENSIONS,
    differs_by_a_word,
    name_similarity,
    normalize_title,
    normalized_similarity,
)
from comicarr.app.library.filechecker import remembered_names
from comicarr.app.manga import manga_parser

INBOX_SCAN_STATUS = None
INBOX_SCAN_PROGRESS = {
    "total_files": 0,
    "processed_files": 0,
    "auto_imported": 0,
    "queued_for_review": 0,
    "current_group": None,
    "errors": [],
}

_SCAN_LOCK = threading.Lock()


def is_scanning():
    return _SCAN_LOCK.locked()


def inboxScan(tell_arriving=None):
    """Scan IMPORT_DIR for new comic/manga files.

    Groups files by parent directory, fuzzy-matches each group against
    series already in the library. Matches at or above AUTO_IMPORT_CONFIDENCE
    are auto-imported. Lower matches go to importresults for manual review.
    Files that are still being copied stay for a later scan; ``tell_arriving``
    is called with how many there are before anything is imported.

    Returns dict with scan results.
    """
    global INBOX_SCAN_STATUS, INBOX_SCAN_PROGRESS

    if not _SCAN_LOCK.acquire(blocking=False):
        logger.warning("[IMPORT-INBOX] Scan already in progress, skipping")
        return {"status": "already_running"}

    import_dir = getattr(runtime.current().config, "IMPORT_DIR", None) if runtime.current().config else None
    if not import_dir:
        _SCAN_LOCK.release()
        logger.warning("[IMPORT-INBOX] Import directory not configured, skipping scan")
        return {"status": "skipped", "reason": "no_import_dir"}

    if not os.path.isdir(import_dir):
        _SCAN_LOCK.release()
        logger.warning("[IMPORT-INBOX] Cannot find import directory: %s" % import_dir)
        return {"status": "error", "reason": "directory_not_found", "path": import_dir}

    INBOX_SCAN_STATUS = "scanning"
    INBOX_SCAN_PROGRESS = {
        "total_files": 0,
        "processed_files": 0,
        "auto_imported": 0,
        "queued_for_review": 0,
        "current_group": None,
        "errors": [],
    }

    logger.info("[IMPORT-INBOX] Starting import inbox scan: %s" % import_dir)

    results = {
        "status": "completed",
        "total_files": 0,
        "arriving": 0,
        "auto_imported": 0,
        "queued_for_review": 0,
        "errors": [],
    }

    try:
        arriving = []
        file_groups = _collect_file_groups(import_dir, arriving)
        results["arriving"] = len(arriving)
        if arriving:
            logger.info("[IMPORT-INBOX] %d file(s) are still arriving and wait for a later scan" % len(arriving))
        if tell_arriving is not None:
            tell_arriving(len(arriving))

        total_files = sum(len(group_info["files"]) for group_info in file_groups.values())
        INBOX_SCAN_PROGRESS["total_files"] = total_files
        results["total_files"] = total_files
        logger.info("[IMPORT-INBOX] Found %d files in %d groups" % (total_files, len(file_groups)))

        if not file_groups:
            logger.info("[IMPORT-INBOX] No comic files found in import directory")
        else:
            series_list = _load_library_series()
            matcher = _LibraryMatcher(series_list)

            # Each imported file is followed by a rescan of its series folder.
            with remembered_names(), ThreadPoolExecutor(max_workers=4) as executor:
                futures = {}
                for group_key, group_info in _titles_together(file_groups):
                    future = executor.submit(_match_group, group_key, group_info, series_list, matcher)
                    futures[future] = group_key

                for future in as_completed(futures):
                    group_key = futures[future]
                    group_name = file_groups[group_key]["group_name"]
                    INBOX_SCAN_PROGRESS["current_group"] = group_name

                    try:
                        match_result = future.result()
                        results["auto_imported"] += match_result["auto_imported"]
                        results["queued_for_review"] += match_result["queued_for_review"]
                        INBOX_SCAN_PROGRESS["auto_imported"] += match_result["auto_imported"]
                        INBOX_SCAN_PROGRESS["queued_for_review"] += match_result["queued_for_review"]
                    except Exception as e:
                        logger.error("[IMPORT-INBOX] Error processing group '%s': %s" % (group_name, e))
                        results["errors"].append({"group": group_name, "error": str(e)})
                        INBOX_SCAN_PROGRESS["errors"].append(str(e))

                    INBOX_SCAN_PROGRESS["processed_files"] += len(file_groups[group_key]["files"])

        logger.info(
            "[IMPORT-INBOX] Scan complete. Auto-imported: %d, Queued: %d"
            % (results["auto_imported"], results["queued_for_review"])
        )
    except Exception as e:
        logger.error("[IMPORT-INBOX] Fatal error during scan: %s" % e)
        results["status"] = "error"
        results["errors"].append({"group": "scan", "error": str(e)})
        INBOX_SCAN_PROGRESS["errors"].append(str(e))
    finally:
        INBOX_SCAN_STATUS = "completed" if results["status"] != "error" else "error"
        INBOX_SCAN_PROGRESS["current_group"] = None
        _SCAN_LOCK.release()

    return results


def _collect_file_groups(import_dir, arriving=None):
    """Walk import_dir and group comic files by parent directory.

    Files that are still being copied go into the ``arriving`` list instead.

    Returns dict: {group_key: {"group_name": str, "files": [filepath, ...]}}
    """
    file_groups = {}
    skipped = []

    for root, dirs, files in os.walk(import_dir):
        dirs[:] = without_torrent_copies(dirs)
        for filename in files:
            if not any(filename.lower().endswith(ext) for ext in COMIC_EXTENSIONS):
                continue

            filepath = os.path.join(root, filename)
            if not is_utf8(filepath):
                # No table can hold such a name, so it would end the scan for every other file.
                skipped.append((filepath, NOT_UTF8))
                continue
            if is_arriving(filepath):
                if arriving is not None:
                    arriving.append(filepath)
                continue
            rel_path = os.path.relpath(root, import_dir)

            if rel_path == ".":
                parsed = _read_name(filename)
                group_name = parsed["series_name"] if parsed else os.path.splitext(filename)[0]
                group_key = "file:%s" % _filepath_to_impid(filepath)
            else:
                group_name = rel_path.split(os.sep)[0]
                folder_path = os.path.join(import_dir, group_name)
                group_key = "folder:%s" % _filepath_to_impid(folder_path)

            if group_key not in file_groups:
                file_groups[group_key] = {"group_name": group_name, "files": []}
            file_groups[group_key]["files"].append(filepath)

    for line in skipped_lines(skipped):
        logger.warning("[IMPORT-INBOX] %s" % line)
    return file_groups


def _titles_together(file_groups):
    """The groups, loose files first and by title, otherwise in the order found.

    A network share remembers a folder for a few seconds. Files of one series
    in a row make it answer for that folder once, not once per file.
    """

    def order(item):
        group_key, group_info = item
        return (0, group_info["group_name"]) if group_key.startswith("file:") else (1, "")

    return sorted(file_groups.items(), key=order)


def _load_library_series():
    """Load all comic series from the library for matching.

    Returns list of dicts with ComicID, ComicName, ComicSortName, DynamicName.
    """
    series_list = []
    try:
        with db.get_engine().connect() as conn:
            stmt = select(
                comics.c.ComicID,
                comics.c.ComicName,
                comics.c.ComicSortName,
                comics.c.ComicYear,
                comics.c.ContentType,
                comics.c.ContentKindSetBy,
                comics.c.DynamicComicName.label("DynamicName"),
            )
            for row in conn.execute(stmt):
                series_list.append(dict(row._mapping))
    except Exception as e:
        logger.error("[IMPORT-INBOX] Error loading library series: %s" % e)
    return series_list


class _LibraryMatcher:
    """The best library series for a name and its years, worked out once each per scan.

    Loose files are one group each, so a run of issues asks the same question
    once per file.
    """

    def __init__(self, series_list):
        self._library = [(series, _series_titles(series), _series_year(series)) for series in series_list]
        self._titled = {}
        for series, titles, _ in self._library:
            for title in titles:
                self._titled.setdefault(title, []).append(series)
        self._best = {}
        self._lock = threading.Lock()

    def titled(self, match_name):
        """Every library series with exactly this title."""
        return self._titled.get(normalize_title(match_name), [])

    def best(self, match_name, years):
        """``(series, score, tied ComicIDs)``; ``(None, 0.0, set())`` when nothing fits."""
        name = normalize_title(match_name)
        key = (name, frozenset(years))
        with self._lock:
            if key not in self._best:
                self._best[key] = self._search(name, years)
            return self._best[key]

    def _search(self, name, years):
        best_match = None
        best_score = 0.0
        tied_ids = set()
        for series, titles, series_year in self._library:
            score = _score_titles(name, years, titles, series_year, floor=best_score)
            if score > best_score:
                best_score = score
                best_match = series
                tied_ids = {series["ComicID"]}
            elif score == best_score and score > 0:
                tied_ids.add(series["ComicID"])
        return best_match, best_score, tied_ids


def _match_group(group_key, group_info, series_list, matcher=None):
    """Match a file group against library series.

    If best match >= AUTO_IMPORT_CONFIDENCE, auto-import every file whose
    parsed issue number exists in that series (or that has no number), and
    whose name has no word more or less than the series ("Annual", "Unlimited").
    Otherwise, queue each file in importresults for manual review.

    Returns dict with auto_imported and queued_for_review counts.
    """
    result = {"auto_imported": 0, "queued_for_review": 0}
    group_name = group_info["group_name"]
    files = group_info["files"]

    result["auto_imported"] += _file_what_was_left(files)
    pending_files = _files_pending_import(files)
    skipped = len(files) - len(pending_files)
    if skipped:
        logger.fdebug(
            "[IMPORT-INBOX] Skipping %d already-imported or ignored file(s) in group '%s'" % (skipped, group_name)
        )
    if not pending_files:
        return result

    match_name, years = match_terms(group_name, pending_files)
    matcher = matcher or _LibraryMatcher(series_list)
    best_match, best_score, tied_ids = matcher.best(match_name, years)

    from comicarr.app.imports import folder_memory
    from comicarr.app.manga.parse import folder_context

    remembered = folder_memory.recall(group_key)
    remembered_series = None
    if remembered:
        remembered_series = next(
            (series for series in series_list if str(series.get("ComicID")) == remembered["comic_id"]), None
        )
    if remembered_series is not None:
        logger.info(
            "[IMPORT-INBOX] Folder '%s' was matched to '%s' before; using that pick"
            % (group_name, remembered_series.get("ComicName", ""))
        )
        best_match = remembered_series
        best_score = 1.0
        tied_ids = {remembered_series["ComicID"]}
        years = set()

    misdated = set()
    if remembered_series is None and years and getattr(runtime.current().config, "AUTO_IMPORT_ENABLED", True):
        titled = matcher.titled(match_name)
        if titled and (best_score < 1.0 or (len(titled) > 1 and not re.search(_YEAR_PATTERN, group_name or ""))):
            dated, fitting = _series_by_issue_dates(titled, group_name, pending_files)
            if dated is not None:
                best_match, best_score, tied_ids, years = dated, 1.0, {dated["ComicID"]}, set()
                misdated = set(pending_files) - fitting

    confidence = int(best_score * 100)
    context = folder_context(best_match, files)

    if (
        group_key.startswith("folder:")
        and not remembered
        and getattr(runtime.current().config, "AUTO_IMPORT_ENABLED", True)
        and confidence < runtime.current().config.AUTO_IMPORT_CONFIDENCE
        and not matcher.titled(match_name)
    ):
        filed, tried = _file_by_own_names(group_name, pending_files, matcher)
        result["auto_imported"] += filed
        result["queued_for_review"] += len(tried) - filed
        pending_files = [filepath for filepath in pending_files if filepath not in tried]
        if not pending_files:
            return result

    if (
        getattr(runtime.current().config, "AUTO_IMPORT_ENABLED", True)
        and best_match
        and len(tied_ids) == 1
        and len(years) <= 1
        and confidence >= runtime.current().config.AUTO_IMPORT_CONFIDENCE
    ):
        from comicarr.app.imports.queries import get_issue_id

        auto_files = []
        selected_titles = [best_match.get("ComicName"), best_match.get("ComicSortName")]
        if not any(selected_titles):
            selected_titles = [best_match.get("DynamicName") or match_name]
        for filepath in pending_files:
            issue_number = _series_issue_number(filepath, best_match, context)
            # "One.Piece.01.2003" can be a chapter or a volume.
            read = manga_parser.parse_manga_filename if series_kind.is_manga(best_match) else _read_name
            parsed = read(os.path.basename(filepath), series_name=best_match.get("ComicName") or match_name)
            file_title = parsed.get("series_name") if parsed else None
            file_identity = normalize_title(file_title) if file_title else None
            identity_conflict = remembered_series is None and (
                file_identity is None
                or not any(
                    candidate
                    and re.findall(r"\d+", file_identity) == re.findall(r"\d+", normalize_title(candidate))
                    and name_similarity(file_title, candidate) * 100 >= runtime.current().config.AUTO_IMPORT_CONFIDENCE
                    and not differs_by_a_word(file_title, candidate)
                    for candidate in selected_titles
                )
            )
            if (
                identity_conflict
                or filepath in misdated
                or (issue_number and not get_issue_id(best_match["ComicID"], issue_number))
            ):
                logger.info(
                    "[IMPORT-INBOX] Queuing %s for review: %s"
                    % (
                        os.path.basename(filepath),
                        "filename title is unsupported or conflicts with folder match"
                        if identity_conflict
                        else "the filename does not name an issue of that year"
                        if filepath in misdated
                        else "'%s' has no issue %s" % (best_match.get("ComicName", ""), issue_number),
                    )
                )
                _queue_for_review(
                    filepath,
                    group_key,
                    group_name,
                    best_match["ComicID"],
                    best_match.get("ComicName", ""),
                    0 if filepath in misdated else confidence,
                    context,
                )
                result["queued_for_review"] += 1
            elif may_still_grow(filepath):
                logger.info(
                    "[IMPORT-INBOX] %s does not have its end yet and waits for a later scan"
                    % os.path.basename(filepath)
                )
            else:
                auto_files.append((filepath, issue_number))
        if not auto_files:
            return result

        logger.info(
            "[IMPORT-INBOX] Auto-matching group '%s' to '%s' (%d%% confidence)"
            % (group_name, best_match.get("ComicName", ""), confidence)
        )
        for filepath, issue_number in auto_files:
            _pending_auto_import_record(filepath, best_match, confidence, issue_number)
        if _finalize_auto_import_group([filepath for filepath, _ in auto_files], best_match, confidence):
            result["auto_imported"] += len(auto_files)
        else:
            result["queued_for_review"] += len(auto_files)
    else:
        suggested_id = best_match["ComicID"] if best_match else None
        suggested_name = best_match.get("ComicName", "") if best_match else None
        logger.info(
            "[IMPORT-INBOX] Queuing group '%s' for review (best match: %s at %d%%)"
            % (group_name, suggested_name or "none", confidence)
        )
        for filepath in pending_files:
            _queue_for_review(
                filepath,
                group_key,
                group_name,
                suggested_id,
                suggested_name,
                confidence,
                context,
            )
            result["queued_for_review"] += 1

    return result


# "(2018)", and with its month: "(Feb 2018)", "(2018-02)". Not "(Annual 2018)".
_YEAR_PATTERN = (
    r"[\(\[](?:(?i:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?"
    r"|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.? )?((?:19|20)\d{2})(?:-\d{2}){0,2}[\)\]]"
)

# "Batman 050 2018 Digital" and "Batman 050 - The Wedding (2018)", once dots and underscores are spaces.
# A number of one or two digits there is often a book or a month: "Chew 01 - Taster's Choice (2009)", "MAD 04 2018".
# A number in the story can be the real one: "Infinity 005 - Avengers 019 The Hunt (2013)".
_NUMBER_THEN_YEAR = re.compile(
    r"(?P<title>\S.*?) (?:(?P<number>#\d{1,4}|\d{3,4})(?P<story> - [^\W\d][^()\[\]\d]*)? "
    r"(?P<year>(?:19|20)\d{2}|[(\[](?:19|20)\d{2}[)\]])|(?P<short>\d{1,2}) (?P<marked>[(\[](?:19|20)\d{2}[)\]]))"
    r"(?= |$)(?P<rest>.*)"
)

_NOT_THE_ISSUE = re.compile(
    r"\b(?:german|(?:true)?french|spanish|ita(?:lian)?|portuguese|dutch|polish|russian|swedish|danish|norwegian"
    r"|finnish|czech|hungarian|turkish|preview|sample(?:r)?)\b",
    re.I,
)


def _spelled_out(filename):
    """ "Batman.050.2018.Digital.cbz" as "Batman 050 (2018) Digital.cbz"; ``None`` for a name without such a spelling."""
    stem, ext = os.path.splitext(filename)
    joined = " " not in stem
    found = _NUMBER_THEN_YEAR.fullmatch(re.sub(r"[._]+", " ", stem) if joined else stem)
    if not found or not (joined or found["story"]):
        return None
    told = (found["story"] or "") + " " + re.sub(r"[()\[\]]", " ", found["rest"])
    if _BOOK.search("(" + told) or _NOT_THE_ISSUE.search(told):
        return None
    number, year = found["number"] or found["short"], found["year"] or found["marked"]
    return "%s %s (%s)%s" % (found["title"], number, year.strip("()[]"), ext)


def _read_name(filename, series_name=None):
    """``parse_manga_filename``, also for a name with dots or underscores for spaces, or with the story's title."""
    parsed = manga_parser.parse_manga_filename(filename, series_name=series_name)
    spelled = _spelled_out(filename) if parsed is None else None
    return manga_parser.parse_manga_filename(spelled, series_name=series_name) if spelled else parsed


def _years_named(filename):
    return re.findall(_YEAR_PATTERN, _spelled_out(filename) or filename)


def match_terms(group_name, filepaths):
    """The name to match a file group on, and the years its folder and filenames name."""
    years = set(re.findall(_YEAR_PATTERN, group_name or ""))
    for filepath in filepaths:
        years.update(_years_named(os.path.basename(filepath)))
    return re.sub(_YEAR_PATTERN, "", group_name or "").strip(), years


# In a bracket of a file name: a book, not the issue of that number.
_BOOK = re.compile(
    r"[(\[][^)\]]*\b(?:tpbs?|trades?|hc|hardcovers?|gn|graphic novels?|omnibus|collect\w*|deluxe|compendium"
    r"|annuals?|specials?)\b",
    re.I,
)


def _series_by_issue_dates(titled, group_name, files):
    """The one of these series of one title whose issues are from the years the files name, and the files that fit.

    A file usually carries the year of its issue, not the year its series
    started: "Batman 050 (2018)" is Batman (2016), and Comicarr names files
    that way too. Every file has to fit. In a folder with the start year, one
    that is not read may be there, but none whose issue is from another year.
    ``(None, set())`` when no series fits, or when more than one could.
    """
    from comicarr.app.imports.queries import issue_years
    from comicarr.app.manga.parse import folder_context

    if any(series_kind.is_manga(series) for series in titled):
        return None, set()  # "005" can be a chapter or a volume, and chapters are dated by their upload.
    started = set(re.findall(_YEAR_PATTERN, group_name or ""))
    if started:
        titled = [series for series in titled if {_series_year(series)} == started]

    found = []
    for series in titled:
        context = folder_context(series, files)
        titles = _series_titles(series)
        fitting = set()
        for filepath in files:
            filename = os.path.basename(filepath)
            named = set(_years_named(filename))
            parsed = _read_name(filename, series.get("ComicName")) or {}
            if (
                parsed.get("volume_number") is not None
                or normalize_title(parsed.get("series_name") or "") not in titles
                or _BOOK.search(filename)
            ):
                continue
            dated = issue_years(series["ComicID"], _series_issue_number(filepath, series, context))
            if dated is None and not started:
                return None, set()  # Its issue of this number has no date, so it could be the one.
            if named and dated and not named <= dated:
                fitting = set()
                break
            if (named and dated) or (started and named <= started):
                fitting.add(filepath)
        if fitting and (started or len(fitting) == len(files)):
            found.append((series, fitting))
    return found[0] if len(found) == 1 else (None, set())


def _file_by_own_names(group_name, filepaths, matcher):
    """Import what can be told by its own name from a folder that is not a series, such as a publisher or a week.

    Returns how many files were imported, and every file that was tried. One
    that fails waits with its series, like a loose file.
    """
    own = {}
    for filepath in filepaths:
        series = _series_of_file(group_name, filepath, matcher)
        if series is not None and not may_still_grow(filepath):
            own.setdefault(series["ComicID"], (series, []))[1].append(filepath)

    filed = 0
    tried = set()
    for series, files in own.values():
        logger.info(
            "[IMPORT-INBOX] Matching %d file(s) in '%s' to '%s' by their own names"
            % (len(files), group_name, series.get("ComicName", ""))
        )
        for filepath in files:
            _pending_auto_import_record(filepath, series, 100, _series_issue_number(filepath, series, {}))
        if _finalize_auto_import_group(files, series, 100):
            filed += len(files)
        tried.update(files)
    return filed, tried


def _series_of_file(group_name, filepath, matcher):
    """The one library series a file names: its exact title, and an issue of that number from the year in the name.

    ``None`` when a folder above the file says something else.
    """
    filename = os.path.basename(filepath)
    title = (manga_parser.parse_manga_filename(filename) or {}).get("series_name")
    titled = matcher.titled(title) if title else []
    named = set(re.findall(_YEAR_PATTERN, filename))
    if not titled or not named:
        return None
    series, fitting = _series_by_issue_dates(titled, title, [filepath])
    if not fitting:
        return None
    folders = os.path.dirname(filepath).split(os.sep)
    folders = folders[folders.index(group_name) :] if group_name in folders else folders
    return series if all(_folder_allows(folder, title, _series_year(series), named) for folder in folders) else None


# A folder for what nobody wants filed, such as the recycle bin of a share, or for another language.
_SET_ASIDE = re.compile(
    r"(?<![^\W_])(?:recycle\w*|trash|deleted?|duplicates?|backups?|incomplete|corrupt\w*|damaged|broken"
    r"|rejected|failed|previews?|samples?|manga|german|deutsch|french|fran\u00e7ais|spanish|espa\u00f1ol|italian\w*"
    r"|portugu\w*|dutch|polish|russian)(?![^\W_])",
    re.I,
)
_FOLDER_YEARS = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)(?:\s*[-\u2013]\s*((?:19|20)\d{2})(?!\d))?")


def _folder_allows(folder, title, started, named):
    """Whether files of this title, of a series from ``started`` and with the years ``named``, can be in this folder.

    Not in one that is set aside, one for books or annuals, or one with the
    title and another word: "Batman Beyond" is not "Batman". Nor in one for
    another run: the year in "Wolverine (2013)" is when that run started, as a
    file there can be from 2014, like one of Wolverine (2014).
    """
    rest = manga_parser.outside_series_name(folder, title)
    if folder[:1] in ".#@$" or _SET_ASIDE.search(rest) or _BOOK.search("(" + re.sub(r"[()\[\]_]", " ", folder)):
        return False
    if rest == folder:
        spans = _FOLDER_YEARS.findall(" ".join(re.findall(r"[(\[][^)\]]*|\bv\d{4}\b", folder, re.I)))
        return all(any(first <= year <= (last or first) for year in {started, *named}) for first, last in spans)
    spans = _FOLDER_YEARS.findall(rest)
    rest = re.sub(r"(?<![^\W_])v(?:ol(?:ume)?)?[\s._]*\d+", " ", _FOLDER_YEARS.sub(" ", rest), flags=re.I)
    rest = re.sub(r"[(\[][^)\]]*[)\]]", " ", rest)
    if re.search(r"[^\W\d_]{2}", rest):
        return False
    if re.search(r"\d", rest):  # One issue or a pack, which can have the year of its issues.
        return all(any(first <= year <= (last or first) for year in {started, *named}) for first, last in spans)
    return all(first == started for first, _last in spans)


def score_series(match_name, years, series):
    """How well a library series fits a file group, 0.0 to 1.0.

    Titles must carry the same numbers, and a series whose start year is not
    the one year the files name scores zero.
    """
    return _score_titles(normalize_title(match_name), years, _series_titles(series), _series_year(series))


def _series_titles(series):
    """The distinct normalized titles a series can match on."""
    names = [series.get("ComicName"), series.get("ComicSortName")]
    if not any(names):
        names = [series.get("DynamicName")]
    return list(dict.fromkeys(normalize_title(name) for name in names if name))


def _series_year(series):
    return str(series.get("ComicYear") or "").strip()


def _score_titles(name, years, titles, series_year, floor=0.0):
    """``score_series`` on normalized titles; ``floor`` as in ``normalized_similarity``."""
    if years and series_year and years != {series_year}:
        return 0.0
    numbers = re.findall(r"\d+", name)
    return max(
        (normalized_similarity(name, title, floor) for title in titles if re.findall(r"\d+", title) == numbers),
        default=0.0,
    )


def _filepath_to_impid(filepath):
    """Generate a deterministic impID from a filepath for dedup across re-scans."""
    return hashlib.sha256(filepath.encode("utf-8")).hexdigest()[:32]


def _files_pending_import(files):
    """Filter out files whose importresults row is already Imported, and files a person told to ignore."""
    from comicarr.app.imports.queries import get_import_rows

    rows = get_import_rows([_filepath_to_impid(filepath) for filepath in files])
    done = {
        row["impID"]
        for row in rows
        if str(row.get("Status") or "").strip().casefold() == "imported" or row.get("IgnoreFile") == 1
    }
    return [filepath for filepath in files if _filepath_to_impid(filepath) not in done]


def _file_what_was_left(files):
    """Place files in the library that were imported while matched files stayed in the import folder.

    Does nothing until the person chooses to have files placed. Returns how many
    were placed. One that cannot be placed waits on the Import page like any other.
    """
    from comicarr.app.common import placement
    from comicarr.app.imports.queries import get_left_in_place, wait_again

    config = runtime.current().config
    if not getattr(config, "IMP_MOVE", False):
        return 0
    filed = 0
    rows = get_left_in_place(
        [_filepath_to_impid(filepath) for filepath in files], moving=placement.imports_are_moved(config)
    )
    for row in rows:
        series = {"ComicID": row["ComicID"], "ComicName": row["ComicName"]}
        wait_again(row["impID"])
        filed += _finalize_auto_import_group(
            [row["ComicLocation"]], series, row["MatchConfidence"] or 100, issue_id=row["IssueID"]
        )
    return filed


def _series_issue_number(filepath, series, context):
    from comicarr.app.manga.parse import parse_in_series_context

    filename = os.path.basename(filepath)
    parsed = parse_in_series_context(filename, series_name=series.get("ComicName"), context=context)
    if parsed is None and not series_kind.is_manga(series):
        parsed = _read_name(filename, series.get("ComicName"))
    number = None
    if parsed:
        number = parsed.get("volume_number") if parsed.get("chapter_number") is None else parsed.get("chapter_number")
    return _format_chapter_number(number if number is not None else manga_parser.parse_manga_chapter_number(filename))


def _pending_auto_import_record(filepath, series, confidence, issue_number):
    """Record a high-confidence auto-match as pending until finalization runs."""
    filename = os.path.basename(filepath)
    imp_id = _filepath_to_impid(filepath)
    import_date = time.strftime("%Y-%m-%d %H:%M:%S")

    db.upsert(
        "importresults",
        {
            "ComicName": series.get("ComicName", ""),
            "Status": "Not Imported",
            "ImportDate": import_date,
            "ComicFilename": filename,
            "ComicLocation": filepath,
            "ComicID": series["ComicID"],
            "MatchConfidence": confidence,
            "SuggestedComicID": series["ComicID"],
            "SuggestedComicName": series.get("ComicName", ""),
            "MatchSource": "inbox-auto",
            "DynamicName": series.get("DynamicName", ""),
            "IssueNumber": issue_number,
        },
        {"impID": imp_id},
    )

    logger.fdebug("[IMPORT-INBOX] Auto-match pending finalization: %s -> %s" % (filename, series.get("ComicName", "")))


def _finalize_auto_import_group(files, series, confidence, issue_id=None):
    """Move and register auto-matched inbox files through the finalization seam."""
    from types import SimpleNamespace

    from comicarr.app.core.runtime import get_runtime_if_initialized
    from comicarr.app.imports.finalization import ImportDuplicateError, ImportFinalizationError, finalize_manual_match

    imp_ids = [_filepath_to_impid(filepath) for filepath in files]
    ctx = get_runtime_if_initialized()
    if ctx is None:
        ctx = SimpleNamespace(config=runtime.current().config)

    try:
        finalize_manual_match(
            ctx,
            imp_ids,
            series["ComicID"],
            series_name=series.get("ComicName"),
            fallback_issue_id=issue_id,
            match_source="inbox-auto",
            match_confidence=confidence,
        )
    except ImportFinalizationError as e:
        if isinstance(e, ImportDuplicateError):
            for imp_id in imp_ids:
                db.upsert("importresults", {"Status": "Possible Duplicate", "MatchSource": "inbox"}, {"impID": imp_id})
        logger.error(
            "[IMPORT-INBOX] Auto-import finalization failed for '%s' [%s%s]: %s"
            % (
                series.get("ComicName", ""),
                e.phase,
                "; rollback incomplete" if e.rollback_failed else "",
                e,
            )
        )
        return False
    except Exception as e:
        logger.error("[IMPORT-INBOX] Auto-import finalization failed for '%s': %s" % (series.get("ComicName", ""), e))
        return False

    logger.info("[IMPORT-INBOX] Auto-imported %d file(s) into '%s'" % (len(files), series.get("ComicName", "")))
    return True


def _queue_for_review(
    filepath,
    group_key,
    group_name,
    suggested_id,
    suggested_name,
    confidence,
    context,
):
    """Queue a file in importresults for manual review."""
    from comicarr.app.manga.parse import parse_in_series_context

    filename = os.path.basename(filepath)
    imp_id = _filepath_to_impid(filepath)
    import_date = time.strftime("%Y-%m-%d %H:%M:%S")
    parsed = parse_in_series_context(filename, series_name=group_name, context=context) or _read_name(filename)
    number = None
    if parsed:
        number = parsed.get("volume_number") if parsed.get("chapter_number") is None else parsed.get("chapter_number")
    chapter_number = _format_chapter_number(number) if number is not None else None

    db.upsert(
        "importresults",
        {
            "ComicName": group_name,
            "Status": "Not Imported",
            "ImportDate": import_date,
            "ComicFilename": filename,
            "ComicLocation": filepath,
            "MatchConfidence": confidence if suggested_id else 0,
            "SuggestedComicID": suggested_id,
            "SuggestedComicName": suggested_name,
            "MatchSource": "inbox",
            "DynamicName": group_key,
            "IssueNumber": chapter_number,
        },
        {"impID": imp_id},
    )

    logger.fdebug("[IMPORT-INBOX] Queued for review: %s" % filename)


def _format_chapter_number(chapter_number):
    """Format parsed chapter numbers for importresults.IssueNumber."""
    if chapter_number is None:
        return None
    if float(chapter_number).is_integer():
        return str(int(chapter_number))
    return str(chapter_number)


def run():
    """Entry point for APScheduler — wraps inboxScan with graceful skip."""
    import_dir = getattr(runtime.current().config, "IMPORT_DIR", None) if runtime.current().config else None
    if not import_dir:
        logger.info("[IMPORT-INBOX] Import directory not configured, skipping scan")
        return

    logger.info("[IMPORT-INBOX] Scheduled scan starting")
    try:
        inboxScan()
    except Exception as e:
        logger.error("[IMPORT-INBOX] Scheduled scan failed: %s" % e)


def get_scan_progress():
    """Return current scan progress for UI polling."""
    return {
        "status": INBOX_SCAN_STATUS,
        "progress": INBOX_SCAN_PROGRESS.copy(),
    }
