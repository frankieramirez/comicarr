#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Deep module for operator-confirmed Import Inbox finalization."""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass

from comicarr.app.common import placement
from comicarr.app.common.filesystem import without_torrent_copies
from comicarr.app.core import logger, runtime
from comicarr.app.core.context import AppContext
from comicarr.app.imports import queries as import_queries
from comicarr.app.series import queries as series_queries

_FINALIZATION_LOCK = threading.Lock()


@dataclass(frozen=True)
class ImportFinalizationResult:
    """Successful outcome returned through the finalization seam."""

    matched: int
    series_id: str
    series_name: str
    moved: int
    archived: int


class ImportFinalizationError(RuntimeError):
    """Manual import finalization failed at a named implementation phase."""

    def __init__(self, message: str, *, phase: str, rollback_failed: bool = False):
        super().__init__(message)
        self.phase = phase
        self.rollback_failed = rollback_failed


class ImportDuplicateError(ImportFinalizationError):
    def __init__(self, message: str):
        super().__init__(message, phase="preflight")


def _fail(message: str, *, phase: str, rollback_failed: bool = False) -> ImportFinalizationError:
    return ImportFinalizationError(message, phase=phase, rollback_failed=rollback_failed)


def _normalize_import_ids(import_ids: Sequence[str]) -> list[str]:
    normalized = []
    seen = set()
    raw_import_ids = [import_ids] if isinstance(import_ids, str) else import_ids or ()
    for raw_import_id in raw_import_ids:
        if raw_import_id is None:
            continue
        import_id = str(raw_import_id).strip()
        if import_id and import_id not in seen:
            normalized.append(import_id)
            seen.add(import_id)
    if not normalized:
        raise _fail("Missing import record IDs", phase="preflight")
    return normalized


def _load_and_validate_rows(import_ids: Sequence[str]) -> list[dict]:
    rows_by_id = {row["impID"]: row for row in import_queries.get_import_rows(import_ids)}
    missing = [import_id for import_id in import_ids if import_id not in rows_by_id]
    if missing:
        raise _fail("Missing import record(s): %s" % ", ".join(missing), phase="preflight")

    rows = [rows_by_id[import_id] for import_id in import_ids]
    for row in rows:
        import_id = row["impID"]
        if str(row.get("Status") or "").strip().casefold() == "imported":
            raise _fail("Import record is no longer pending: %s" % import_id, phase="preflight")
        source_path = row.get("ComicLocation")
        if not source_path:
            raise _fail("Import record %s has no source path" % import_id, phase="preflight")
        if not os.path.isfile(source_path):
            raise _fail("Import source file does not exist: %s" % source_path, phase="preflight")
    return rows


def _ensure_series(series_id: str, requested_name: str | None, *, add_missing: bool) -> tuple[str, str, bool]:
    from comicarr.app.imports.metadata import canonical_series_id, metadata_ready

    existing_name = series_queries.get_comic_name(series_id)
    if not existing_name:
        try:
            series_id = canonical_series_id(series_id)
        except Exception as e:
            raise _fail("Could not resolve %s: %s" % (requested_name or series_id, e), phase="series") from e
        existing_name = series_queries.get_comic_name(series_id)
    if existing_name:
        existing = series_queries.get_comic_for_import(series_id)
        if (
            existing
            and existing.get("Status") != "Loading"
            and not existing_name.startswith(("Fetch failed", "Comic ID:"))
            and (not add_missing or metadata_ready(existing))
        ):
            return series_id, existing_name, False
        if not add_missing:
            raise _fail("Series metadata is not ready: %s" % existing_name, phase="series")
    if not add_missing:
        raise _fail("Confirm Add series and import for %s first" % (requested_name or series_id), phase="series")

    from comicarr.app.series import add as series_add

    try:
        result = series_add.add_series(series_id, metadata_only=True)
    except Exception as e:
        raise _fail("Could not add %s: %s" % (requested_name or series_id, e), phase="series") from e

    if not isinstance(result, dict) or result.get("status") != "complete" or result.get("comicid") != series_id:
        raise _fail("Metadata did not finish loading for %s" % (requested_name or series_id), phase="series")
    return series_id, result.get("comicname") or requested_name or "Unknown", True


def _ensure_target_directory(target_directory: str | None) -> None:
    if not target_directory or target_directory == "None":
        raise _fail("Target series has no library directory", phase="preflight")
    if os.path.isdir(target_directory):
        return
    if os.path.exists(target_directory):
        raise _fail("Import target path is not a directory: %s" % target_directory, phase="preflight")

    from comicarr.app.library import filechecker
    from comicarr.app.library.presence import library_is_missing

    try:
        created = filechecker.validateAndCreateDirectory(target_directory, True)
    except Exception as e:
        raise _fail("Error creating import target directory %s: %s" % (target_directory, e), phase="preflight") from e
    if not created:
        if library_is_missing(target_directory):
            raise _fail(
                "The library folder looks empty. Is its disk connected? "
                "If it is empty on purpose, put any file or folder in it and import again.",
                phase="preflight",
            )
        raise _fail("Could not create import target directory: %s" % target_directory, phase="preflight")


def _issue_number(row: dict) -> str | None:
    value = row.get("IssueNumber")
    if value is None:
        return None
    normalized = str(value).strip()
    return normalized if normalized and normalized != "None" else None


def _resolve_issue_ids(
    rows: Sequence[dict], series_id: str, fallback_issue_id: str | None, *, new_series: bool = False
) -> list[dict]:
    resolved = []
    for row in rows:
        resolved_row = dict(row)
        issue_number = _issue_number(row)
        strict = new_series or row.get("RequiresIssueResolution") == 1
        resolve = import_queries.get_new_series_issue_id if strict else import_queries.get_issue_id
        resolved_row["_ResolvedIssueID"] = (resolve(series_id, issue_number) if issue_number else None) or (
            None if strict else fallback_issue_id
        )
        resolved.append(resolved_row)
    return resolved


def _destination_path(row: dict, series_id: str, series_name: str, target_directory: str, config) -> str:
    source_path = row["ComicLocation"]
    original_filename = row.get("ComicFilename") or os.path.basename(source_path)
    destination_filename = original_filename

    if getattr(config, "IMP_RENAME", False) and getattr(config, "FILE_FORMAT", ""):
        issue_number = _issue_number(row)
        issue_id = row.get("_ResolvedIssueID")
        if issue_number or issue_id:
            from comicarr.app.downloads import service as downloads_service

            try:
                renamed = downloads_service.rename_param(
                    series_id,
                    series_name,
                    issue_number,
                    original_filename,
                    issueid=issue_id,
                )
            except Exception as e:
                logger.fdebug(
                    "[IMPORT-MATCH] Could not rename import file %s, keeping original filename: %s" % (source_path, e)
                )
            else:
                if renamed and renamed.get("nfilename"):
                    destination_filename = renamed["nfilename"]
                else:
                    logger.fdebug(
                        "[IMPORT-MATCH] Could not resolve renamed filename for %s, keeping original filename"
                        % source_path
                    )
        else:
            logger.fdebug("[IMPORT-MATCH] No issue number for %s, keeping original filename" % source_path)

    return os.path.join(target_directory, destination_filename)


def _build_move_plan(rows: Sequence[dict], series_id: str, series_name: str, target_directory: str, config):
    move_plan = []
    destination_paths = set()
    for row in rows:
        destination_path = _destination_path(row, series_id, series_name, target_directory, config)
        normalized_destination = os.path.abspath(destination_path)
        if normalized_destination in destination_paths:
            raise _fail(
                "Multiple import files resolve to the same destination: %s" % destination_path,
                phase="preflight",
            )
        if os.path.exists(destination_path):
            raise _fail("Import destination already exists: %s" % destination_path, phase="preflight")
        destination_paths.add(normalized_destination)
        move_plan.append((row["ComicLocation"], destination_path))
    return move_plan


def _rollback_moves(placed, series_id: str, *, reconcile: bool) -> list[str]:
    """Undo completed placements, newest first.

    Which undo applies is read off each `PlacementResult`, never off config. The
    configured mode and what actually ran can disagree -- a `hardlink` that hit
    EXDEV reports `copy` -- and a rollback that guesses wrong destroys the
    operator's only copy.
    """
    errors = []
    for source_path, result in reversed(placed):
        destination_path = result.destination
        if not os.path.lexists(destination_path):
            if not os.path.lexists(source_path):
                errors.append("%s -> %s: source and destination are missing" % (destination_path, source_path))
            continue
        try:
            if result.source_survived:
                os.unlink(destination_path)
                logger.fdebug(
                    "[IMPORT-MATCH] Removed placed import file %s; %s never left" % (destination_path, source_path)
                )
            else:
                placement.restore_moved_file(destination_path, source_path)
                logger.fdebug("[IMPORT-MATCH] Rolled back moved import file %s to %s" % (destination_path, source_path))
        except (OSError, IOError) as e:
            errors.append("%s -> %s: %s" % (destination_path, source_path, e))

    if reconcile:
        from comicarr.app.series import rescan as series_rescan

        try:
            series_rescan.rescan_series(series_id)
        except Exception as e:
            errors.append("series reconciliation failed: %s" % e)
    if errors:
        logger.error("[IMPORT-MATCH] Compensation failed: %s" % "; ".join(errors))
    return errors


def _move_and_rescan(move_plan, series_id: str, config):
    from comicarr.app.series import rescan as series_rescan

    placed = []
    for source_path, destination_path in move_plan:
        logger.fdebug("[IMPORT-MATCH] Placing %s at %s" % (source_path, destination_path))
        if os.path.exists(destination_path):
            rollback_errors = _rollback_moves(placed, series_id, reconcile=False)
            message = "Import destination now exists: %s" % destination_path
            if rollback_errors:
                message += "; rollback incomplete: %s" % "; ".join(rollback_errors)
            raise _fail(message, phase="move", rollback_failed=bool(rollback_errors))
        try:
            result = placement.place(
                source_path,
                destination_path,
                placement.Purpose.IMPORT,
                on_existing=placement.OnExisting.REFUSE,
                config=config,
            )
        except (OSError, IOError) as e:
            rollback_errors = _rollback_moves(placed, series_id, reconcile=False)
            message = "Failed to move import file %s to %s: %s" % (source_path, destination_path, e)
            if rollback_errors:
                message += "; rollback incomplete: %s" % "; ".join(rollback_errors)
            raise _fail(message, phase="move", rollback_failed=bool(rollback_errors)) from e
        placed.append((source_path, result))

    try:
        series_rescan.rescan_series(series_id)
    except Exception as e:
        rollback_errors = _rollback_moves(placed, series_id, reconcile=True)
        message = "Failed to rescan imported series %s: %s" % (series_id, e)
        if rollback_errors:
            message += "; rollback incomplete: %s" % "; ".join(rollback_errors)
        raise _fail(message, phase="rescan", rollback_failed=bool(rollback_errors)) from e
    return placed


def _archive_and_rescan(rows: Sequence[dict], series_id: str) -> None:
    from comicarr.app.series import rescan as series_rescan

    archive_directories = []
    for row in rows:
        archive_directory = os.path.abspath(os.path.dirname(row["ComicLocation"]))
        if archive_directory not in archive_directories:
            archive_directories.append(archive_directory)

    try:
        for archive_directory in archive_directories:
            logger.fdebug("[IMPORT-MATCH] Archiving import directory in place: %s" % archive_directory)
            series_rescan.rescan_series(series_id, archive=archive_directory)
        series_rescan.rescan_series(series_id)
    except Exception as e:
        raise _fail("Failed to rescan imported series %s: %s" % (series_id, e), phase="rescan") from e


def _import_tagging_enabled(config) -> bool:
    """IMP_METADATA is the import-only switch; tagging still honours ENABLE_META / CBR2CBZ_ONLY."""
    if config is None:
        return False
    if not getattr(config, "IMP_METADATA", False):
        return False
    return bool(getattr(config, "ENABLE_META", False) or getattr(config, "CBR2CBZ_ONLY", False))


def _install_tagged_file(library_path: str, tagged_path: str) -> str:
    """Copy ComicTagger's cache result into the library, handling CBR->CBZ.

    `cmtag.run` cannot write into an existing archive, so it copies into
    CACHE_DIR and may return a .cbz for a .cbr. The result is staged beside the
    target and swapped in with `os.replace`: writing through the existing path
    would truncate an inode a FILE_OPTS=hardlink import shares with the inbox
    original, and a crash mid-copy would corrupt the only library copy.
    """
    destination_path = os.path.join(os.path.dirname(library_path), os.path.basename(tagged_path))
    renamed = os.path.abspath(library_path) != os.path.abspath(destination_path)
    if renamed and os.path.lexists(destination_path):
        raise FileExistsError("%s already exists; leaving %s untagged" % (destination_path, library_path))
    if os.path.abspath(tagged_path) != os.path.abspath(destination_path):
        fd, staged_path = tempfile.mkstemp(prefix=".comicarr-tag-", dir=os.path.dirname(destination_path))
        os.close(fd)
        try:
            shutil.copy(tagged_path, staged_path)
            os.replace(staged_path, destination_path)
        except Exception:
            try:
                os.remove(staged_path)
            except OSError:
                pass
            raise
        try:
            os.remove(tagged_path)
        except OSError:
            pass
        cache_dir = os.path.dirname(tagged_path)
        try:
            if os.path.isdir(cache_dir) and not os.listdir(cache_dir):
                os.rmdir(cache_dir)
        except OSError:
            pass
    if renamed and os.path.lexists(library_path):
        try:
            os.remove(library_path)
        except OSError:
            pass
    return destination_path


@dataclass(frozen=True)
class _PendingTagging:
    rows: Sequence[dict]
    placed: Sequence
    series: dict
    series_id: str
    config: object


def _tag_imported_files(pending: _PendingTagging) -> None:
    """Best-effort tagging after a committed import. Never raises.

    Inbox auto-import and manual match share `finalize_manual_match`, so both
    honour IMP_METADATA through this one call to `cmtag.run` — the same entry
    post-processing and POST /api/metadata/metatag already use. It runs after
    `_FINALIZATION_LOCK` is released: ComicTagger has no timeout, and a slow or
    wedged run must not block every other import.
    """
    if not _import_tagging_enabled(pending.config):
        return

    from comicarr.app.metadata import service as metadata_service
    from comicarr.app.metadata import tagging

    series_id = pending.series_id
    placed_by_source = {source_path: result.destination for source_path, result in pending.placed}
    renamed = False
    archive_directories = []
    for row in pending.rows:
        issue_id = row.get("_ResolvedIssueID")
        source_path = row["ComicLocation"]
        if not issue_id:
            logger.fdebug("[IMPORT-MATCH] No issue ID for %s, skipping metatag" % source_path)
            continue
        filepath = placed_by_source.get(source_path, source_path)
        try:
            series_arguments = metadata_service.cmtag_series_arguments(
                issue_id,
                series_id,
                pending.series.get("ComicVersion"),
                pending.series.get("ComicYear"),
                pending.series.get("AgeRating"),
            )
            metaresponse = tagging.run(
                os.path.dirname(filepath),
                issueid=issue_id,
                filename=filepath,
                manualmeta=True,
                **series_arguments,
            )
        except Exception as e:
            logger.warn("[IMPORT-MATCH] Metatagging raised for %s: %s" % (filepath, e))
            tagging.record_untagged("fail", issue_id, filepath)
            continue
        if not isinstance(metaresponse, str) or not os.path.isfile(metaresponse):
            logger.warn(
                "[IMPORT-MATCH] Unable to write metadata to %s [%s] - leaving the imported file untagged"
                % (os.path.basename(filepath), metaresponse)
            )
            tagging.record_untagged(metaresponse, issue_id, filepath)
            continue
        try:
            installed = _install_tagged_file(filepath, metaresponse)
        except Exception as e:
            logger.warn("[IMPORT-MATCH] Could not install tagged file for %s: %s" % (filepath, e))
            tagging.record_untagged(tagging.NotTagged("fail", "metatag_copy_failed", e), issue_id, filepath)
            continue
        if os.path.abspath(installed) != os.path.abspath(filepath):
            renamed = True
            if source_path not in placed_by_source:
                # Archived in place: the series rescan only sees files outside
                # the series folder when given their directory.
                archive_directory = os.path.abspath(os.path.dirname(installed))
                if archive_directory not in archive_directories:
                    archive_directories.append(archive_directory)
            logger.info(
                "[IMPORT-MATCH] Wrote metadata: %s -> %s" % (os.path.basename(filepath), os.path.basename(installed))
            )
        else:
            logger.info("[IMPORT-MATCH] Wrote metadata to %s" % os.path.basename(installed))

    if not renamed:
        return
    try:
        from comicarr.app.series import rescan as series_rescan

        for archive_directory in archive_directories:
            series_rescan.rescan_series(series_id, archive=archive_directory)
        series_rescan.rescan_series(series_id)
    except Exception as e:
        logger.warn("[IMPORT-MATCH] Rescan after metatag rename failed for %s: %s" % (series_id, e))


def _finalize_locked(
    ctx: AppContext,
    import_ids: Sequence[str],
    series_id: str,
    *,
    series_name: str | None,
    fallback_issue_id: str | None,
    match_source: str,
    match_confidence: int,
    add_missing: bool,
) -> tuple[ImportFinalizationResult, _PendingTagging]:
    normalized_ids = _normalize_import_ids(import_ids)
    rows = _load_and_validate_rows(normalized_ids)
    if add_missing:
        import_queries.require_issue_resolution(normalized_ids)
        rows = [{**row, "RequiresIssueResolution": 1} for row in rows]
    series_id, ensured_name, prepared_metadata = _ensure_series(series_id, series_name, add_missing=add_missing)

    series = series_queries.get_comic_for_import(series_id)
    if not series:
        raise _fail("Target series not found in library: %s" % series_id, phase="series")
    if prepared_metadata or any(row.get("RequiresIssueResolution") == 1 for row in rows):
        from comicarr.app.imports.metadata import metadata_ready

        if not metadata_ready(series):
            raise _fail("Series metadata is not ready: %s" % ensured_name, phase="series")
    effective_name = series.get("ComicName") or ensured_name
    target_directory = series.get("ComicLocation")
    rows = _resolve_issue_ids(rows, series_id, None if add_missing else fallback_issue_id, new_series=add_missing)
    if add_missing or any(row.get("RequiresIssueResolution") == 1 for row in rows):
        unresolved = [
            row["impID"] for row in rows if row.get("RequiresIssueResolution") == 1 and not row.get("_ResolvedIssueID")
        ]
        if unresolved:
            raise _fail(
                "Could not resolve every issue for %s (%s); series remains in the library, files are pending"
                % (effective_name, ", ".join(unresolved)),
                phase="issues",
            )
    if match_source == "inbox-auto":
        for row in rows:
            issue_id = row.get("_ResolvedIssueID")
            existing_issues = (
                series_queries.get_issue_full(series_id, issue_id)
                if issue_id
                else series_queries.get_issues_full(series_id)
            )
            for issue in existing_issues:
                location = issue.get("Location")
                if not location or location == "None":
                    continue
                existing_path = location if os.path.isabs(location) else os.path.join(target_directory or "", location)
                if os.path.isfile(existing_path) and not os.path.samefile(existing_path, row["ComicLocation"]):
                    raise ImportDuplicateError("Possible duplicate: issue already has a file: %s" % existing_path)
    _ensure_target_directory(target_directory)
    config = getattr(ctx, "config", None) or runtime.current().config
    move_enabled = bool(getattr(config, "IMP_MOVE", False))
    moved_files = []
    if move_enabled:
        move_plan = _build_move_plan(rows, series_id, effective_name, target_directory, config)
        moved_files = _move_and_rescan(move_plan, series_id, config)
        moved = len(rows)
        archived = 0
    else:
        if match_source == "inbox-auto":
            from comicarr.app.imports.scanutil import COMIC_EXTENSIONS

            selected_paths = {os.path.abspath(row["ComicLocation"]) for row in rows}
            directories = {os.path.dirname(path) for path in selected_paths}
            for directory in directories:
                for root, subfolders, filenames in os.walk(directory):
                    subfolders[:] = without_torrent_copies(subfolders)
                    for filename in filenames:
                        path = os.path.abspath(os.path.join(root, filename))
                        if filename.lower().endswith(COMIC_EXTENSIONS) and path not in selected_paths:
                            raise ImportDuplicateError(
                                "Possible duplicate: archive rescan would consume an unselected file: %s" % path
                            )
        _archive_and_rescan(rows, series_id)
        moved = 0
        archived = len(rows)

    matches = [(row["impID"], row.get("_ResolvedIssueID")) for row in rows]
    try:
        import_queries.mark_imported(
            matches,
            series_id,
            effective_name,
            match_source=match_source,
            match_confidence=match_confidence,
        )
    except Exception as e:
        rollback_errors = _rollback_moves(moved_files, series_id, reconcile=True) if move_enabled else []
        message = "Failed to record finalized imports for %s: %s" % (series_id, e)
        if rollback_errors:
            message += "; rollback incomplete: %s" % "; ".join(rollback_errors)
        raise _fail(message, phase="commit", rollback_failed=bool(rollback_errors)) from e

    result = ImportFinalizationResult(
        matched=len(rows),
        series_id=series_id,
        series_name=effective_name,
        moved=moved,
        archived=archived,
    )
    return result, _PendingTagging(rows=rows, placed=moved_files, series=series, series_id=series_id, config=config)


@contextmanager
def finalization_paused():
    """Hold off finalization; yields False when one is already running."""
    acquired = _FINALIZATION_LOCK.acquire(blocking=False)
    try:
        yield acquired
    finally:
        if acquired:
            _FINALIZATION_LOCK.release()


def finalize_manual_match(
    ctx: AppContext,
    import_ids: Sequence[str],
    series_id: str,
    *,
    series_name: str | None = None,
    fallback_issue_id: str | None = None,
    match_source: str = "manual",
    match_confidence: int = 100,
    add_missing: bool = False,
) -> ImportFinalizationResult:
    """Finalize one operator-confirmed match through a single testable seam."""
    try:
        with _FINALIZATION_LOCK:
            result, pending_tagging = _finalize_locked(
                ctx,
                import_ids,
                series_id,
                series_name=series_name,
                fallback_issue_id=fallback_issue_id,
                match_source=match_source,
                match_confidence=match_confidence,
                add_missing=add_missing is True and match_source == "manual",
            )
    except ImportFinalizationError as e:
        logger.error("[IMPORT-MATCH] [%s] %s" % (e.phase, e))
        raise
    except Exception as e:
        error = _fail("Failed to finalize imports for %s: %s" % (series_id, e), phase="finalization")
        logger.error("[IMPORT-MATCH] [%s] %s" % (error.phase, error))
        raise error from e

    # After commit and outside the lock: a tagging failure must not roll back
    # a finished import.
    try:
        _tag_imported_files(pending_tagging)
    except Exception as e:
        logger.warn("[IMPORT-MATCH] Metatagging failed after import of %s: %s" % (series_id, e))
    return result
