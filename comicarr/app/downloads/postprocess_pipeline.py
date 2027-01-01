#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Restart-safe stages used by the legacy post-processing facade."""

import datetime
import filecmp
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import zipfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from sqlalchemy import and_, or_, select, update

from comicarr.app.acquisition.evidence import has_verified_library_file
from comicarr.app.ai import metatag as ai_metatag
from comicarr.app.common import configured as configured
from comicarr.app.common import dates as common_dates
from comicarr.app.common import disk_space, series_kind
from comicarr.app.common import numbers as common_numbers
from comicarr.app.common import strings as common_strings
from comicarr.app.common.filesystem import is_path_within_allowed_dirs
from comicarr.app.common.numbers import zero_suppression_prefix
from comicarr.app.common.placement import OnExisting, Outcome, Purpose, is_same_file, place_under_free_name
from comicarr.app.common.redaction import redacted_traceback
from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import annuals, comics, issues, snatched, storyarcs, weekly
from comicarr.app.downloads import journal, release_evidence
from comicarr.app.downloads import service as downloads_service
from comicarr.app.downloads.pp_commands import safe_walk
from comicarr.app.library.presence import library_is_missing
from comicarr.app.manga.acquisition import comicvine_volume_number
from comicarr.app.manga.ledger import is_volume_target, normalize_volume_number, volume_id
from comicarr.app.notifications.service import COMPLETION_PREFIX, attempt
from comicarr.app.storyarcs import service as storyarcs_service


@dataclass(frozen=True)
class PostProcessContext:
    """Explicit state required to advance post-processing recovery."""

    issue_id: str | None
    issue_arc_id: str | None
    comic_id: str | None
    nzb_name: str
    nzb_folder: str
    api_call: bool
    ddl: bool
    canonical_release_key: str | None
    log_module: str


@dataclass(frozen=True)
class PostProcessTransitionResult:
    """Observable outcome of an attempted journal transition."""

    release_key: str | None
    stage: str
    recorded: bool
    error: str | None = None


@dataclass(frozen=True)
class PostProcessInputContext:
    """Downloader inputs needed to resolve the folder presented to PP."""

    nzb_name: str
    nzb_folder: str
    module: str
    ddl: bool
    use_sabnzbd: bool
    use_nzbget: bool
    sab_direct_unpack: bool
    sab_directory: str | None
    nzbget_directory: str | None
    nzbget_category: str | None = None


@dataclass(frozen=True)
class PostProcessInputResult:
    """Resolved input folder or a stop reason for the compatibility facade."""

    folder: str
    error: str | None = None


class PostProcessInputStage:
    """Resolve downloader-specific paths without mutating facade state."""

    def __init__(self, path_exists=os.path.exists, log=logger):
        self._path_exists = path_exists
        self._log = log

    def resolve(self, context: PostProcessInputContext) -> PostProcessInputResult:
        folder = context.nzb_folder
        if context.ddl:
            self._log.fdebug(f"{context.module} Now performing post-processing of {context.nzb_name} sent from DDL")
            return PostProcessInputResult(folder)

        if context.use_sabnzbd:
            if context.nzb_name != "Manual Run":
                self._log.fdebug(f"{context.module} Using SABnzbd")
                self._log.fdebug(f"{context.module} NZB name as passed from SABnzbd: {context.nzb_name}")

            if context.nzb_name == "Manual Run":
                self._log.fdebug(f"{context.module} Manual Run Post-Processing enabled.")
            elif context.sab_direct_unpack and context.sab_directory not in (None, "None"):
                if self._path_exists(os.path.join(folder, context.nzb_name)):
                    self._log.fdebug(
                        f"{context.module} SABnzbd Download folder option enabled. Using directory of : {folder}"
                    )
                else:
                    job_folder = os.path.join(context.sab_directory, context.nzb_name)
                    basename_folder = os.path.join(context.sab_directory, os.path.basename(folder))
                    folders = [job_folder, basename_folder]
                    if os.path.basename(folder):
                        # The folder SABnzbd reported comes first: a repeated job lands in
                        # "JOB.1" while the "JOB" of an earlier one may still be there.
                        folders.reverse()
                    found = next((path for path in folders if self._path_exists(path)), None)
                    if found is not None:
                        folder = found
                        self._log.fdebug(
                            f"{context.module} SABnzbd Download folder option enabled. Directory set to : {folder}"
                        )
                    else:
                        error = (
                            f"Unable to locate directory within {context.sab_directory} location. "
                            "I have unsucessfully attempted to locate the following paths: "
                            f"{job_folder} & {basename_folder}"
                        )
                        self._log.warn(error)
                        return PostProcessInputResult(folder, error)

        if context.use_nzbget:
            if context.nzb_name != "Manual Run":
                self._log.fdebug(f"{context.module} Using NZBGET")
                self._log.fdebug(f"{context.module} NZB name as passed from NZBGet: {context.nzb_name}")

            if context.nzb_name == "Manual Run":
                self._log.fdebug(f"{context.module} Manual Run Post-Processing enabled.")
            elif context.nzbget_directory not in (None, "None"):
                folder = os.path.join(context.nzbget_directory, context.nzb_name)
                if not self._path_exists(folder) and context.nzbget_category not in (None, "", "None"):
                    categorised = os.path.join(context.nzbget_directory, context.nzbget_category, context.nzb_name)
                    if self._path_exists(categorised):
                        folder = categorised
                        self._log.fdebug(
                            f"{context.module} NZBGet category subdirectory in use. Directory set to : {folder}"
                        )
                self._log.fdebug(f"{context.module} NZBGET Download folder option enabled. Directory set to : {folder}")

        return PostProcessInputResult(folder)


class PostProcessJournalStage:
    """Advance the durable journal around irreversible post-processing work.

    The injected collaborators make failure and idempotency behavior testable
    without a database. The default journal module remains patchable by the
    facade's existing integration tests.
    """

    def __init__(self, journal=journal, log=logger):
        self._journal = journal
        self._log = log

    def release_key(
        self,
        context: PostProcessContext,
        *,
        issue_id: str | None = None,
        issue_arc_id: str | None = None,
    ) -> str:
        explicit_arc_override = issue_arc_id is not None and issue_arc_id != context.issue_arc_id
        if context.canonical_release_key and not explicit_arc_override:
            return context.canonical_release_key

        if explicit_arc_override:
            identity = {
                "issueid": issue_arc_id,
                "IssueArcID": issue_arc_id,
                "comicid": context.comic_id,
                "nzbname": context.nzb_name,
                "ddl": context.ddl,
            }
            return self._journal.derive_release_key(identity)

        identity = {
            "issueid": issue_id if issue_id is not None else context.issue_id,
            "IssueArcID": issue_arc_id if issue_arc_id is not None else context.issue_arc_id,
            "comicid": context.comic_id,
            "nzbname": context.nzb_name,
            "ddl": context.ddl,
        }
        return self._journal.derive_release_key(identity)

    def transition(
        self,
        context: PostProcessContext,
        stage: str,
        *,
        issue_id: str | None = None,
        issue_arc_id: str | None = None,
        payload: dict[str, Any] | None = None,
        placing: dict[str, Any] | None = None,
        conn=None,
        activity_sink: list | None = None,
    ) -> PostProcessTransitionResult:
        release_key = None
        try:
            release_key = self.release_key(context, issue_id=issue_id, issue_arc_id=issue_arc_id)
            if payload is None:
                payload = {
                    "issueid": issue_id if issue_id is not None else context.issue_id,
                    "issuearcid": issue_arc_id if issue_arc_id is not None else context.issue_arc_id,
                    "comicid": context.comic_id,
                    "nzb_name": context.nzb_name,
                    "nzb_folder": context.nzb_folder,
                    "apicall": context.api_call,
                    "ddl": context.ddl,
                    **(placing or {}),
                }
            recorded = self._journal.record_transition(
                release_key,
                stage,
                payload=payload,
                conn=conn,
                _activity_sink=activity_sink,
                issueid=issue_id if issue_id is not None else context.issue_id,
            )
            self._log.fdebug(f"{context.log_module} [JOURNAL] {stage} for {release_key}")
            return PostProcessTransitionResult(release_key, stage, bool(recorded))
        except Exception as e:
            if conn is not None:
                raise
            self._log.error(f"{context.log_module} [JOURNAL] {stage} transition failed (inert, continuing): {e}")
            return PostProcessTransitionResult(release_key, stage, False, str(e))


ISSUE = "issue"
ANNUAL = "annual"
MANGA = "manga"


@dataclass(frozen=True)
class PostProcessPlacedItem:
    """A file the placement stage has put in the library, and what it is for."""

    comic_id: str
    issue_id: str
    kind: str
    placed_path: str
    download_type: str | None = None
    crc: str | None = None
    log_module: str = "[POST-PROCESSING]"


@dataclass(frozen=True)
class PostProcessReconcileResult:
    """Which row the reconciliation marked Downloaded, if any."""

    issue_id: str
    table: str
    marked_downloaded: bool
    already_reconciled: bool = False


class PostProcessReconcileStage:
    """Write the database facts that follow a placed file.

    Every write is keyed on the issue and converges, so re-running the stage
    after a restart leaves the rows as the first run left them. Callers run it
    after the ``moved`` journal transition for comics and before it for manga,
    exactly where the inline writes used to sit.

    ``totals`` and ``foundsearch`` are the legacy ``updater`` functions. The
    facade passes them in, so this module never imports a legacy root module
    (ADR-0005); the series seams replace them later.
    """

    def __init__(
        self,
        *,
        totals,
        foundsearch,
        series_queries=None,
        downloads_queries=None,
        is_file=os.path.isfile,
        log=logger,
    ):
        if series_queries is None:
            from comicarr.app.series import queries as series_queries
        if downloads_queries is None:
            from comicarr.app.downloads import queries as downloads_queries
        self._totals = totals
        self._foundsearch = foundsearch
        self._series = series_queries
        self._downloads = downloads_queries
        self._is_file = is_file
        self._log = log

    def reconcile(self, item: PostProcessPlacedItem) -> PostProcessReconcileResult:
        location = os.path.basename(item.placed_path)
        annual = item.kind == ANNUAL
        table = "annuals" if annual else "issues"
        if self._already_reconciled(item, location, annual):
            self._log.fdebug(f"{item.log_module} {table} row {item.issue_id} already records {location}; skipping")
            return PostProcessReconcileResult(item.issue_id, table, True, already_reconciled=True)

        if item.kind == MANGA:
            self._series.mark_issue_downloaded(item.issue_id, location)
            self._downloads.mark_snatched_post_processed(item.issue_id)
            return PostProcessReconcileResult(item.issue_id, "issues", True)

        self._totals(item.comic_id, havefiles="+1", issueid=item.issue_id, file=item.placed_path)
        if annual:
            self._foundsearch(
                item.comic_id,
                item.issue_id,
                mode="want_ann",
                down=item.download_type,
                module=item.log_module,
                crc=item.crc,
            )
        else:
            self._foundsearch(
                item.comic_id, item.issue_id, down=item.download_type, module=item.log_module, crc=item.crc
            )

        if not self._is_file(item.placed_path):
            return PostProcessReconcileResult(item.issue_id, table, False)
        self._log.fdebug(f"{item.log_module} Marking {table} row {item.issue_id} Downloaded: {location}")
        self._series.mark_issue_downloaded(item.issue_id, location, annual=annual)
        return PostProcessReconcileResult(item.issue_id, table, True)

    def _already_reconciled(self, item: PostProcessPlacedItem, location: str, annual: bool) -> bool:
        # The history writes underneath are not keyed tightly enough to
        # converge (a NULL Provider never conflicts), so a re-run is detected
        # from the row the first run leaves behind instead.
        row = self._series.get_issue_file_state(item.issue_id, annual=annual)
        if not row or row.get("Status") != "Downloaded" or row.get("Location") != location:
            return False
        if item.kind == MANGA:
            return True
        try:
            size = os.path.getsize(item.placed_path)
        except OSError:
            return False
        return str(row.get("ComicSize")) == str(size)

    def recount_series(self, comic_id: str):
        """Refresh a manga series' Have count after its chapters or volumes were placed."""
        from comicarr.app.manga import volumes as manga_volumes

        return manga_volumes.recount_have(comic_id)


@dataclass(frozen=True)
class PostProcessCleanupContext:
    """What the cleanup stage may remove once a file is durably placed."""

    nzb_folder: str
    nzb_name: str
    issue_id: str | None
    file_opts: str
    enable_meta: bool
    ddl_location: str | None
    log_module: str = "[POST-PROCESSING]"
    cache_dir: str | None = None
    placed_path: str | None = None
    cleanup_extra_files: bool = False

    def is_placed_file(self, path):
        # Tagging may have moved a cache copy over the download. Check the
        # actual cleanup target after placement, even when the move succeeded.
        return self.placed_path is not None and os.path.samefile(path, self.placed_path)


_TAGGER_CACHE_PREFIXES = ("comicarr_", "mylar_")
_CLEANUP_EXTRA_EXTENSIONS = (".nfo", ".diz", ".sfv")


def _tagger_cache_folder(cache_dir, odir):
    """``odir`` resolved, if it is a tagger folder directly under ``cache_dir``.

    The tagger only ever makes ``CACHE_DIR/comicarr_*`` (``mylar_*`` before
    the rename), so anything else is never emptied, whatever it is named.
    """
    if not cache_dir or not odir:
        return None
    root = os.path.realpath(cache_dir)
    target = os.path.realpath(odir)
    if not target.startswith(root + os.sep):
        return None
    if os.path.dirname(target) != root:
        return None
    if not os.path.basename(target).startswith(_TAGGER_CACHE_PREFIXES):
        return None
    return target


class PostProcessCleanupStage:
    """Remove the download leftovers that ``FILE_OPTS`` says may go.

    Runs after the ``moved`` journal transition, so the placed file is already
    durable: a failure here is logged and narrated and never touches the
    journal or the library. Only ``move`` removes download files or folders;
    the metadata cache folder goes whenever tagging made one, and only when it
    is a tagger folder inside ``CACHE_DIR``.
    """

    def __init__(self, *, narrate=lambda _message: None, log=logger):
        self._narrate = narrate
        self._log = log
        # The imported download, when it could not be removed.
        self.kept = None

    def tidy(self, context, odir=None, del_nzbdir=False, sub_path=None, cacheonly=False, filename=None):
        try:
            if cacheonly is False:
                self._tidy_download(context, del_nzbdir, sub_path, filename)
            self._tidy_cache(context, odir)
        except OSError as e:
            self._log.fdebug(
                "%s[%s] Failed to remove directory - Processing will continue, but manual removal is necessary"
                % (context.log_module, e)
            )
            self._narrate("Failed to remove temporary directory")

    def _tidy_download(self, context, del_nzbdir, sub_path, filename):
        module = context.log_module
        nzb_folder = context.nzb_folder
        manual = context.nzb_name == "Manual Run"
        move = context.file_opts == "move"
        self._log.fdebug("File Option: %s [META-ENABLED: %s]" % (context.file_opts, context.enable_meta))
        self._log.fdebug("filename: %s [nzb_folder: %s]" % (filename, nzb_folder))
        self._log.fdebug("sub_path: %s [del_nzbdir: %s]" % (sub_path, del_nzbdir))

        orig_folder = nzb_folder
        if sub_path is not None and sub_path not in (nzb_folder, os.path.join(nzb_folder, "mega")):
            if context.issue_id is None:
                self._log.fdebug(
                    "Sub-directory detected during cleanup. Will attempt to remove if empty: %s" % sub_path
                )
                orig_folder = sub_path
            else:
                self._log.fdebug(
                    "Direct post-processing was performed against specific issueid. "
                    "Using supplied filepath for deletion."
                )

        tmp_folder = orig_folder[:-1] if orig_folder.endswith(("/", "\\")) else orig_folder
        if os.path.split(tmp_folder)[1] == filename and not os.path.isdir(tmp_folder):
            self._log.fdebug(
                "%s item to be deleted is file, not folder due to direct submission: %s" % (module, tmp_folder)
            )
            tmp_folder = os.path.split(tmp_folder)[0]

        if move and manual and tmp_folder != nzb_folder:
            self._remove_folder_or_file(context, tmp_folder, filename, keep_mega=False)
        elif move and manual and filename is not None:
            target = os.path.join(tmp_folder, filename)
            if os.path.isfile(target):
                self._log.fdebug("%s Attempting to remove original file: %s" % (module, target))
                self._remove_file(context, target)
        elif move and del_nzbdir is True and not manual:
            self._remove_folder_or_file(
                context,
                tmp_folder,
                filename,
                keep_mega=True,
                clean_extras=context.cleanup_extra_files,
            )

    def _is_shared_folder(self, context, tmp_folder, *, keep_mega):
        if not context.ddl_location:
            return False
        target = os.path.realpath(tmp_folder)
        ddl_root = os.path.realpath(context.ddl_location)
        if target == ddl_root:
            return True
        if keep_mega and target == os.path.realpath(os.path.join(context.ddl_location, "mega")):
            return True
        return False

    def _remove_leftover_extras(self, context, tmp_folder):
        entries = os.listdir(tmp_folder)
        if not entries:
            return
        paths = [os.path.join(tmp_folder, name) for name in entries]
        # All-or-nothing: if anything else remains (another comic, a subdir,
        # a symlink, or the placed file itself), keep the folder and its files.
        for name, path in zip(entries, paths, strict=True):
            if os.path.islink(path) or not os.path.isfile(path):
                return
            if os.path.splitext(name)[1].lower() not in _CLEANUP_EXTRA_EXTENSIONS:
                return
            if context.is_placed_file(path):
                return
        for path in paths:
            self._remove_file(context, path)

    def _remove_folder_or_file(self, context, tmp_folder, filename, *, keep_mega, clean_extras=False):
        module = context.log_module
        may_clean_extras = clean_extras and not self._is_shared_folder(context, tmp_folder, keep_mega=keep_mega)
        if may_clean_extras:
            self._remove_leftover_extras(context, tmp_folder)
        if not os.listdir(tmp_folder):
            if self._is_shared_folder(context, tmp_folder, keep_mega=keep_mega):
                return
            self._log.fdebug("%s Tidying up. Deleting original folder location : %s" % (module, tmp_folder))
            os.rmdir(tmp_folder)
            self._narrate("Removed temporary directory : %s" % tmp_folder)
            return
        target = os.path.join(tmp_folder, filename) if filename is not None else None
        if target is None:
            self._not_empty(module, tmp_folder)
            return
        if not os.path.isfile(target):
            return
        self._log.fdebug("%s Attempting to remove file: %s" % (module, target))
        if not self._remove_file(context, target):
            return
        if may_clean_extras:
            self._remove_leftover_extras(context, tmp_folder)
        if os.listdir(tmp_folder):
            self._not_empty(module, tmp_folder)
            return
        if keep_mega and context.ddl_location and os.path.join(context.ddl_location, "mega") == tmp_folder:
            self._log.fdebug(
                "%s Tidying up. %s sub-directory not being removed as is required for mega ddl" % (module, tmp_folder)
            )
            return
        self._log.fdebug("%s Tidying up. Deleting original folder location : %s" % (module, tmp_folder))
        try:
            os.rmdir(tmp_folder)
        except Exception as e:
            self._log.warn("%s [%s] Unable to delete original folder location: %s" % (module, e, tmp_folder))
        else:
            self._log.fdebug("%s Removed original folder location: %s" % (module, tmp_folder))
            self._narrate("Removed temporary directory : %s" % tmp_folder)

    def _remove_file(self, context, target):
        try:
            if context.is_placed_file(target):
                self._log.fdebug("%s Keeping placed file: %s" % (context.log_module, target))
                return False
            os.remove(target)
        except Exception as e:
            self._log.warn("%s [%s] Unable to remove file : %s" % (context.log_module, e, target))
            self.kept = target
            return False
        return True

    def _not_empty(self, module, folder):
        self._narrate("Failed to remove temporary directory: %s" % folder)
        self._log.error(
            "%s %s not empty. Skipping removal of directory - this will either be caught in further "
            "post-processing or it will have to be manually deleted." % (module, folder)
        )

    def _tidy_cache(self, context, odir):
        if not context.enable_meta:
            return
        odir = _tagger_cache_folder(context.cache_dir, odir)
        if odir is None or not os.path.isdir(odir):
            return
        targets = [os.path.join(odir, name) for name in os.listdir(odir)]
        if any(context.is_placed_file(path) for path in targets):
            return
        for path in targets:
            if os.path.isfile(path) or os.path.islink(path):
                os.remove(path)
        if os.listdir(odir):
            self._not_empty(context.log_module, odir)
            return
        os.rmdir(odir)
        self._narrate("Removed temporary directory : %s" % odir)


@dataclass(frozen=True)
class PostProcessNotification:
    """The completed release a notification describes."""

    series: str
    issue_year: str | None
    issue_number: str | None
    placed_path: str
    issue_id: str | None
    log_module: str = "[POST-PROCESSING]"


def _shown_number(number):
    if number is None or "#" in number or number.startswith("v"):
        return number
    return "#%s" % number


def _shown_arrivals(chapters, volumes):
    """``#21-80``, ``v3`` or ``#4,v1-2``. No spaces: Discord shows the last word as the issue."""
    return ",".join(sign + _spans(numbers) for sign, numbers in (("#", chapters), ("v", volumes)) if numbers) or None


def _spans(numbers):
    def order(number):
        try:
            return (0, float(number), number)
        except ValueError:
            return (1, 0, number)

    spans = []
    for number in sorted(numbers, key=order):
        if spans and number.isdecimal() and spans[-1][1].isdecimal() and int(number) == int(spans[-1][1]) + 1:
            spans[-1][1] = number
        else:
            spans.append([number, number])
    shown = [first if first == last else "%s-%s" % (first, last) for first, last in spans[:5]]
    return ",".join(shown) + ("..." if len(spans) > 5 else "")


def _completion_lines(item: PostProcessNotification) -> tuple[str, str]:
    number = _shown_number(item.issue_number)
    parts = [item.series]
    if item.issue_year is not None:
        parts.append("(%s)" % item.issue_year)
    if number is not None:
        parts.append(number)
    prline = " ".join(parts)
    return prline, COMPLETION_PREFIX + prline


class PostProcessNotifyStage:
    """Tell the enabled notifiers that a release finished post-processing.

    Sends only when ``completed`` is true: the caller passes whether its own
    call wrote ``post_processed``, so a re-run after a restart, which finds the
    release already completed, sends nothing. ``read_cover`` reads the cover
    page of a file and returns the function that makes the picture from it.

    The caller holds the post-processing lock, so the messages go out on the
    notification thread. What they need from the file is read before that.
    """

    def __init__(self, *, read_cover, notifiers=None, config=None, log=logger):
        if notifiers is None:
            from comicarr.app.notifications import service as notifiers
        self._read_cover = read_cover
        self._notifiers = notifiers
        self._config = config
        self._log = log

    def notify(self, item: PostProcessNotification, *, completed: bool) -> bool:
        if not completed:
            self._log.fdebug(f"{item.log_module} [NOTIFICATION] release already completed; not notifying again")
            return False
        config = self._config
        if config is None:
            config = runtime.current().config
        if self._notifiers.full():
            # Not even small pictures: read the cover when the message goes out.
            cover = self._cover_later(item, config)
        else:
            cover = self._cover(item, config)
            if self._notifiers.crowded():
                # Do not pile up full-size pages in memory: make the small picture now.
                cover = self._picture(cover)
        self._notifiers.send_later(self._deliver, item, config, cover, keep=("import", [asdict(item)]))
        return True

    def send_kept(self, item):
        """Send a message the last run left. Its cover comes from the library file, if that is still there."""
        config = runtime.current().config
        self._deliver(item, config, self._cover_later(item, config))

    def _deliver(self, item, config, cover):
        try:
            self._send(item, config, self._picture(cover))
        except Exception as e:
            self._log.warn("[NOTIFICATION] Unable to send notification: %s" % e)

    def _cover(self, item, config):
        wants_image = (
            (config.PUSHOVER_IMAGE and config.PUSHOVER_ENABLED)
            or (config.TELEGRAM_IMAGE and config.TELEGRAM_ENABLED)
            or config.DISCORD_ENABLED
            or config.GOTIFY_ENABLED
            or config.MATTERMOST_ENABLED
        )
        if not wants_image:
            return None
        try:
            return self._read_cover(item.placed_path)
        except Exception:
            self._log.info("[WARNING] Could not extract image from download in order to send notification")
            return None

    def _cover_later(self, item, config):
        return lambda: self._picture(self._cover(item, config))

    def _picture(self, cover):
        if not callable(cover):
            return cover
        try:
            return cover()
        except Exception:
            self._log.info("[WARNING] Could not extract image from download in order to send notification")
            return None

    def _send(self, item, config, image):
        n = self._notifiers
        module = item.log_module
        prline, prline2 = _completion_lines(item)
        number = _shown_number(item.issue_number)
        title = "Download and Postprocessing completed"
        if config.PROWL_ENABLED:
            attempt("Prowl", lambda: n.PROWL().notify(prline, title, module=module))
        if config.PUSHOVER_ENABLED:
            attempt("Pushover", lambda: n.PUSHOVER().notify(prline, prline2, module=module, imageFile=image))
        if config.BOXCAR_ENABLED:
            attempt("Boxcar", lambda: n.BOXCAR().notify(prline=prline, prline2=prline2, module=module))
        if config.PUSHBULLET_ENABLED:
            attempt("Pushbullet", lambda: n.PUSHBULLET().notify(prline=prline, prline2=prline2, module=module))
        if config.TELEGRAM_ENABLED:
            attempt("Telegram", lambda: n.TELEGRAM().notify(prline2, image))
        if config.SLACK_ENABLED:
            attempt("Slack", lambda: n.SLACK().notify(title, prline2, module=module))
        if config.MATTERMOST_ENABLED:
            attempt(
                "Mattermost",
                lambda: n.MATTERMOST().notify(
                    "Downloading and Postprocessing completed",
                    prline2,
                    metadata={"series": item.series, "issue": number, "year": item.issue_year},
                    imageFile=image,
                    module=module,
                ),
            )
        if config.DISCORD_ENABLED:
            attempt("Discord", lambda: n.DISCORD().notify(title, prline2, module=module, imageFile=image))
        if config.EMAIL_ENABLED and config.EMAIL_ONPOST:
            self._log.info("Sending email notification")
            attempt("Email", lambda: n.EMAIL().notify(prline2, "Comicarr notification - Processed", module=module))
        if config.GOTIFY_ENABLED:
            attempt(
                "Gotify",
                lambda: n.GOTIFY().notify(
                    title,
                    prline2,
                    module=module,
                    imageFile=image,
                    metadata={
                        "series": item.series,
                        "issue": number,
                        "year": item.issue_year,
                        "issueid": item.issue_id,
                    },
                ),
            )
        if config.MATRIX_ENABLED:
            attempt("Matrix", lambda: n.MATRIX().notify(title, prline2, module=module))


def send_kept_import(item):
    from comicarr.app.library import getimage

    PostProcessNotifyStage(read_cover=getimage.read_cover).send_kept(PostProcessNotification(**item))


# ---------------------------------------------------------------------------
# Per-item processing: one matched comic issue, or one manga download.
# ---------------------------------------------------------------------------

COMPLETED = "completed"
STOPPED = "stopped"
RETRY = "retry"
ABORTED = "aborted"

DEFAULT_EXTENSIONS = (".cbr", ".cbz", ".pdf", ".cb7")


@dataclass(frozen=True)
class PostProcessItemDeps:
    """The legacy collaborators a per-item run calls, passed in by the facade.

    ADR-0005 keeps the Deferred legacy modules (``cmtag``, ``filechecker``,
    ``getimage``, ``weeklypull``) and ``updater`` out of ``comicarr/app/``, so
    the facade hands over the functions themselves. ``settle`` waits while a
    file is still being written; ``refresh_series`` refreshes series for the
    folder matcher.
    """

    place: Callable
    tag_file: Callable
    validate_directory: Callable
    set_permissions: Callable
    weekly_check: Callable
    totals: Callable
    foundsearch: Callable
    read_cover: Callable
    manga_destination: Callable
    settle: Callable = lambda _path: None
    refresh_series: Callable = lambda _comic_ids: None


@dataclass(frozen=True)
class PostProcessComicMatch:
    """One library issue (or annual) a downloaded file was matched to.

    ``manual`` is the folder matcher's row for the file when one was matched
    from a folder scan; without it the file is found in ``nzb_folder``.
    """

    comic_id: str
    issue_id: str
    issue_number: str | None
    manual: dict | None = None
    position: str | None = None


@dataclass(frozen=True)
class PostProcessItemResult:
    """How a per-item run ended.

    ``queued`` says whether the run's messages go to the caller's queue; a few
    legacy failure paths return without signalling it, and still do.
    """

    outcome: str
    queued: bool
    issue_id: str | None = None
    placed_path: str | None = None


@dataclass
class PostProcessRun:
    """The state one post-processing request carries across its items.

    ``log`` and ``messages`` are the legacy narration string and the list the
    queue consumer reads (``{"self.log": ..., "mode": ...}`` entries).
    """

    context: PostProcessContext
    nzb_name: str
    nzb_folder: str
    module: str = "[POST-PROCESSING]"
    extensions: tuple = DEFAULT_EXTENSIONS
    log: str = ""
    failed_files: int = 0
    messages: list = field(default_factory=list)
    unread: frozenset = frozenset()
    # The grabbed issue, while this run still has to import it along with others.
    closes_with: str | None = None
    # The download was scanned, and nothing in it fits an issue of the library.
    unmatched: bool = False
    unreadable: bool = False
    # A file's name shows another comic than the one it was downloaded for.
    contradicted: bool = False

    def narrate(self, message):
        self.log += message + "\n"

    def finish(self, mode, outcome=None, **extra):
        entry = {"self.log": self.log, "mode": mode}
        entry.update(extra)
        self.messages.append(entry)
        if outcome is None:
            outcome = {"stop": STOPPED, "fail": RETRY}.get(mode, STOPPED)
        return PostProcessItemResult(outcome, True, issue_id=extra.get("issueid"))

    def library_missing(self):
        """Stop until the library's disk is back. ``postprocessing`` does not count this as an attempt."""
        self.narrate("The library folder looks empty. Is its disk connected? Post-Processing ABORTED.")
        self.failed_files += 1
        return self.finish("stop", library_missing=True)

    def abort(self):
        return PostProcessItemResult(ABORTED, False)

    def journal(self, stage, *, issue_id=None, issue_arc_id=None, payload=None, placing=None):
        if issue_arc_id is None and self.leaves_row_open(issue_id):
            return PostProcessTransitionResult(self.context.canonical_release_key, stage, False)
        return _JOURNAL.transition(
            self.context, stage, issue_id=issue_id, issue_arc_id=issue_arc_id, payload=payload, placing=placing
        )

    def leaves_row_open(self, issue_id):
        """The journal row stands for the grabbed issue, so another one of the download must not move or close it."""
        return self.closes_with is not None and str(issue_id) != self.closes_with

    def tidy(self, odir=None, del_nzbdir=False, sub_path=None, cacheonly=False, filename=None, *, placed_path=None):

        config = runtime.current().config
        stage = PostProcessCleanupStage(narrate=self.narrate)
        stage.tidy(
            PostProcessCleanupContext(
                nzb_folder=self.nzb_folder,
                nzb_name=self.nzb_name,
                issue_id=self.context.issue_id,
                file_opts=config.FILE_OPTS,
                enable_meta=config.ENABLE_META,
                ddl_location=getattr(config, "DDL_LOCATION", None),
                log_module=self.module,
                cache_dir=getattr(config, "CACHE_DIR", None),
                placed_path=placed_path,
                cleanup_extra_files=bool(getattr(config, "CLEANUP_EXTRA_FILES", False)),
            ),
            odir,
            del_nzbdir=del_nzbdir,
            sub_path=sub_path,
            cacheonly=cacheonly,
            filename=filename,
        )
        return stage.kept

    def log_placement_failure(self, operation, src, dst, error, *, module=None):
        logger.error(
            "%s Failed to %s %s to %s (release=%s, issue=%s)\n%s"
            % (
                module or self.module,
                operation,
                src,
                dst,
                self.context.canonical_release_key,
                self.context.issue_id,
                redacted_traceback(error),
            )
        )


_JOURNAL = PostProcessJournalStage()


def run_script(kind, run, nzb_name, nzb_folder, filename, path, seriesmetadata):
    """Run the configured pre (``kind="pre"``) or extra script for one file."""

    config = runtime.current().config
    if kind == "pre":
        script, shell_location, label, text = config.PRE_SCRIPTS, config.PRE_SHELL_LOCATION, "pre", False
    else:
        script, shell_location, label, text = config.EXTRA_SCRIPTS, config.ES_SHELL_LOCATION, "extra", True
    name = "PRE_SCRIPTS" if kind == "pre" else "EXTRA_SCRIPTS"
    logger.fdebug("initiating %s script detection." % label)
    run.narrate("initiating %s script detection." % label)
    logger.fdebug("comicarr.%s : %s" % (name, script))
    run.narrate("comicarr.%s : %s" % (name, script))
    with open(script, "r") as f:
        first_line = f.readline()

    if script.endswith(".sh"):
        shell_cmd = re.sub("#!", "", first_line).strip()
        if shell_cmd == "" or shell_cmd is None:
            shell_cmd = "/bin/bash"
    elif shell_location is not None:
        if "powershell" in os.path.basename(shell_location.lower()):
            shell_cmd = "%s -%s" % (shell_location, "File")
        else:
            shell_cmd = shell_location
    else:
        shell_cmd = sys.executable

    script_name = shell_cmd + " " + str(script)
    logger.fdebug("%s script detected...enabling: %s" % (label, script_name))
    script_cmd = shlex.split(script_name, posix=False) + [
        str(nzb_name),
        str(nzb_folder),
        str(filename),
        str(path),
        json.dumps(seriesmetadata),
    ]
    logger.fdebug("cmd to be executed: %s" % (script_cmd,))
    run.narrate("cmd to be executed: %s" % (script_cmd,))

    logger.fdebug("Absolute path to script: %s" % (script_cmd[0],))
    try:
        p = subprocess.Popen(
            script_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=runtime.current().prog_dir, text=text
        )
        out, _err = p.communicate()
        logger.fdebug("Script result: %s" % (out,))
        run.narrate("Script result: %s" % (out,))
    except OSError:
        logger.warn("Unable to run %s_script: %s" % (label, script_cmd))
        run.narrate("Unable to run %s_script: %s" % (label, script_cmd))


def _notify(run, deps, completion, *, series, issue_year, issue_number, placed_path, issue_id):
    # No completion attempt on this path means legacy behaviour: notify.
    completed = True if completion is None else bool(completion.recorded)
    item = PostProcessNotification(
        series=series,
        issue_year=issue_year,
        issue_number=issue_number,
        placed_path=placed_path,
        issue_id=issue_id,
        log_module=run.module,
    )
    try:
        PostProcessNotifyStage(read_cover=deps.read_cover).notify(item, completed=completed)
    except Exception as e:
        # The file is in the library. A message about it must not stop the import.
        logger.warn("%s [NOTIFICATION] Unable to send notification: %s" % (run.module, e))


_ISSUE_SUFFIXES = (
    ("au", " AU"),
    ("ai", " AI"),
    ("inh", ".INH"),
    ("now", ".NOW"),
    ("bey", ".BEY"),
    ("mu", ".MU"),
    ("hu", ".HU"),
    ("deaths", ".DEATHS"),
)


def _issue_naming_date(row):
    """The date that names an issue's file: cover date, then release, then digital, or None.

    Issue rows can hold NULL, an empty string or ``0000-00-00`` in any date
    column, and slicing a NULL aborted the whole Folder Monitor run (#1647).
    """
    for column in ("IssueDate", "ReleaseDate", "DigitalDate"):
        value = row.get(column)
        if isinstance(value, str):
            value = value.strip()
            if value[:4].isdigit() and value[:4] != "0000":
                return value
    return None


def _split_issue_suffix(issuenum):
    """Strip a known issue-number suffix: ``"5AU"`` -> ``("5", " AU")``."""

    lowered = issuenum.lower()
    for marker, suffix in _ISSUE_SUFFIXES:
        if marker in lowered and issuenum[:1].isdigit():
            return re.sub("[^0-9]", "", issuenum), suffix
    if "∞" in issuenum:
        return "infinity", "None"
    for symbol, fraction in (("\xbd", ".5"), ("\xbc", ".25"), ("\xbe", ".75")):
        if symbol in issuenum:
            whole = re.match(r"\d+", issuenum.strip())
            return (whole.group() if whole else "0") + fraction, "None"
    issue_except = "None"
    exceptionmatch = [x for x in common_numbers.ISSUE_EXCEPTIONS if x.lower() in issuenum.lower()]
    if exceptionmatch:
        logger.fdebug("[FILECHECKER] We matched on : " + str(exceptionmatch))
        for x in exceptionmatch:
            issuenum = re.sub("[^0-9]", "", issuenum)
            issue_except = x
    return issuenum, issue_except


def _pretty_issue_number(run, issuenum, issue_except):
    """The zero-padded issue number for the filename, or None if unusable.

    Returns ``(prettycomiss, issueno)``; ``prettycomiss`` is ``False`` when the
    number cannot be read at all, which ends the item without a queue signal.
    """

    module = run.module
    iss_decval = None
    if "." in issuenum:
        iss_find = issuenum.find(".")
        iss_b4dec = issuenum[:iss_find]
        if iss_b4dec == "":
            iss_b4dec = "0"
        iss_decval = issuenum[iss_find + 1 :]
        if iss_decval.endswith("."):
            iss_decval = iss_decval[:-1]
        if int(iss_decval) == 0:
            iss = iss_b4dec
            issueno = str(iss)
            run.narrate("Issue Number: %s" % issueno)
            logger.fdebug("%s Issue Number: %s" % (module, issueno))
        else:
            if len(iss_decval) == 1:
                iss = iss_b4dec + "." + iss_decval
            else:
                iss = iss_b4dec + "." + iss_decval.rstrip("0")
            issueno = iss_b4dec
            run.narrate("Issue Number: %s" % iss)
            logger.fdebug("%s Issue Number: %s" % (module, iss))
    else:
        iss = issuenum
        issueno = iss

    zeroadd = zero_suppression_prefix(runtime.current().config.ZERO_LEVEL, runtime.current().config.ZERO_LEVEL_N)
    logger.fdebug("%s Zero Suppression set to : %s" % (module, runtime.current().config.ZERO_LEVEL_N))

    prettycomiss = None
    if issueno.isalpha():
        logger.fdebug("issue detected as an alpha.")
        prettycomiss = str(issueno)
    else:
        try:
            x = float(issueno)
            if x < 0:
                logger.info("%s I've encountered a negative issue #: %s. Trying to accomodate" % (module, issueno))
                prettycomiss = "-%s%s" % (zeroadd, issueno[1:])
            elif x >= 0:
                pass
            else:
                raise ValueError
        except ValueError:
            logger.warn(
                "Unable to properly determine issue number [%s] - you should probably log this on github for help."
                % issueno
            )
            return False, issueno

    if all([prettycomiss is None, len(str(issueno)) > 0]):
        if int(issueno) < 10:
            logger.fdebug("issue detected less than 10")
            prettycomiss = _padded(zeroadd, iss, issueno, iss_decval)
        elif int(issueno) >= 10 and int(issueno) < 100:
            logger.fdebug("issue detected greater than 10, but less than 100")
            if zeroadd == "00":
                zeroadd = "0"
            prettycomiss = _padded(zeroadd, iss, issueno, iss_decval)
        else:
            logger.fdebug("issue detected greater than 100")
            if "." in iss and int(iss_decval) > 0:
                issueno = str(iss)
            prettycomiss = str(issueno)
        if issue_except != "None":
            prettycomiss = str(prettycomiss) + issue_except
        logger.fdebug(
            "%s Zero level supplement set to %s. Issue will be set as : %s"
            % (module, runtime.current().config.ZERO_LEVEL_N, prettycomiss)
        )
    return prettycomiss, issueno


def _padded(zeroadd, iss, issueno, iss_decval):
    if "." in iss:
        if int(iss_decval) > 0:
            return str(zeroadd) + str(iss)
        return str(zeroadd) + str(int(issueno))
    return str(zeroadd) + str(iss)


def _names_an_arc(ml):
    """Whether the match row carries an ``IssueArcID`` key at all.

    The legacy test was a bare ``ml["IssueArcID"]`` lookup, so a row with the
    key set to None still looked its issue up in the watched arcs.
    """
    try:
        ml["IssueArcID"]
    except Exception:
        return False
    return True


def _arc_memberships(ml):
    """The watched-arc rows the matched issue belongs to (legacy lookup)."""
    arcsforever = db.select_all(
        select(storyarcs).where(and_(storyarcs.c.ComicID == ml["ComicID"], storyarcs.c.IssueID == ml["IssueID"]))
    )
    if not arcsforever:
        id_arcsforever = db.select_one(
            select(storyarcs.c.IssueID).where(
                and_(storyarcs.c.IssueArcID == ml["IssueArcID"], storyarcs.c.ComicID == ml["ComicID"])
            )
        )
        if not id_arcsforever:
            logger.warn(
                "Unable to locate IssueID within givin Story Arc. Ensure everything is up-to-date (refreshed) for the Arc."
            )
        else:
            arcsforever = db.select_all(select(storyarcs).where(storyarcs.c.IssueID == id_arcsforever["IssueID"]))
    return arcsforever or []


def _arc_payload(run, membership, library_file):
    return {
        "mode": "story_arc",
        "arc_copy": True,
        "issueid": membership.issue_arc_id,
        "issuearcid": membership.issue_arc_id,
        "comicid": run.context.comic_id,
        "nzb_name": run.nzb_name,
        "library_file": library_file,
        "story_arc": membership.story_arc,
        "story_arc_id": membership.story_arc_id,
        "reading_order": membership.reading_order,
        "publisher": membership.publisher,
    }


def _arc_context(context, issue_arc_id):
    """The journal context for one arc copy: its own arc-scoped key."""
    key = _JOURNAL.release_key(context, issue_arc_id=issue_arc_id)
    return PostProcessContext(
        issue_id=None,
        issue_arc_id=issue_arc_id,
        comic_id=context.comic_id,
        nzb_name=context.nzb_name,
        nzb_folder=context.nzb_folder,
        api_call=context.api_call,
        ddl=context.ddl,
        canonical_release_key=key,
        log_module=context.log_module,
    )


def _claim_arc_copies(run, ml, library_file):
    """Record each arc copy as owed before the library issue completes.

    The claim carries what recovery needs to make the copy from the library
    file, so a restart after the library placement finishes the copy without
    placing the issue again.
    """
    from comicarr.app.storyarcs import ArcMembership

    claims = []
    for row in _arc_memberships(ml):
        membership = ArcMembership.from_row(row)
        arc_context = _arc_context(run.context, membership.issue_arc_id)
        _JOURNAL.transition(
            arc_context,
            journal.POST_PROCESSING,
            issue_arc_id=membership.issue_arc_id,
            payload=_arc_payload(run, membership, library_file),
        )
        claims.append((membership, arc_context))
    return claims


def finish_arc_copy(context, membership, library_file, *, config=None, place=None, destination=None, log=logger):
    """Make (or, after ``moved``, just record) one arc copy and complete it.

    ``destination`` is given when recovery finds the copy already made. Raises
    ``ArcCopyError`` when the copy fails; the arc row is then left owed.
    """
    from comicarr.app.downloads._postprocess_completion import complete
    from comicarr.app.storyarcs import copy_issue_to_arc

    payload = None
    if destination is None:
        result = copy_issue_to_arc(library_file, membership, config=config, place=place)
        destination = result.destination
        if result.operation is not None:
            payload = {
                "mode": "story_arc",
                "arc_copy": True,
                "issueid": membership.issue_arc_id,
                "issuearcid": membership.issue_arc_id,
                "library_file": library_file,
                "arc_destination": destination,
            }
            _JOURNAL.transition(context, journal.MOVED, issue_arc_id=membership.issue_arc_id, payload=payload)
    completion = complete(
        context,
        issue_arc_id=membership.issue_arc_id,
        anchor_ids=("S" + str(membership.issue_arc_id),),
        arc_scope=membership.story_arc,
        database=db,
    )
    ctrl = {"IssueArcID": membership.issue_arc_id}
    values = {"Status": "Downloaded", "Location": destination}
    log.fdebug("writing: %s -- %s" % (values, ctrl))
    db.upsert("storyarcs", values, ctrl)
    log.fdebug("%s [%s] Post-Processing completed for: %s" % (context.log_module, membership.story_arc, destination))
    return completion


def recover_arc_copy(release_key, row, payload, *, config=None):
    """Finish an owed arc copy from the journal row alone.

    The library issue is already placed, so this never touches the download:
    at ``post_processing`` it makes the copy from ``library_file``, at
    ``moved`` it only records the copy ``arc_destination`` names.
    """
    from comicarr.app.storyarcs import ArcMembership

    payload = payload or {}
    issue_arc_id = payload.get("issuearcid") or row.get("issueid")
    membership = ArcMembership(
        story_arc=payload.get("story_arc"),
        story_arc_id=payload.get("story_arc_id"),
        issue_arc_id=issue_arc_id,
        reading_order=payload.get("reading_order"),
        publisher=payload.get("publisher"),
    )
    if membership.story_arc is None:
        arc_row = db.select_one(select(storyarcs).where(storyarcs.c.IssueArcID == str(issue_arc_id)))
        if arc_row is not None:
            membership = ArcMembership.from_row(arc_row)
    context = PostProcessContext(
        issue_id=None,
        issue_arc_id=issue_arc_id,
        comic_id=payload.get("comicid"),
        nzb_name=payload.get("nzb_name") or "",
        nzb_folder=payload.get("nzb_folder") or "",
        api_call=False,
        ddl=False,
        canonical_release_key=release_key,
        log_module="[POST-PROCESSING][RECOVERY]",
    )
    destination = payload.get("arc_destination") if row.get("stage") == journal.MOVED else None
    return finish_arc_copy(context, membership, payload.get("library_file"), config=config, destination=destination)


def _placing(source, destination):
    """What a restart needs to know the file again that a run was moving into the library."""
    try:
        return {"library_file": destination, "library_size": os.path.getsize(source)}
    except OSError:
        return None


def record_placed_file(row, payload, deps):
    """Record the file that a run moved into the library just before it was cut off.

    The download is gone by then, and the name of the file need not say which
    issue it is. Returns True when the issue has its file.
    """
    issue_id, name = row.get("issueid"), os.path.basename((payload or {}).get("library_file") or "")
    if not issue_id or not name:
        return False
    series = db.select_one(
        select(comics.c.ComicID, comics.c.ComicLocation)
        .select_from(comics.join(issues, comics.c.ComicID == issues.c.ComicID))
        .where(issues.c.IssueID == str(issue_id))
    )
    if not series or not has_verified_library_file(series["ComicLocation"], name):
        return False
    path = os.path.join(series["ComicLocation"], name)
    if os.path.getsize(path) != payload.get("library_size"):
        return False
    if _holds_another_issue(series["ComicID"], issue_id, series["ComicLocation"], path):
        return False
    result = PostProcessReconcileStage(totals=deps.totals, foundsearch=deps.foundsearch).reconcile(
        PostProcessPlacedItem(series["ComicID"], str(issue_id), ISSUE, path, download_type="PP")
    )
    return result.marked_downloaded


def _copy_to_arcs(run, deps, ml, claims, dst):
    """The legacy arc branch, now through ``copy_issue_to_arc``.

    Returns a result when the item must end here, else None. A folder that
    cannot be made stops the item; a failed copy returns without signalling
    the queue, as it always has.
    """
    from comicarr.app.storyarcs import ArcCopyError, ArcFolderError

    module = run.module
    try:
        logger.info("Watchlist Story Arc match detected.")
        logger.info(ml)
        for membership, arc_context in claims:
            if runtime.current().config.COPY2ARCDIR is True:
                logger.info(
                    "%s[%s] %s into the arc folder for %s"
                    % (module, runtime.current().config.ARC_FILEOPS.upper(), dst, membership.story_arc)
                )
            try:
                finish_arc_copy(arc_context, membership, dst, place=deps.place)
            except ArcFolderError as e:
                logger.warn(
                    "%s Error trying to validate/create directory. Aborting this process at this time." % module
                )
                logger.fdebug("%s %s" % (module, e))
                return run.finish("stop")
            except ArcCopyError as e:
                run.log_placement_failure(
                    runtime.current().config.ARC_FILEOPS, dst, "the %s arc folder" % membership.story_arc, e
                )
                return run.abort()
            logger.fdebug("%s IssueArcID: %s" % (module, ml["IssueArcID"]))
    except Exception as e:
        logger.error("error encountered: %s" % e)
    return None


def _holds_another_issue(comic_id, issue_id, folder, path):
    """True when ``path`` is there already as the recorded file of another issue of the series."""
    if not os.path.lexists(path):
        return False
    held = [
        row
        for table in (issues, annuals)
        for row in db.select_all(
            select(table.c.IssueID, table.c.Location).where(table.c.ComicID == comic_id, table.c.Location.is_not(None))
        )
    ]
    here = [row for row in held if is_same_file(os.path.join(folder, row["Location"]), path)]
    return bool(here) and all(str(row["IssueID"]) != str(issue_id) for row in here)


def _replaceable(comic_id, issue_id, folder, source, download, path):
    """``path``, or the first name like it that loses nothing. None when all are taken.

    Only the recorded file of this issue may be replaced, or a copy of the same
    comic. Anything else was put there by somebody, or belongs to another series.
    ``source`` is ``download`` or its tagged copy.
    """
    table = issues if db.select_one(select(issues.c.IssueID).where(issues.c.IssueID == issue_id)) else annuals
    held = db.select_one(select(table.c.Location).where(table.c.IssueID == issue_id, table.c.ComicID == comic_id))
    recorded = os.path.join(folder, held["Location"]) if held and held["Location"] else None

    def loses_nothing(there):
        if not os.path.lexists(there):
            return True
        if any(is_same_file(own, there) for own in (source, download, recorded) if own):
            return True
        try:
            return _same_book(source, there)
        except OSError as e:
            logger.warn("[POST-PROCESSING] Unable to compare %s with %s, so it is left alone: %s" % (source, there, e))
            return False

    name = os.path.basename(path)
    paths = (os.path.join(folder, free) for free in (name, *(_another_name(name, n) for n in range(1, 100))))
    return next(filter(loses_nothing, paths), None)


def process_comic_issue(match: PostProcessComicMatch, run: PostProcessRun, deps: PostProcessItemDeps):
    """Post-process one file matched to a library issue or annual.

    Runs the stages in their legacy order: journal claim, tagging, placement
    (``moved``), cleanup, completion, reconciliation, the owed arc copies,
    weekly/extra-script hooks and the notification. A restart re-enters
    through the journal: see the post-processing migration map.
    """

    comicid = match.comic_id
    issueid = match.issue_id
    issuenumOG = match.issue_number
    ml = match.manual
    stat = match.position if match.position is not None else " [1/1]"
    module = run.module
    config = runtime.current().config

    annchk = "no"
    comicnzb = db.select_one(select(comics).where(comics.c.ComicID == comicid))
    issuenzb = db.select_one(
        select(issues).where(
            and_(issues.c.IssueID == issueid, issues.c.ComicID == comicid, issues.c.ComicName.isnot(None))
        )
    )
    if ml is not None and config.SNATCHEDTORRENT_NOTIFY:
        snatchnzb = db.select_one(
            select(snatched).where(
                and_(
                    snatched.c.IssueID == issueid,
                    snatched.c.ComicID == comicid,
                    or_(
                        snatched.c.Provider == "TPSE",
                        snatched.c.Provider == "DEM",
                        snatched.c.Provider == "WWT",
                        snatched.c.Provider == "32P",
                    ),
                    snatched.c.Status == "Snatched",
                )
            )
        )
        if snatchnzb is None:
            logger.fdebug("%s Was not snatched as a torrent. Using manual post-processing." % module)
        else:
            logger.fdebug(
                "%s Was downloaded from %s. Enabling torrent manual post-processing completion notification."
                % (module, snatchnzb["Provider"])
            )
    if issuenzb is None:
        issuenzb = db.select_one(
            select(annuals).where(
                and_(annuals.c.IssueID == issueid, annuals.c.ComicID == comicid, annuals.c.Deleted != 1)
            )
        )
        annchk = "yes"
    display_name = issuenzb["ComicName"] if annchk == "no" else issuenzb["ReleaseComicName"]
    logger.info(
        "%s %s Starting Post-Processing for %s issue: %s" % (module, stat, display_name, issuenzb["Issue_Number"])
    )
    logger.fdebug("%s issueid: %s" % (module, issueid))
    logger.fdebug("%s issuenumOG: %s" % (module, issuenumOG))
    issuenum = issuenzb["Issue_Number"]
    prettycomiss = configured.issue_words(issuenum)
    if prettycomiss is None:
        issuenum, issue_except = _split_issue_suffix(issuenum)
        prettycomiss, _issueno = _pretty_issue_number(run, issuenum, issue_except)
    if prettycomiss is False:
        return run.abort()

    if annchk == "yes":
        run.narrate("Annual detected.")
    logger.fdebug("%s Pretty Comic Issue is : %s" % (module, prettycomiss))
    naming_date = _issue_naming_date(issuenzb)
    if naming_date is None:
        issueyear = str(comicnzb["ComicYear"] or "")
        month = ""
        run.narrate("Issue has no usable date - using the series year: %s" % issueyear)
    else:
        issueyear = naming_date[:4]
        month = naming_date[5:7].replace("-", "").strip()
    run.narrate("Issue Year: %s" % issueyear)
    logger.fdebug("%s Issue Year : %s" % (module, issueyear))
    month_name = common_dates.fullmonth(month) if month.isdigit() else None
    if month_name is None:
        # Empty, not "None": a skipped "$monthname" would be cut down to "name" by "$month".
        month_name = ""
    publisher = comicnzb["ComicPublisher"]
    run.narrate("Publisher: %s" % publisher)
    logger.fdebug("%s Publisher: %s" % (module, publisher))
    agerating = comicnzb["AgeRating"]
    series = comicnzb["ComicName"]
    if annchk == "yes":
        series = issuenzb["ReleaseComicName"]
    run.narrate("Series: %s" % series)
    logger.fdebug("%s Series: %s" % (module, series))
    if comicnzb["AlternateFileName"] is None or comicnzb["AlternateFileName"] == "None":
        seriesfilename = series
    else:
        seriesfilename = comicnzb["AlternateFileName"]
        logger.fdebug(
            "%s Alternate File Naming has been enabled for this series. Will rename series to : %s"
            % (module, seriesfilename)
        )
    seriesyear = comicnzb["ComicYear"]
    run.narrate("Year: %s" % seriesyear)
    logger.fdebug("%s Year: %s" % (module, seriesyear))
    comlocation = comicnzb["ComicLocation"]
    run.narrate("Comic Location: %s" % comlocation)
    logger.fdebug("%s Comic Location: %s" % (module, comlocation))
    if library_is_missing(comlocation):
        return run.library_missing()
    comversion = comicnzb["ComicVersion"]
    run.narrate("Comic Version: %s" % comversion)
    logger.fdebug("%s Comic Version: %s" % (module, comversion))
    if comversion is None:
        comversion = "None"
    if comversion == "None":
        chunk_f_f = re.sub(r"\$VolumeN", "", config.FILE_FORMAT)
        chunk_file_format = re.compile(r"\s+").sub(" ", chunk_f_f)
        run.narrate("No version # found for series - tag will not be available for renaming.")
        logger.fdebug("%s No version # found for series, removing from filename" % module)
        logger.fdebug("%s New format is now: %s" % (module, chunk_file_format))
    else:
        chunk_file_format = config.FILE_FORMAT

    if annchk == "no":
        chunk_f_f = re.sub(r"\$Annual", "", chunk_file_format)
        chunk_file_format = re.compile(r"\s+").sub(" ", chunk_f_f)
        logger.fdebug("%s Not an annual - removing from filename parameters" % module)
        logger.fdebug("%s New format: %s" % (module, chunk_file_format))
    else:
        logger.fdebug("%s Chunk_file_format is: %s" % (module, chunk_file_format))
        once = re.sub(r"\s+", " ", chunk_file_format.replace("$Annual", ""))
        named = once.replace("$Series", seriesfilename).replace("$series", series).lower()
        # A file that it replaces may have the word twice. With another name that one would stay beside it.
        held = issuenzb["Location"] or ""
        twice = held.lower().count("annual") > 1 and os.path.lexists(os.path.join(comlocation, held))
        if "annual" in named and not twice:
            # "Batman Annual" says it already: with $Annual the file was "Batman Annual Annual 1".
            chunk_file_format = once
        elif "$Annual" not in chunk_file_format:
            prettycomiss = "Annual %s" % prettycomiss
            logger.fdebug("%s prettycomiss: %s" % (module, prettycomiss))

    ofilename = None
    odir = None
    ext = None

    if ml is None:
        found_root = False
        for root, _dirnames, filenames in safe_walk(run.nzb_folder):
            for filename in filenames:
                if filename.lower().endswith(run.extensions):
                    odir = root
                    found_root = True
                    logger.fdebug("%s odir (root): %s" % (module, odir))
                    ofilename = filename
                    logger.fdebug("%s ofilename: %s" % (module, ofilename))
                    _path, ext = os.path.splitext(ofilename)
        if not found_root:
            # The legacy body read an unbound ``odir`` here and recovered in
            # its exception handler; this is that recovery.
            logger.error(
                "%s unable to set root folder. Forcing it due to some error above most likely: no file found in %s"
                % (module, run.nzb_folder)
            )
            if os.path.isfile(run.nzb_folder) and run.nzb_folder.lower().endswith(run.extensions):
                import ntpath

                odir, ofilename = ntpath.split(run.nzb_folder)
                _path, ext = os.path.splitext(ofilename)
            else:
                odir = run.nzb_folder

        if ofilename is None:
            run.narrate("Unable to locate a valid cbr/cbz file. Aborting post-processing for this filename.")
            logger.error(
                "%s unable to locate a valid cbr/cbz file. Aborting post-processing for this filename." % module
            )
            run.failed_files += 1
            return run.finish("stop")
        logger.fdebug("%s odir: %s" % (module, odir))
        logger.fdebug("%s ofilename: %s" % (module, ofilename))

    tag_folder = None

    if ml is None:
        subpath = odir
        orig_filename = ofilename
        crcvalue = configured.crc(os.path.join(odir, ofilename))
    else:
        subpath, orig_filename = os.path.split(ml["ComicLocation"])
        crcvalue = configured.crc(ml["ComicLocation"])

    if config.ENABLE_PRE_SCRIPTS:
        seriesmetadata = {
            "name": series,
            "comicyear": seriesyear,
            "comicid": comicid,
            "issueid": issueid,
            "issueyear": issueyear,
            "issue": issuenum,
            "publisher": publisher,
        }
        run_script("pre", run, run.nzb_name, run.nzb_folder, orig_filename, subpath, seriesmetadata)

    if any([config.ENABLE_META, config.CBR2CBZ_ONLY]):
        run.narrate("Metatagging enabled - proceeding...")
        logger.fdebug("%s Metatagging enabled - proceeding..." % module)
        vol_label = seriesyear if config.CMTAG_START_YEAR_AS_VOLUME else comversion

        pre_cmtag_info = ai_metatag.before_tagging(os.path.join(odir, ofilename) if ml is None else ml["ComicLocation"])

        try:
            order_the_read = db.select_all(
                select(storyarcs.c.StoryArc, storyarcs.c.ReadingOrder).where(
                    and_(storyarcs.c.IssueID == issueid, storyarcs.c.ComicID == comicid)
                )
            )
            readingorder = None
            if order_the_read is not None:
                readingorder = [(rd["StoryArc"], rd["ReadingOrder"]) for rd in order_the_read]
            logger.fdebug("readingorder: %s" % (readingorder))

            if ml is None:
                pcheck = deps.tag_file(
                    run.nzb_folder,
                    issueid=issueid,
                    comversion=vol_label,
                    filename=os.path.join(odir, ofilename),
                    readingorder=readingorder,
                    agerating=agerating,
                )
            else:
                pcheck = deps.tag_file(
                    run.nzb_folder,
                    issueid=issueid,
                    comversion=vol_label,
                    manual="yes",
                    filename=ml["ComicLocation"],
                    readingorder=readingorder,
                    agerating=agerating,
                )
        except ImportError:
            logger.fdebug("%s the tagger could not be loaded." % module)
            logger.fdebug("%s continuing with PostProcessing, but I am not using metadata." % module)
            pcheck = "fail"

        if pcheck == "fail":
            run.narrate(
                "Unable to write metadata successfully - check comicarr.log file. Attempting to continue without tagging..."
            )
            logger.fdebug(
                "%s Unable to write metadata successfully - check comicarr.log file. Attempting to continue without tagging..."
                % module
            )
            run.failed_files += 1
        elif any([pcheck == "unrar error", pcheck == "corrupt"]):
            if ml is not None:
                run.narrate(
                    "This is a corrupt archive - whether CRC errors or it's incomplete. Marking as BAD, and not post-processing."
                )
                logger.error(
                    "%s This is a corrupt archive - whether CRC errors or it is incomplete. Marking as BAD, and not post-processing."
                    % module
                )
                run.failed_files += 1
                return run.finish("stop")
            run.narrate(
                "This is a corrupt archive - whether CRC errors or it's incomplete. Marking as BAD, and retrying a different copy."
            )
            logger.error(
                "%s This is a corrupt archive - whether CRC errors or it is incomplete. Marking as BAD, and retrying a different copy."
                % module
            )
            return run.finish(
                "fail",
                issueid=issueid,
                comicid=comicid,
                comicname=comicnzb["ComicName"],
                issuenumber=issuenzb["Issue_Number"],
                annchk=annchk,
            )
        elif pcheck.startswith("file not found"):
            filename_in_error = pcheck.split("||")[1]
            run.narrate(
                "The file cannot be found in the location provided [%s]. Please verify it exists, and re-run if necessary. Aborting."
                % filename_in_error
            )
            logger.error(
                "%s The file cannot be found in the location provided [%s]. Please verify it exists, and re-run if necessary. Aborting"
                % (module, filename_in_error)
            )
            run.failed_files += 1
            return run.finish("stop")
        else:
            odir, ofilename = os.path.split(pcheck)
            tag_folder = odir
            ext = os.path.splitext(ofilename)[1]
            run.narrate("Sucessfully wrote metadata to .cbz - Continuing..")
            logger.info("%s Sucessfully wrote metadata to .cbz (%s) - Continuing.." % (module, ofilename))
            ai_metatag.after_tagging(pcheck, issueid, pre_cmtag_info)

    file_values = {
        "$Series": seriesfilename,
        "$Issue": prettycomiss,
        "$Year": issueyear,
        "$series": series.lower(),
        "$Publisher": publisher,
        "$publisher": publisher.lower(),
        "$VolumeY": "V" + str(seriesyear),
        "$VolumeN": comversion,
        "$monthname": month_name,
        "$month": month,
        "$Annual": "Annual",
    }

    if ml:
        if tag_folder is None:
            odir, ofilename = os.path.split(ml["ComicLocation"])
            orig_filename = ofilename
        logger.fdebug("%s ofilename: %s" % (module, ofilename))
        if any([ofilename == odir, ofilename == odir[:-1], ofilename == ""]):
            run.narrate(
                "There was a problem deciphering the filename/directory - please verify that the filename : [%s] exists in location [%s]. Aborting."
                % (ofilename, odir)
            )
            logger.error(
                module
                + " There was a problem deciphering the filename/directory - please verify that the filename : [%s] exists in location [%s]. Aborting."
                % (ofilename, odir)
            )
            run.failed_files += 1
            return run.finish("stop")
        logger.fdebug("%s odir: %s" % (module, odir))
        logger.fdebug("%s ofilename: %s" % (module, ofilename))
        ext = os.path.splitext(ofilename)[1]
        logger.fdebug("%s ext: %s" % (module, ext))

    if ofilename is None or ofilename == "":
        logger.error(
            "%s Aborting PostProcessing - the filename does not exist in the location given. Make sure that %s exists and is the correct location."
            % (module, run.nzb_folder)
        )
        run.failed_files += 1
        return run.finish("stop")

    run.narrate("Original Filename: %s [%s]" % (orig_filename, ext))
    logger.fdebug("%s Original Filename: %s [%s]" % (module, orig_filename, ext))

    # The next scan of the series would read it as the issue its own name says.
    misnamed = ml is not None and ml.get("Misnamed")
    if config.FILE_FORMAT == "" or not (config.RENAME_FILES or misnamed):
        run.narrate("Rename Files isn't enabled...keeping original filename.")
        logger.fdebug("%s Rename Files is not enabled - keeping original filename." % module)
        if ofilename.lower().endswith(run.extensions):
            nfilename = ofilename[:-4]
        else:
            nfilename = ofilename
    else:
        nfilename = common_strings.replace_all(chunk_file_format, file_values)
        if config.REPLACE_SPACES:
            nfilename = nfilename.replace(" ", config.REPLACE_CHAR or "_")
    nfilename = re.sub("[\\,\\:\\?\"']", "", nfilename)
    nfilename = re.sub(r"[\/\*]", "-", nfilename)
    if ml is not None:
        # A tag that named the wrong issue was ignored, and is still in the name.
        nfilename = _strip_forced_issueid(nfilename)

    run.narrate("New Filename: %s" % nfilename)
    logger.fdebug("%s New Filename: %s" % (module, nfilename))

    src = os.path.join(odir, ofilename)
    if not deps.validate_directory(comlocation, True, module=module):
        logger.warn("%s Error trying to validate/create directory. Aborting this process at this time." % module)
        run.failed_files += 1
        return run.finish("stop")

    if config.LOWERCASE_FILENAMES:
        dst = os.path.join(comlocation, (nfilename + ext).lower())
    else:
        dst = os.path.join(comlocation, (nfilename + ext.lower()))
    if _holds_another_issue(comicid, issueid, comlocation, dst):
        nfilename = "%s #%s" % (nfilename, str(prettycomiss).replace("/", "-"))
        taken, dst = dst, os.path.join(comlocation, nfilename + ext.lower())
        if config.LOWERCASE_FILENAMES:
            dst = os.path.join(comlocation, (nfilename + ext).lower())
        logger.warn(
            "%s %s is the file of another issue, so this one is saved as %s. Add $Issue to the File Format to tell them apart."
            % (module, taken, os.path.basename(dst))
        )
        if _holds_another_issue(comicid, issueid, comlocation, dst):
            logger.error("%s %s is the file of another issue too. Aborting." % (module, dst))
            run.narrate("Another issue already uses this file name. Post-Processing ABORTED.")
            run.failed_files += 1
            return run.finish("stop")
    download = ml["ComicLocation"] if ml else os.path.join(run.nzb_folder, orig_filename)
    taken, dst = dst, _replaceable(comicid, issueid, comlocation, src, download, dst)
    if dst is None:
        logger.error("%s Every name like %s is taken. Aborting." % (module, taken))
        run.narrate("Other files already use this file name. Post-Processing ABORTED.")
        run.failed_files += 1
        return run.finish("stop")
    if dst != taken:
        nfilename = os.path.splitext(os.path.basename(dst))[0]
        logger.warn(
            "%s %s is there already and is not the recorded file of this issue, so this one is saved as %s."
            % (module, taken, os.path.basename(dst))
        )
    run.narrate("Source: %s" % src)
    run.narrate("Destination: %s" % dst)
    logger.fdebug("%s Source: %s" % (module, src))
    logger.fdebug("%s Destination: %s" % (module, dst))

    run.journal(journal.POST_PROCESSING, issue_id=issueid, placing=_placing(src, dst))

    kept = None
    if ml is None:
        downtype = "True"
        logger.fdebug("%s self.nzb_folder: %s" % (module, run.nzb_folder))
        logger.fdebug("%s odir: %s" % (module, odir))
        logger.fdebug("%s ofilename: %s" % (module, ofilename))
        logger.fdebug("%s nfilename: %s" % (module, nfilename + ext))
        _log_rename(module, config, odir, ofilename, nfilename + ext, os.path.join(odir, nfilename + ext))
        try:
            run.narrate("[%s] %s - to - %s" % (config.FILE_OPTS, src, dst))
            if disk_space.get_free_space(comlocation) is False:
                if tag_folder:
                    run.tidy(tag_folder, True, cacheonly=True)
                raise OSError
            deps.place(src, dst, Purpose.SERIES, on_existing=OnExisting.UNGUARDED)
        except Exception as e:
            run.narrate("Failed to %s %s - check log for exact error." % (config.FILE_OPTS, src))
            run.narrate("Post-Processing ABORTED.")
            run.log_placement_failure(config.FILE_OPTS, src, dst, e)
            logger.error("%s Post-Processing ABORTED" % module)
            return run.finish("stop")

        run.journal(journal.MOVED, issue_id=issueid)

        if any([config.FILE_OPTS == "move", config.FILE_OPTS == "copy"]):
            kept = run.tidy(tag_folder, True, filename=os.path.basename(orig_filename), placed_path=dst)
    else:
        downtype = "PP"
        _log_rename(
            module,
            config,
            odir,
            ofilename,
            nfilename + ext,
            os.path.join(odir, run.nzb_folder, str(nfilename + ext)),
        )
        logger.fdebug("%s odir src : %s" % (module, src))
        logger.fdebug("%s[%s] %s ... to ... %s" % (module, config.FILE_OPTS, src, dst))
        try:
            if disk_space.get_free_space(comlocation) is False:
                if tag_folder:
                    run.tidy(tag_folder, True, cacheonly=True)
                raise OSError
            deps.place(src, dst, Purpose.SERIES, on_existing=OnExisting.UNGUARDED)
        except Exception as e:
            run.log_placement_failure(config.FILE_OPTS, src, dst, e)
            logger.error("%s Post-Processing ABORTED." % module)
            run.failed_files += 1
            return run.finish("stop")
        logger.info("%s %s successful to : %s" % (module, config.FILE_OPTS, dst))

        run.journal(journal.MOVED, issue_id=issueid)

        if any([config.FILE_OPTS == "move", config.FILE_OPTS == "copy"]):
            kept = run.tidy(tag_folder, True, subpath, filename=os.path.basename(orig_filename), placed_path=dst)

    _enforce_permissions(module, config, deps, dst)

    arc_claims = []
    if _names_an_arc(ml):
        try:
            arc_claims = _claim_arc_copies(run, ml, dst)
        except Exception as e:
            logger.error("error encountered: %s" % e)

    from comicarr.app.downloads._postprocess_completion import complete

    # Mark the issue Downloaded before closing the journal row. Closed first,
    # a failed reconcile left the issue Snatched behind a terminal row that
    # Manual Review cannot reopen, so nothing showed it.
    PostProcessReconcileStage(totals=deps.totals, foundsearch=deps.foundsearch).reconcile(
        PostProcessPlacedItem(
            comic_id=comicid,
            issue_id=issueid,
            kind=ISSUE if annchk == "no" else ANNUAL,
            placed_path=dst,
            download_type=downtype,
            crc=crcvalue,
            log_module=module,
        )
    )

    completion = complete(
        run.context,
        issue_id=issueid,
        anchor_ids=(issueid,),
        database=db,
        close=not run.leaves_row_open(issueid),
        download_kept=kept,
    )

    dispiss = "#%s" % issuenumOG
    logger.fdebug("[%s][annchk:%s] issue to update: %s" % (series, annchk, dispiss))

    if arc_claims:
        ended = _copy_to_arcs(run, deps, ml, arc_claims, dst)
        if ended is not None:
            return ended

    if config.WEEKFOLDER or config.SEND2READ:
        deps.weekly_check(comicid, issuenum, file=(nfilename + ext), path=dst, module=module, issueid=issueid)

    if config.ENABLE_EXTRA_SCRIPTS:
        seriesmetadata = {
            "seriesmeta": [
                {
                    "name": series,
                    "comicyear": seriesyear,
                    "comicid": comicid,
                    "issueid": issueid,
                    "issueyear": issueyear,
                    "issue": issuenum,
                    "publisher": publisher,
                }
            ]
        }
        run_script("extra", run, run.nzb_name, run.nzb_folder, nfilename + ext, dst, seriesmetadata)

    _notify(
        run,
        deps,
        completion,
        series=series,
        issue_year=issueyear,
        issue_number=dispiss,
        placed_path=dst,
        issue_id=issueid,
    )

    logger.info("%s Post-Processing completed for: %s %s" % (module, series, dispiss))
    run.narrate("Post Processing SUCCESSFUL! ")

    run.finish("stop", COMPLETED, issueid=issueid, comicid=comicid)
    return PostProcessItemResult(COMPLETED, True, issue_id=issueid, placed_path=dst)


def _strip_forced_issueid(nfilename):
    xyb = nfilename.find("[__")
    if xyb != -1:
        yyb = nfilename.find("__]", xyb)
        if yyb != -1:
            rem_issueid = nfilename[xyb + 3 : yyb]
            logger.fdebug("issueid: %s" % rem_issueid)
            two_add = re.sub(r"\s+", "", nfilename[yyb + 3 :]).strip()
            if any([two_add == "", two_add == " "]):
                nfilename = "%s" % nfilename[:xyb].strip()
            else:
                nfilename = "%s %s" % (nfilename[:xyb].strip(), two_add)
            logger.fdebug("issueid information [%s] removed successfully: %s" % (rem_issueid, nfilename))
    return nfilename


def _log_rename(module, config, odir, ofilename, new_name, shown_target):
    if not config.RENAME_FILES:
        return
    if ofilename != new_name:
        logger.fdebug("%s Renaming %s ..to.. %s" % (module, os.path.join(odir, ofilename), shown_target))
    else:
        logger.fdebug("%s Filename is identical as original, not renaming." % module)


def _enforce_permissions(module, config, deps, dst):

    if not config.ENFORCE_PERMS:
        return
    if runtime.current().os_detect != "windows":
        deps.set_permissions(dst.rstrip())
        return
    try:
        permission = int(config.CHMOD_FILE, 8)
        os.umask(0)
        os.chmod(dst.rstrip(), permission)
    except OSError:
        logger.error(
            "%s Failed to change file permissions. Ensure that the user running Comicarr has proper permissions to change permissions in : %s"
            % (module, dst)
        )
        logger.fdebug("%s Continuing post-processing but unable to change file permissions in %s" % (module, dst))


def match_manga_issue(comic_id, parsed):
    """Return the ledger row a parsed manga file belongs to, or None.

    A pure lookup over ``parsed`` and this series' issue rows: it reads the
    database and nothing else, so it can be answered before the file is
    placed. That ordering matters -- tagging needs the IssueID, and tagging
    has to happen while the file is still at its download location.

    Chapter first, then volume: a chapter number is the more specific claim,
    and a volume-numbered file has no chapter number to offer.
    """
    if parsed is None:
        return None

    matching = None

    if parsed.get("chapter_number") is not None:
        ch_num = parsed["chapter_number"]
        ch_str = "%g" % ch_num
        matching = db.select_one(
            select(issues).where(and_(issues.c.ComicID == comic_id, issues.c.ChapterNumber == ch_str))
        )
        if matching is None:
            matching = db.select_one(
                select(issues).where(and_(issues.c.ComicID == comic_id, issues.c.Issue_Number == ch_str))
            )
            if matching is None and ch_str != str(ch_num):
                matching = db.select_one(
                    select(issues).where(and_(issues.c.ComicID == comic_id, issues.c.Issue_Number == str(ch_num)))
                )

    elif parsed.get("volume_number") is not None:
        vol_str = str(parsed["volume_number"])
        matching = db.select_one(
            select(issues).where(and_(issues.c.ComicID == comic_id, issues.c.VolumeNumber == vol_str))
        )
        if matching is None:
            # The equality above is a string comparison between two sources
            # that write the same volume differently: the parser turns `v01`
            # into int 1, so it asks for '1', while MangaDex stores
            # str(chapter.volume) and can hold '01'. Compare through the ledger
            # rule, which already owns what a volume number means.
            for row in db.select_all(
                select(issues).where(and_(issues.c.ComicID == comic_id, issues.c.VolumeNumber.isnot(None)))
            ):
                wanted = normalize_volume_number(vol_str)
                if wanted is not None and normalize_volume_number(row.get("VolumeNumber")) == wanted:
                    matching = row
                    break

    return matching


def metatag_manga_file(run, deps, filepath, issueid):
    """Write metadata into a manga file before it is placed.

    Tagging can rename the file (a .cbr is rebuilt as a .cbz), so the caller
    places whatever this returns: the tagged file on success, the original
    path otherwise. Tagging is best effort; a metadata failure must not cost
    the import, exactly as it does not on the comic path.
    """

    module = run.module

    # Same condition the comic path uses (ENABLE_META or CBR2CBZ_ONLY), read
    # defensively: a process without configuration loaded places the file
    # untagged rather than failing the import over it.
    config = runtime.current().config
    if config is None:
        return filepath
    if not (getattr(config, "ENABLE_META", False) or getattr(config, "CBR2CBZ_ONLY", False)):
        return filepath

    try:
        pcheck = deps.tag_file(run.nzb_folder, issueid=issueid, filename=filepath)
    except ImportError:
        logger.fdebug("%s the tagger could not be loaded." % module)
        return filepath
    except Exception as e:
        logger.error("%s [MANGA] Metatagging raised for %s [%s]" % (module, filepath, e))
        return filepath

    # The tagger returns a path on success and a sentinel string otherwise
    # ("fail", "corrupt", "unrar error", "file not found||<path>"). Requiring
    # an existing file rather than enumerating the sentinels means a new
    # sentinel degrades to "not tagged" instead of placing a bogus path.
    if not isinstance(pcheck, str) or not os.path.isfile(pcheck):
        logger.warn(
            "%s [MANGA] Unable to write metadata to %s [%s] - placing it untagged."
            % (module, os.path.basename(filepath), pcheck)
        )
        if pcheck != "fail":
            # These stop a comic, but manga goes on without tags. "fail" is in Activity already.
            from comicarr.app.metadata import tagging

            tagging.record_untagged(pcheck, issueid, filepath)
        return filepath

    if pcheck != filepath:
        logger.info(
            "%s [MANGA] Wrote metadata: %s -> %s" % (module, os.path.basename(filepath), os.path.basename(pcheck))
        )
    else:
        logger.info("%s [MANGA] Wrote metadata to %s" % (module, os.path.basename(pcheck)))
    return pcheck


def _zip_reads_clean(path):
    """True when ``zipfile`` opens ``path``, finds at least one entry and every entry passes its test."""
    try:
        with zipfile.ZipFile(path) as archive:
            return bool(archive.namelist()) and archive.testzip() is None
    except Exception as e:
        logger.fdebug("[POST-PROCESSING] [MANGA] zipfile cannot read %s: %s" % (path, e))
        return False


def _failed_archive_check(path):
    """Why ``path`` is a damaged ZIP or RAR, or None when it is good or can't be judged.

    A compressed RAR is tested with an external tool, and with none a good one
    can't be read either. A file that can't be opened now is not judged.
    """
    try:
        with open(path, "rb"):
            pass
    except OSError:
        return None
    condition = downloads_service.check_file_condition(path)
    if condition["status"] is not False or condition.get("untested"):
        return None
    # A .cbz that starts as none of the known formats (zeroed or missing start,
    # empty, a web page) fails as well, unless zipfile still reads it, as it
    # does a ZIP with other bytes in front.
    if condition["type"] in ("ZIP", "RAR") or (
        condition["type"] == "unknown" and path.lower().endswith(".cbz") and not _zip_reads_clean(path)
    ):
        return condition["quality"]
    return None


def _manga_target_in_library(series, issue_id):
    """True when the volume or chapter ``issue_id`` names is recorded as placed and its file is still there."""
    from comicarr.app.downloads._postprocess_completion import obligation_already_fulfilled
    from comicarr.app.manga import volumes as manga_volumes
    from comicarr.app.manga.ledger import volume_number_from_id
    from comicarr.app.manga.rescan import list_manga_files
    from comicarr.app.series.location import retained_locations

    number = volume_number_from_id(series["ComicID"], issue_id)
    if number is None:
        return obligation_already_fulfilled({"issueid": issue_id}, include_retained=True)
    # A volume is recorded by its bare file name, also when a rescan found it in a subfolder.
    # A move keeps the old folder on record only for issue files, so a volume left alone there is not found.
    placed = {
        os.path.basename(row["Location"] or "")
        for row in manga_volumes.volume_rows(series["ComicID"])
        if row["VolumeNumber"] == number and row["Status"] in manga_volumes.COVERING
    }
    return any(
        os.path.basename(path) in placed and os.path.isfile(path)
        for folder in (series["ComicLocation"], *retained_locations(series))
        for path in list_manga_files(folder)
    )


def tidy_manga_folder(run):
    """Remove a download folder that ``move`` has emptied.

    The ``move`` / ``Manual Run`` guards keep manga from asking cleanup to
    touch an operator-chosen folder, and cleanup still refuses to delete a
    directory that is not empty. The config is read through ``getattr``: this
    is the last thing a manga import does, and it must never turn a successful
    import into an exception.
    """

    if getattr(runtime.current().config, "FILE_OPTS", None) != "move" or run.nzb_name == "Manual Run":
        return
    # The download folder is never a tagging cache, even if its name matches.
    run.tidy(del_nzbdir=True)


# A file name that says what it is: a volume, a chapter, an issue or a sample.
# The last group is what continues the number, as in "v05.5", "v05-06" and "v05 -06"; a year, ".0" or
# a number in brackets set apart from it, as in "v05 (2 of 3)", does not.
_NAMES_ITSELF = re.compile(
    r"(?:#\s*\d+|(?<![a-z0-9])(?:sample|(v(?:ol(?:ume)?)?|c(?:h(?:apter)?)?)[\W_]*(\d+)"
    r"((?:[\W_](?:_|[^\w(\[{])*(?!(?:19|20)\d{2}(?!\d)|0+(?!\d))\d+)*)))(?![a-z0-9])",
    re.IGNORECASE,
)


# A number that stands alone, as in "01-05" and "(2004)"; the digits of "abc6q1" do not.
_NUMBER_ALONE = re.compile(r"(?<![^\W_])\d+(?![^\W_])")


def _as_grabbed_volume(run, parsed, filename):
    """``parsed`` as the volume that was asked for, when the file says so and was read as a chapter: "Example Vol. 14"."""
    from comicarr.app.manga.ledger import volume_number_from_id

    asked = volume_number_from_id(run.context.comic_id, run.context.issue_id)
    if asked is None or parsed is None or parsed["volume_number"] or parsed["chapter_number"] is None:
        return parsed
    stated = [
        (marker[:1].lower(), normalize_volume_number(n), more) for marker, n, more in _NAMES_ITSELF.findall(filename)
    ]
    return {**parsed, "chapter_number": None, "volume_number": asked} if stated == [("v", asked, "")] else parsed


def _grabbed_volume(run, series, series_issues, filename):
    """The volume an obfuscated file ("abc6q1.pdf") was grabbed for, or None.

    None unless the file name says nothing and the release name says that volume or nothing.
    """
    from comicarr.app.manga.manga_parser import outside_series_name, parse_manga_filename

    series_name = series["ComicName"]

    def says_nothing(name):
        # With the series in it or a number of its own, a name says something, read or not: "Example 01-05".
        return outside_series_name(name, series_name) == name and not _NUMBER_ALONE.search(name)

    grabbed = next((row for row in series_issues if row["IssueID"] == run.context.issue_id), None)
    volume = comicvine_volume_number(series, grabbed)
    if volume is None or _NAMES_ITSELF.search(filename) or not says_nothing(os.path.splitext(filename)[0]):
        return None
    # The parser reads nothing from "Title.c012.2025.Digital", so look for every
    # volume, chapter, issue or sample the release name states first.
    release_name = str(run.nzb_name)
    stated = _NAMES_ITSELF.findall(outside_series_name(release_name, series_name))
    for marker, number, more in stated:
        if marker[:1].lower() != "v" or more or normalize_volume_number(number) != volume:
            return None
    if not stated and not says_nothing(release_name):
        return None
    release = parse_manga_filename("%s.cbz" % release_name, series_name=series_name, release_names=True)
    if release is not None and (
        release["chapter_number"] is not None or normalize_volume_number(release["volume_number"]) != volume
    ):
        return None
    return volume


# What release names add to a number without saying more about the book.
_RELEASE_TAG = (
    r"(?:19|20)\d\d|digital|manga|hybrid|retail|e-?books?|comics?|scans?|web(?:rip)?|hq|hd|c2c|english|fixed|f"
)
# The group: one word of two letters or more, since "(a)" and "(b)" are halves.
_ONE_WORD = r"[^\W_](?:-?[^\W_])+"
# After the number: a title, tags and the group, in that order: " - The Name (2004) (Digital) (Group)".
_AFTER_NUMBER = re.compile(
    r"(?:\s*[-\u2013\u2014]\s+(?P<title>[^()\[\]]*?))?"
    r"(?:(?:[\W_]*(?:%s)(?![^\W_]))+(?:[\W_]*(?P<group>%s))?|\s*\[(?P<only_group>%s)\])?[\W_]*"
    % (_RELEASE_TAG, _ONE_WORD, _ONE_WORD),
    re.IGNORECASE,
)
# What a title or group may not contain: a number that is no year, or a word for a part or another edition.
_SAYS_MORE = re.compile(
    r"(?<![^\W_])(?:(?!(?:19|20)\d\d(?!\d))[^\W\d_]*\d+|\d+[\W_]*in[\W_]*\d+"
    r"|omnibus|colossal|deluxe|collect(?:ors?|ion|ed)|editions?|special|limited|box ?set|artbook|guide(?:book)?"
    r"|colou?r(?:ed)?|uncensored|censored|unofficial|fan-?made|raws?"
    r"|gaiden|season|part|half|side|volumes?|vol|chapters?|books?|extras?|bonus|omake|preview|sample|incomplete"
    r"|french|german|spanish|italian|portuguese|japanese|chinese|korean|russian|arabic|polish)(?![^\W_])",
    re.IGNORECASE,
)


def _says_only(stem, series, *, volume=None, chapter=None):
    """Whether a release name states this one volume or chapter of the series and nothing else but tags.

    The number has to be marked ("v05", "Chapter 12") and follow the series
    name directly; only the series' publisher or a "[Group]" may stand before
    it. "Example Omnibus v05", "Example v05-06" and "Example c012 (v02)" say more.
    """
    from comicarr.app.manga.manga_parser import series_name_pattern
    from comicarr.app.search.evaluation import without_publisher

    # Dots and underscores are spaces, except in "c005.5".
    text = re.sub(r"_|\.(?!(?<=\d\.)\d{1,3}(?!\d))", " ", stem).strip()
    marker = r"c(?:h(?:apter)?)?" if volume is None else r"v(?:ol(?:ume)?)?"
    names = [series_name_pattern(name) for name in (series["ComicName"], common_strings.filesafe(series["ComicName"]))]
    stated = re.compile(
        r"(?:(?:\[(?P<by>[^\[\]]*)\]\s*)?(?:%s)[\W_]*)?%s[\W_]*(?P<number>\d+(?:\.\d+)?)(?![^\W_])(?P<rest>.*)"
        % ("|".join(name for name in names if name) or r"(?!)", marker),
        re.IGNORECASE,
    )
    match = next(filter(None, map(stated.fullmatch, without_publisher(text, series.get("ComicPublisher")))), None)
    if match is None:
        return False
    number, rest = match["number"], match["rest"]
    if volume is None:
        same = float(number) == chapter
    else:
        same = normalize_volume_number(number) == volume
        if len(number) > 1:
            # "v05 (v2)" is a corrected release of volume 5.
            rest = re.sub(r"[(\[]v[2-4][)\]]", " ", rest, count=1, flags=re.IGNORECASE)
    after = _AFTER_NUMBER.fullmatch(rest)
    if not same or after is None:
        return False
    return not any(_SAYS_MORE.search(text or "") for text in (match["by"], *after.groups()))


def _manga_library_name(series, series_issues, filename, *, volume=None, chapter=None):
    """``<Series> v05`` or ``<Series> c012`` for a matched manga file.

    ``filename`` comes back unchanged when the new name would be hidden, lack
    letters of the series name, or not be read as the same number by a rescan.
    """
    from comicarr.app.manga.parse import parse_in_series_context

    if volume is not None:
        token = "v%s" % volume.zfill(2)
    else:
        whole, _, part = ("%g" % chapter).partition(".")
        token = "c%s%s" % (whole.zfill(3), "." + part if part else "")
    series_name = series["ComicName"]
    safe_name = common_strings.filesafe(series_name)
    if safe_name.startswith(".") or sum(map(str.isalnum, safe_name)) != sum(map(str.isalnum, series_name)):
        return filename
    name = "%s %s%s" % (safe_name, token, os.path.splitext(filename)[1])
    if getattr(runtime.current().config, "LOWERCASE_FILENAMES", False) is True:
        name = name.lower()
    read = parse_in_series_context(name, series=series, filenames=[name], series_name=series_name, issues=series_issues)
    if read is None or read["chapter_number"] != chapter or normalize_volume_number(read["volume_number"]) != volume:
        return filename
    return name


_NUMBER = re.compile(
    r"[\s._-]+(?:(?:v|vol|volume|c|ch|chapter)[\s._-]*\d+(?:\.\d+)?(?![^\W_])|\d+(?:\.\d+)?$)", re.IGNORECASE
)
_LONGEST_NAME = 255  # bytes, on every common file system


def _another_name(filename, number):
    """``filename`` with "(another file)" added.

    What makes it too long is cut from the text in front of the first volume or
    chapter number, or from the end if that text is shorter than the cut.
    """
    stem, ext = os.path.splitext(filename)
    end = " (another file%s)%s" % (" %d" % number if number > 1 else "", ext)
    room = _LONGEST_NAME - len(os.fsencode(end))
    given = _NUMBER.search(stem)
    front, rest = (stem[: given.start()], stem[given.start() :]) if given else (stem, "")
    if len(os.fsencode(stem)) - room >= len(os.fsencode(front)):
        front, rest = stem, ""
    kept = os.fsencode(front)[: room - len(os.fsencode(rest))]
    return kept.decode("utf-8", "ignore") + rest + end


def _same_book(left, right):
    """Whether ``right`` holds the same pages as ``left`` and none is damaged, or is identical if no pages can be read."""

    def pages(archive):
        return sorted(
            (i.filename, i.CRC, i.file_size)
            for i in archive.infolist()
            if not i.is_dir() and os.path.basename(i.filename).lower() != "comicinfo.xml"
        )

    try:
        with zipfile.ZipFile(left) as one, zipfile.ZipFile(right) as other:
            found = pages(one)
            if found:
                # The list of pages says nothing about their data, so read it.
                return found == pages(other) and other.testzip() is None
    except Exception as e:  # zipfile raises many kinds for a file it cannot read
        logger.fdebug("[MANGA] Comparing whole files, not pages: %s" % e)
    filecmp.clear_cache()  # It keeps results by size and time, so a changed file could count as the old one.
    return filecmp.cmp(left, right, shallow=False)


def _is_same_place(left, right):
    """Whether two paths name one file of one folder, also when that folder is mounted twice.

    ``right`` need not exist. Two hard links are two places.
    """
    if os.path.realpath(left) == os.path.realpath(right):
        return True
    return os.path.basename(left) == os.path.basename(right) and is_same_file(
        os.path.dirname(left), os.path.dirname(right)
    )


def process_manga_download(run: PostProcessRun, deps: PostProcessItemDeps, only: str | None = None):
    """Post-process a downloaded manga release for ``run.context.comic_id``, or ``only`` one file of its folder.

    Routes the files to the series folder under the manga destination,
    matches each to a chapter or volume through the manga filename parser,
    and marks the matched rows Downloaded.
    """

    module = run.module
    comic_id = run.context.comic_id

    comicnzb = db.select_one(select(comics).where(comics.c.ComicID == comic_id))
    if not comicnzb:
        run.narrate("Cannot find manga series in database: %s" % comic_id)
        logger.error("%s Cannot find manga series: %s" % (module, comic_id))
        return run.finish("stop")

    series_name = comicnzb["ComicName"]
    logger.info("%s Processing manga download for: %s" % (module, series_name))

    nzb_dir = run.nzb_folder
    if not nzb_dir or not os.path.isdir(nzb_dir):
        if run.nzb_name and os.path.isdir(run.nzb_name):
            nzb_dir = run.nzb_name
        else:
            run.narrate("Download directory not found")
            logger.error("%s Download directory not found: %s" % (module, nzb_dir))
            return run.finish("stop")

    manga_files = []
    if only is not None:
        manga_files.append(only)
    else:
        for root, _dirs, files in safe_walk(nzb_dir):
            for f in files:
                if any(f.lower().endswith(ext) for ext in run.extensions):
                    manga_files.append(os.path.join(root, f))

    manga_files.sort()

    if not manga_files:
        run.narrate("No manga files found in download directory")
        logger.warn("%s No manga files in: %s" % (module, nzb_dir))
        return run.finish("stop")

    manga_dest = deps.manga_destination()
    if not manga_dest:
        run.narrate("No manga destination directory configured")
        logger.error("%s No manga destination configured" % module)
        return run.finish("stop")

    from comicarr.app.series.service import persist_manga_location_if_needed

    series_folder, repointed = persist_manga_location_if_needed(comicnzb, manga_dest)
    if not series_folder:
        series_folder = comicnzb.get("ComicLocation") or os.path.join(manga_dest, common_strings.filesafe(series_name))
    if comicnzb.get("ComicLocation") != series_folder:
        comicnzb = dict(comicnzb)
        comicnzb["ComicLocation"] = series_folder

    from comicarr.app.common.library_roots import is_strict_library_descendant
    from comicarr.app.series.location import is_location_override

    if is_location_override(comicnzb):
        if not is_strict_library_descendant(series_folder, runtime.current().config):
            run.narrate("Chosen series folder is outside the allowed library roots — refusing to write")
            logger.error("%s Chosen series folder %s is outside the allowed library roots" % (module, series_folder))
            return run.finish("stop")
    elif not os.path.realpath(series_folder).startswith(os.path.realpath(manga_dest)):
        run.narrate("Series folder is outside manga destination — refusing to write")
        logger.error("%s Series folder %s is outside manga destination %s" % (module, series_folder, manga_dest))
        return run.finish("stop")

    if not os.path.isdir(series_folder):
        # A folder that was just given a new place says nothing about the disk.
        if not repointed and library_is_missing(series_folder):
            return run.library_missing()
        try:
            os.makedirs(series_folder, exist_ok=True)
            logger.fdebug("%s Created manga series directory: %s" % (module, series_folder))
        except OSError as e:
            logger.warn("%s Failed to create directory %s: %s" % (module, series_folder, e))
            run.narrate("Failed to create manga series directory")
            return run.finish("stop")

    run.journal(journal.POST_PROCESSING)

    processed = 0
    skipped = 0
    last_matched_issueid = None
    # The first download that could not be removed.
    kept = None
    matched_issueids = []
    # For the one message about this download.
    first_placed = None
    chapters, volumes = set(), set()
    from comicarr.app.manga.manga_parser import outside_series_name
    from comicarr.app.manga.parse import parse_in_series_context

    rename_files = getattr(runtime.current().config, "RENAME_FILES", False) is True
    sibling_names = [os.path.basename(path) for path in manga_files]
    series_issues = db.select_all(select(issues).where(issues.c.ComicID == comic_id))
    reconcile = PostProcessReconcileStage(totals=deps.totals, foundsearch=deps.foundsearch)
    for filepath in manga_files:
        filename = os.path.basename(filepath)
        parsed = parse_in_series_context(
            filename,
            series=comicnzb,
            filenames=sibling_names,
            series_name=series_name,
            issues=series_issues,
        )
        parsed = _as_grabbed_volume(run, parsed, filename)
        run.narrate("Found manga file: %s" % filename)

        if not os.path.realpath(filepath).startswith(os.path.realpath(nzb_dir)):
            logger.warning("%s Skipping file outside download directory: %s" % (module, filepath))
            continue

        failure = _failed_archive_check(filepath)
        if failure is not None:
            logger.warn("%s [MANGA] %s failed the file check (%s) - not importing it." % (module, filename, failure))
            run.narrate("File check failed, not imported: %s" % filename)
            skipped += 1
            continue

        # A volume file is owned as a volume, never as one of its chapter
        # rows (ADR-0004, #1278); it has no issue row to tag from. ComicVine
        # is the exception: there the issue row is the volume, so it is
        # tagged from and marked too.
        volume_number = None
        volume_issue = None
        if parsed is not None and is_volume_target(parsed.get("chapter_number"), parsed.get("volume_number")):
            volume_number = normalize_volume_number(parsed.get("volume_number"))
        obfuscated = parsed is None and len(manga_files) == 1
        if obfuscated:
            volume_number = _grabbed_volume(run, comicnzb, series_issues, filename)
        if volume_number is not None:
            volume_issue = next(
                (row for row in series_issues if comicvine_volume_number(comicnzb, row) == volume_number), None
            )

        # Resolve the ledger row first: the tagger needs the IssueID, and
        # tagging happens here, at the download location, because it can
        # rename the file -- so the name that gets placed is the tagged one.
        matching = volume_issue if volume_number is not None else match_manga_issue(comic_id, parsed)

        # Without the series in its name it may be another book. One of this series that the
        # library can't list, as "v05-06", still goes into the folder under its own name.
        stem = os.path.splitext(filename)[0]
        if matching is None and volume_number is None and outside_series_name(stem, series_name) == stem:
            logger.warn(
                "%s %s matches no chapter and does not name %s - not importing it" % (module, filename, series_name)
            )
            run.narrate("Matches no chapter or volume of this series, not imported: %s" % filename)
            skipped += 1
            continue

        # Kept so the download original can be tidied after placement: the
        # tagger copies into CACHE_DIR and returns the CACHE path, so what
        # placement consumes is the copy, not the download.
        pre_tag_path = filepath

        if matching is not None:
            # Best effort: a row without an IssueID cannot be tagged, but it
            # can still be placed and marked, so this must not raise.
            try:
                tag_issueid = matching["IssueID"]
            except (KeyError, TypeError, IndexError):
                tag_issueid = None
            if tag_issueid is not None:
                filepath = metatag_manga_file(run, deps, filepath, tag_issueid)
                filename = os.path.basename(filepath)

        if obfuscated and volume_number is not None:
            # A folder rescan has only the name to go by.
            filename = "%s v%s%s" % (
                common_strings.filesafe(series_name),
                volume_number.zfill(2),
                os.path.splitext(filename)[1],
            )

        dst = wanted = os.path.join(series_folder, filename)
        if rename_files:
            number = {"volume": volume_number, "chapter": parsed["chapter_number"] if parsed is not None else None}
            if (
                parsed is not None
                and (volume_number is not None or (matching is not None and number["chapter"] is not None))
                # A file already in the series folder keeps its name.
                and not is_path_within_allowed_dirs(pre_tag_path, [series_folder])
                and _says_only(os.path.splitext(os.path.basename(pre_tag_path))[0], comicnzb, **number)
            ):
                wanted = os.path.join(series_folder, _manga_library_name(comicnzb, series_issues, filename, **number))
        try:
            # A file imported from its own place in the library is replaced, by itself with new tags.
            if (rename_files or os.path.lexists(dst)) and not _is_same_place(pre_tag_path, dst):
                names = [os.path.basename(wanted), filename, *(_another_name(filename, n) for n in range(1, 100))]
                dst, placed = place_under_free_name(filepath, series_folder, names, same_book=_same_book)
                filename = os.path.basename(dst)
            else:
                placement = deps.place(filepath, dst, Purpose.SERIES, on_existing=OnExisting.DISPLACE)
                placed = placement.outcome is not Outcome.ALREADY_PLACED
        except Exception as e:
            run.log_placement_failure("place", filepath, dst, e)
            run.narrate("Failed to move/copy manga file: %s" % filename)
            continue

        if not placed:
            logger.fdebug("%s Manga file already placed, skipping placement: %s" % (module, filename))
        else:
            logger.info("%s Placed manga file: %s -> %s" % (module, filename, series_folder))

        # Under FILE_OPTS = move, placement consumed the TAGGED copy out of the
        # cache, so the download original is still there and the next pass
        # picks it up again. Remove it per file rather than through cleanup,
        # which works on the whole folder and would take files this run has
        # not placed yet. Skipped when tagging produced no new path, and when
        # the series folder is the download folder and tagging kept the name:
        # the file at pre_tag_path is then the one just placed.
        if (
            filepath != pre_tag_path
            and getattr(runtime.current().config, "FILE_OPTS", None) == "move"
            and not _is_same_place(pre_tag_path, dst)
            and os.path.isfile(pre_tag_path)
        ):
            try:
                os.remove(pre_tag_path)
                logger.fdebug("%s Removed the pre-tag download original: %s" % (module, pre_tag_path))
            except OSError as e:
                logger.warn(
                    "%s Unable to remove the pre-tag download original %s [%s] -- it will be re-processed"
                    % (module, pre_tag_path, e)
                )

        if (
            placed
            and getattr(runtime.current().config, "FILE_OPTS", None) == "move"
            and not _is_same_place(pre_tag_path, dst)
            and os.path.isfile(pre_tag_path)
        ):
            kept = kept or pre_tag_path

        if filepath != pre_tag_path:
            # The tagged copy has its own folder in the cache.
            run.tidy(os.path.dirname(filepath), cacheonly=True, placed_path=dst)

        run.journal(journal.POST_PROCESSING)

        if volume_number is not None:
            from comicarr.app.manga import volumes as manga_volumes

            issueid = manga_volumes.record_volume(
                comic_id, volume_number, manga_volumes.DOWNLOADED, location=os.path.basename(dst)
            )
        if volume_number is not None and matching is None:
            from comicarr.app.downloads import queries as downloads_queries

            downloads_queries.mark_snatched_post_processed(issueid)
            logger.info("%s Volume %s is in the library: %s" % (module, volume_number, filename))
            run.narrate("Matched to volume %s" % volume_number)
            matched_issueids.append(issueid)
            last_matched_issueid = issueid
            processed += 1
        elif matching:
            issueid = matching["IssueID"]
            reconcile.reconcile(
                PostProcessPlacedItem(
                    comic_id=comic_id,
                    issue_id=issueid,
                    kind=MANGA,
                    placed_path=dst,
                    log_module=module,
                )
            )
            logger.info("%s Matched and marked downloaded: %s (IssueID: %s)" % (module, filename, issueid))
            run.narrate("Matched to chapter IssueID: %s" % issueid)

            matched_issueids.append(issueid)

            last_matched_issueid = issueid
            processed += 1
        else:
            logger.warn("%s Unable to match %s to any chapter for %s" % (module, filename, series_name))
            continue

        first_placed = first_placed or dst
        if volume_number is not None:
            volumes.add(str(volume_number))
        elif matching.get("Issue_Number"):
            chapters.add(str(matching["Issue_Number"]))

    if processed > 0:
        reconcile.recount_series(comic_id)

    if processed > 0:
        run.narrate("Post Processing SUCCESSFUL! %d file(s) processed" % processed)
    else:
        run.narrate("Manga post-processing complete: 0 files matched to chapters")
    logger.info("%s Manga post-processing complete for %s: %d files" % (module, series_name, processed))

    # A file that failed the check or matched nothing does so on every retry, so a run that skipped
    # one settles what it was grabbed for now: closed under that id if it is in
    # the library, sent to Needs you if not. An import that names no volume or
    # chapter has nothing to settle and ends as before.
    finished = processed > 0
    closing_issueid = last_matched_issueid
    grabbed_issueid = run.context.issue_id
    if processed and grabbed_issueid in matched_issueids:
        # The journal row stands for what was grabbed, whichever file came last.
        closing_issueid = grabbed_issueid
    elif skipped and grabbed_issueid is not None:
        closing_issueid = grabbed_issueid
        if _manga_target_in_library(comicnzb, grabbed_issueid):
            finished = True
            # Its snatch anchor goes with the close.
            matched_issueids.append(grabbed_issueid)
        else:
            finished = False
            from comicarr.app.attention import ManualReview, record

            logger.warn(
                "%s [MANGA] %s is not in the library and %d file(s) were not imported - download sent to Needs you."
                % (module, grabbed_issueid, skipped)
            )
            record(
                ManualReview(
                    release_key=_JOURNAL.release_key(run.context),
                    reason="done_signal_without_library_placement",
                    issue_id=grabbed_issueid,
                )
            )

    if finished:
        from comicarr.app.downloads._postprocess_completion import complete

        run.journal(journal.MOVED, issue_id=closing_issueid)
        completion = complete(
            run.context,
            issue_id=closing_issueid,
            anchor_ids=tuple(matched_issueids),
            database=db,
            download_kept=kept,
        )
        tidy_manga_folder(run)
        if first_placed is not None:
            _notify(
                run,
                deps,
                completion,
                series=series_name,
                issue_year=comicnzb.get("ComicYear") or None,
                issue_number=_shown_arrivals(chapters, volumes),
                placed_path=first_placed,
                issue_id=closing_issueid,
            )

    extra = {"comicid": comic_id}
    if last_matched_issueid:
        extra["issueid"] = last_matched_issueid
    run.finish("stop", COMPLETED if processed > 0 else STOPPED, **extra)
    return PostProcessItemResult(
        COMPLETED if processed > 0 else STOPPED, True, issue_id=last_matched_issueid, placed_path=None
    )


# ---------------------------------------------------------------------------
# A whole post-processing request: resolve the folder, match it, process it.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PostProcessRequest:
    """One post-processing request, as a downloader or a folder scan makes it.

    ``nzb_name`` is ``"Manual Run"`` for a folder scan. ``journal_release_key``
    is the journal row the caller claimed, so every marker advances it.
    ``issue_chosen`` says that a person picked the issue for this file, and
    ``file_chosen`` that they named the file as well.
    """

    nzb_name: str
    nzb_folder: str
    issue_id: str | None = None
    comic_id: str | None = None
    api_call: bool = False
    ddl: bool = False
    module: str | None = None
    journal_release_key: str | None = None
    issue_chosen: bool = False
    file_chosen: bool = False


_INPUT = PostProcessInputStage()


def _rename(deps, src, dst):
    return deps.place(src, dst, Purpose.RELOCATE, on_existing=OnExisting.REFUSE).destination


def process_download(request: PostProcessRequest, *, match: Callable, deps: PostProcessItemDeps):
    """Run one request; return the messages it posted, or None for none.

    ``match`` is the folder matcher (``comicarr.app.downloads.postprocess_match.match_folder``),
    passed in by the facade like the other legacy collaborators.
    """

    config = runtime.current().config
    module = request.module + "[POST-PROCESSING]" if request.module is not None else "[POST-PROCESSING]"
    extensions = tuple(x for x in DEFAULT_EXTENSIONS if x not in config.IGNORE_SEARCH_WORDS)
    api_call = request.api_call is True
    ddl = request.ddl is True

    def new_run(nzb_folder, issue_id, issue_arc_id, comic_id, log):
        return PostProcessRun(
            context=PostProcessContext(
                issue_id=issue_id,
                issue_arc_id=issue_arc_id,
                comic_id=comic_id,
                nzb_name=request.nzb_name,
                nzb_folder=nzb_folder,
                api_call=api_call,
                ddl=ddl,
                canonical_release_key=request.journal_release_key,
                log_module=module,
            ),
            nzb_name=request.nzb_name,
            nzb_folder=nzb_folder,
            module=module,
            extensions=extensions,
            log=log,
        )

    log = "nzb name: %s\nnzb folder: %s\n" % (request.nzb_name, request.nzb_folder)
    logger.fdebug("%s nzb name: %s" % (module, request.nzb_name))
    logger.fdebug("%s nzb folder: %s" % (module, request.nzb_folder))
    use_sabnzbd = runtime.current().use_sabnzbd == 1
    use_nzbget = runtime.current().use_nzbget == 1
    input_result = _INPUT.resolve(
        PostProcessInputContext(
            nzb_name=request.nzb_name,
            nzb_folder=request.nzb_folder,
            module=module,
            ddl=ddl,
            use_sabnzbd=use_sabnzbd,
            use_nzbget=use_nzbget,
            sab_direct_unpack=(config.SAB_DIRECT_UNPACK if use_sabnzbd else False),
            sab_directory=(config.SAB_DIRECTORY if use_sabnzbd else None),
            nzbget_directory=(config.NZBGET_DIRECTORY if use_nzbget else None),
            nzbget_category=(config.NZBGET_CATEGORY if use_nzbget else None),
        )
    )
    if request.file_chosen and os.path.isfile(os.path.join(request.nzb_folder, request.nzb_name)):
        # The operator said where it is. The settings of the client only know its jobs.
        input_result = PostProcessInputResult(request.nzb_folder)
    nzb_folder = input_result.folder
    if input_result.error is not None:
        run = new_run(nzb_folder, request.issue_id, None, request.comic_id, log)
        run.finish("stop")
        return run.messages

    if request.comic_id is not None:
        series = db.select_one(
            select(comics.c.ComicID, comics.c.ContentType, comics.c.ContentKindSetBy).where(
                comics.c.ComicID == request.comic_id
            )
        )
        if series_kind.is_manga(series if series is not None else request.comic_id):
            logger.fdebug(
                "%s Manga series detected (ComicID: %s) - branching to manga post-processing"
                % (module, request.comic_id)
            )
            run = new_run(nzb_folder, request.issue_id, None, request.comic_id, log)
            run.narrate("Manga series detected - using manga post-processing path")
            process_manga_download(run, deps)
            return run.messages or None

    grabbed = None
    if api_call and not ddl:
        grabbed = release_evidence.grabbed_release(request.journal_release_key, request.issue_id)
    matches = match(
        request.nzb_name,
        nzb_folder,
        **({"release": grabbed} if grabbed else {}),
        **({"file_chosen": True} if request.file_chosen else {}),
        issueid=request.issue_id,
        comicid=request.comic_id,
        apicall=api_call,
        module=module,
        extensions=extensions,
        log=log,
        trust_tag=request.issue_chosen,
        refresh_series=deps.refresh_series,
        rename=lambda src, dst: _rename(deps, src, dst),
    )
    run = new_run(matches.nzb_folder, matches.issue_id, matches.issue_arc_id, matches.comic_id, matches.log)
    process_folder_matches(run, deps, matches)
    return run.messages or None


def _damaged_since_it_passed(run, path):
    """Read a file the scan accepted unread, just before importing it."""
    if path not in run.unread:
        return False
    condition = downloads_service.check_and_remember(path)
    if condition["status"]:
        return False
    logger.warn(f"CRC Check: File {path} failed condition check ({condition['quality']}).  Ignoring file.")
    return True


def _import_scanned_volume(run, deps, volume):
    """Import one manga volume file a folder scan found, unless the library has that volume."""
    identity = volume_id(volume.comic_id, volume.number)
    series = db.select_one(select(comics).where(comics.c.ComicID == volume.comic_id))
    if series is None or _manga_target_in_library(series, identity):
        logger.fdebug("%s Volume %s of %s is in the library already" % (run.module, volume.number, volume.comic_id))
        return
    if not os.path.isfile(volume.path) or _damaged_since_it_passed(run, volume.path):
        return
    context = replace(run.context, issue_id=identity, issue_arc_id=None, comic_id=volume.comic_id)
    own = replace(run, context=context, log="", messages=[])
    process_manga_download(own, deps, only=volume.path)
    run.messages.extend(own.messages)


def process_folder_matches(run: PostProcessRun, deps: PostProcessItemDeps, matches):
    """Place what a folder scan matched, in the order the legacy rules did.

    Arc-only files go first, then the snatch lookup the matcher handed back
    runs. A scan the rules ended stops there; otherwise each snatched
    download is processed, then the library matches.
    """
    run.unread = matches.unread
    run.contradicted = matches.contradicted
    library = [m.values for m in matches.library]
    arc_only = [m.values for m in matches.arc_only]
    if matches.exit is None:
        if place_arc_only_matches(run, deps, arc_only) is not None:
            return
        if matches.find_snatched is not None:
            matches = matches.find_snatched(run.log)
            run.log = matches.log
    if matches.exit == "abort":
        return
    if matches.exit is not None:
        run.finish(matches.exit)
        return
    for pp in matches.snatched:
        if _damaged_since_it_passed(run, pp["comiclocation"]):
            continue
        logger.info("[PPINFO-POST-PROCESSING-ATTEMPT] %s" % pp)
        process_snatched_match(run, deps, tinfo=pp)
    for volume in matches.volumes:
        _import_scanned_volume(run, deps, volume)
    if matches.volumes and not (library or arc_only):
        return
    if run.nzb_name != "Manual Run" and not (library or arc_only or matches.snatched):
        logger.info("%s No matches for %s ... exiting." % (run.module, run.nzb_name))
        run.unmatched = True
        run.unreadable = matches.unreadable
    dispatch_library_matches(run, deps, library, arc_only)


def _process_library_issue(run, deps, comicid, issueid, issuenumOG, ml=None, stat=None):
    match = PostProcessComicMatch(comicid, issueid, issuenumOG, manual=ml, position=stat)
    return process_comic_issue(match, run, deps)


def mark_pull_row_downloaded(issueid):
    """Mark a one-off's existing pull-list row as Downloaded.

    An update rather than an upsert: weekly's upsert target is (ComicID,
    IssueID), and a one-off only knows its IssueID.
    """
    with db.get_engine().begin() as conn:
        conn.execute(update(weekly).where(weekly.c.IssueID == issueid).values(STATUS="Downloaded"))


def _mark_arc_row_downloaded(ml, location):
    newVal = {"Status": "Downloaded", "Location": location}
    ctrlVal = {"IssueArcID": ml["IssueArcID"]}
    logger.fdebug("writing: %s -- %s" % (newVal, ctrlVal))
    db.upsert("storyarcs", newVal, ctrlVal)


def _arc_only_payload(run, ml, destination):
    """The ``post_processing`` claim for one arc-only placement."""
    return {
        "issueid": run.context.issue_id,
        "issuearcid": ml["IssueArcID"],
        "comicid": run.context.comic_id,
        "nzb_name": run.context.nzb_name,
        "nzb_folder": run.context.nzb_folder,
        "apicall": run.context.api_call,
        "ddl": run.context.ddl,
        "arc_only": True,
        "arc_destination": destination,
        "story_arc": ml["StoryArc"],
        "story_arc_id": ml["StoryArcID"],
    }


def recover_arc_only_placement(release_key, row, payload):
    """Finish an arc-only placement a restart interrupted, or None to re-drive.

    The file is already in the arc folder when ``arc_destination`` exists, so
    the arc row is completed from the payload alone: a ``move`` has consumed
    the source, and re-driving would find nothing to match. Without the
    placed file the source may still be there, so the caller re-drives.
    """
    destination = (payload or {}).get("arc_destination")
    issue_arc_id = (payload or {}).get("issuearcid")
    if not destination or not issue_arc_id or not os.path.isfile(destination):
        return None
    from comicarr.app.downloads._postprocess_completion import complete

    context = PostProcessContext(
        issue_id=payload.get("issueid"),
        issue_arc_id=issue_arc_id,
        comic_id=payload.get("comicid"),
        nzb_name=payload.get("nzb_name") or "",
        nzb_folder=payload.get("nzb_folder") or "",
        api_call=False,
        ddl=False,
        canonical_release_key=release_key,
        log_module="[POST-PROCESSING][RECOVERY]",
    )
    _mark_arc_row_downloaded({"IssueArcID": issue_arc_id}, destination)
    _JOURNAL.transition(context, journal.MOVED, issue_arc_id=issue_arc_id)
    completion = complete(
        context,
        issue_arc_id=issue_arc_id,
        anchor_ids=("S" + str(issue_arc_id), str(issue_arc_id)),
        arc_scope=payload.get("story_arc"),
        database=db,
    )
    logger.info(
        "[POST-PROCESSING][RECOVERY] [%s] Recorded the arc-only file already placed at %s"
        % (payload.get("story_arc"), destination)
    )
    return completion


def place_arc_only_matches(run: PostProcessRun, deps: PostProcessItemDeps, manual_arclist):
    """Place files that belong to a watched arc and no watched series.

    Returns None to go on, or how the request ended.
    """
    from comicarr.app.downloads._postprocess_completion import complete

    module = run.module

    if len(manual_arclist) > 0:
        logger.info(
            "[STORY-ARC MANUAL POST-PROCESSING] I have found %s issues that belong to Story Arcs. Flinging them into the correct directories."
            % len(manual_arclist)
        )
        multiple_arcs = None
        ml_cnt = 0
        source = None
        for ml in manual_arclist:
            # The multiple-arc bookkeeping is for one file in several arcs;
            # a different file starts its own count and placement lookup.
            if ml["ComicLocation"] != source:
                source = ml["ComicLocation"]
                multiple_arcs = None
                ml_cnt = 0
            ml_cnt += 1
            issueid = ml["IssueID"]
            ofilename = orig_filename = ml["ComicLocation"]
            logger.info("[STORY-ARC POST-PROCESSING] Enabled for %s" % ml["StoryArc"])

            # No copy into the arc folder means no completion write here,
            # and so the legacy unconditional notification.
            completion = None
            if all([runtime.current().config.STORYARCDIR is True, runtime.current().config.COPY2ARCDIR is True]):
                if not multiple_arcs and _damaged_since_it_passed(run, ofilename):
                    continue
                grdst = storyarcs_service.arcformat(
                    ml["StoryArc"], storyarcs_service.spantheyears(ml["StoryArcID"]), ml["Publisher"]
                )
                logger.info("grdst: %s" % grdst)

                configured.crc(ofilename)

                if runtime.current().config.CMTAG_START_YEAR_AS_VOLUME:
                    vol_label = ml["SeriesYear"]
                else:
                    vol_label = ml["Volume"]

                if not multiple_arcs:
                    tag_folder = None
                    roders = db.select_all(
                        select(storyarcs.c.StoryArc, storyarcs.c.ReadingOrder).where(
                            and_(storyarcs.c.ComicID == ml["ComicID"], storyarcs.c.IssueID == issueid)
                        )
                    )
                    readingorder = None
                    if roders is not None:
                        readingorder = []
                        for rd in roders:
                            readingorder.append((rd["StoryArc"], rd["ReadingOrder"]))
                        multiple_arcs = len(readingorder)

                    logger.fdebug("readingorder: %s" % (readingorder))

                    if any([runtime.current().config.ENABLE_META, runtime.current().config.CBR2CBZ_ONLY]):
                        logger.info("[STORY-ARC POST-PROCESSING] Metatagging enabled - proceeding...")

                        pre_cmtag_info = ai_metatag.before_tagging(ofilename)

                        try:
                            metaresponse = deps.tag_file(
                                run.nzb_folder,
                                issueid=issueid,
                                comversion=vol_label,
                                filename=ofilename,
                                readingorder=readingorder,
                                agerating=None,
                            )
                        except ImportError:
                            logger.warn("%s the tagger could not be loaded." % module)
                            metaresponse = "fail"

                        if metaresponse == "fail":
                            logger.fdebug(
                                "%s Unable to write metadata successfully - check comicarr.log file. Attempting to continue without metatagging..."
                                % module
                            )
                        elif any([metaresponse == "unrar error", metaresponse == "corrupt"]):
                            logger.error(
                                "%s This is a corrupt archive - whether CRC errors or it is incomplete. Marking as BAD, and retrying it."
                                % module
                            )
                            continue
                        elif metaresponse.startswith("file not found"):
                            filename_in_error = metaresponse.split("||")[1]
                            run.narrate(
                                "The file cannot be found in the location provided for metatagging to be used [%s]. Please verify it exists, and re-run if necessary. Attempting to continue without metatagging..."
                                % (filename_in_error)
                            )
                            logger.error(
                                "%s The file cannot be found in the location provided for metatagging to be used [%s]. Please verify it exists, and re-run if necessary. Attempting to continue without metatagging..."
                                % (module, filename_in_error)
                            )
                        else:
                            tag_folder, ofilename = os.path.split(metaresponse)
                            logger.info(
                                "%s Sucessfully wrote metadata to .cbz (%s) - Continuing.." % (module, ofilename)
                            )
                            run.narrate("Sucessfully wrote metadata to .cbz (%s) - proceeding..." % ofilename)

                            ai_metatag.after_tagging(metaresponse, issueid, pre_cmtag_info)

                    dfilename = ofilename if tag_folder else ml["Filename"]
                    grab_src = os.path.join(tag_folder, ofilename) if tag_folder else ofilename

                    logger.fdebug("%s Source Path : %s" % (module, grab_src))

                checkdirectory = deps.validate_directory(grdst, True, module=module)
                if not checkdirectory:
                    logger.warn(
                        "%s Error trying to validate/create directory. Aborting this process at this time." % module
                    )
                    return run.finish("stop")

                if runtime.current().config.RENAME_FILES:
                    renamed_file = downloads_service.rename_param(
                        ml["ComicID"],
                        ml["ComicName"],
                        ml["IssueNumber"],
                        dfilename,
                        issueid=ml["IssueID"],
                        arc=ml["StoryArc"],
                    )
                    if renamed_file:
                        dfilename = renamed_file["nfilename"]
                        logger.fdebug("%s Renaming file to conform to configuration: %s" % (module, ofilename))

                if runtime.current().config.READ2FILENAME:
                    if multiple_arcs > 1:
                        new_path_f = dfilename[dfilename.find("-") + 1 :].strip()
                    else:
                        new_path_f = os.path.split(dfilename)[1]
                    logger.fdebug("%s readingorder#: %s" % (module, ml["ReadingOrder"]))
                    if int(ml["ReadingOrder"]) < 10:
                        readord = "00" + str(ml["ReadingOrder"])
                    elif int(ml["ReadingOrder"]) >= 10 and int(ml["ReadingOrder"]) <= 99:
                        readord = "0" + str(ml["ReadingOrder"])
                    else:
                        readord = str(ml["ReadingOrder"])
                    dfilename = "%s-%s" % (readord, new_path_f)

                grab_dst = os.path.join(grdst, os.path.basename(dfilename))

                logger.fdebug("%s Destination Path : %s" % (module, grab_dst))
                logger.fdebug("%s Source Path : %s" % (module, grab_src))

                logger.info(
                    "%s[ONE-OFF MODE][%s] %s into directory : %s"
                    % (module, runtime.current().config.ARC_FILEOPS.upper(), grab_src, grab_dst)
                )

                # The destination rides on the claim so a restart after a
                # ``move`` consumed the source can still finish the arc row
                # from the placed file (recover_arc_only_placement, #1296).
                run.journal(
                    "post_processing",
                    issue_arc_id=ml["IssueArcID"],
                    payload=_arc_only_payload(run, ml, grab_dst),
                )

                try:
                    checkspace = disk_space.get_free_space(grdst)
                    if checkspace is False:
                        if tag_folder:
                            run.tidy(tag_folder, True, cacheonly=True)
                        raise OSError
                    mult_count = False
                    if ml_cnt != multiple_arcs:
                        mult_count = True
                    logger.fdebug(
                        "ml_cnt: %s / multiple_arcs: %s --- multiple arc entry: %s"
                        % (ml_cnt, multiple_arcs, mult_count)
                    )
                    deps.place(
                        grab_src,
                        grab_dst,
                        Purpose.ONE_OFF,
                        on_existing=OnExisting.UNGUARDED,
                        multiple=mult_count,
                    )
                except Exception as e:
                    run.log_placement_failure(
                        runtime.current().config.ARC_FILEOPS, grab_src, grab_dst, e, module="%s [ONE-OFF MODE]" % module
                    )
                    return run.abort()

                # The arc row is written before ``moved``: recovery finishes a
                # ``moved`` row without re-driving the copy, so the row must
                # already name the placed file. A restart before this point
                # leaves the row at ``post_processing``, which re-drives it.
                _mark_arc_row_downloaded(ml, grab_dst)
                run.journal("moved", issue_arc_id=ml["IssueArcID"])

                if any([runtime.current().config.FILE_OPTS == "move", runtime.current().config.FILE_OPTS == "copy"]):
                    if mult_count is False:
                        run.tidy(tag_folder, True, filename=os.path.basename(orig_filename), placed_path=grab_dst)
                    else:
                        logger.fdebug(
                            "Not deleting %s due to belonging to multiple arcs - will delete in subsequent pass(es)"
                            % os.path.basename(orig_filename)
                        )
                completion = complete(
                    run.context,
                    issue_arc_id=ml["IssueArcID"],
                    anchor_ids=("S" + str(ml["IssueArcID"]), str(ml["IssueArcID"])),
                    arc_scope=ml["StoryArc"],
                    database=db,
                )

                logger.fdebug("%s IssueArcID: %s" % (module, ml["IssueArcID"]))
            else:
                grab_dst = ml["ComicLocation"]
                _mark_arc_row_downloaded(ml, grab_dst)
            deps.foundsearch(
                ComicID=ml["ComicID"],
                mode="story_arc",
                IssueID=ml["IssueID"],
                IssueArcID=ml["IssueArcID"],
                down="PP",
            )
            if all([runtime.current().config.STORYARCDIR is True, runtime.current().config.COPY2ARCDIR is True]):
                logger.fdebug("%s [%s] Post-Processing completed for: %s" % (module, ml["StoryArc"], grab_dst))
            else:
                logger.fdebug(
                    "%s [%s] Post-Processing completed for: %s" % (module, ml["StoryArc"], ml["ComicLocation"])
                )

            _notify(
                run,
                deps,
                completion,
                series=ml["ComicName"],
                issue_year=ml["IssueYear"],
                issue_number=ml["IssueNumber"],
                placed_path=grab_dst,
                issue_id=issueid,
            )

            run.journal("post_processed", issue_arc_id=ml["IssueArcID"])
    return None


def _grabbed_among(run, matches):
    """The issue the claimed journal row was grabbed for, when it is one of several ``matches``."""
    key = run.context.canonical_release_key
    if key is None or len(matches) < 2:
        return None
    row = journal.read_one(key)
    grabbed = str((row or {}).get("issueid") or "")
    return grabbed if any(str(match["IssueID"]) == grabbed for match in matches) else None


def dispatch_library_matches(run: PostProcessRun, deps: PostProcessItemDeps, manual_list, manual_arclist):
    """Process each library match, then post the request's summary."""

    module = run.module
    # The legacy loop read the last arc-only row for a one-arc summary.
    ml = manual_arclist[-1] if manual_arclist else None

    if any(
        [
            run.nzb_name == "Manual Run",
            run.context.issue_id is not None,
            run.context.comic_id is not None,
            run.context.api_call is True,
        ]
    ):
        annualtype = None
        issuenumOG = None
        if len(manual_list) == 0 and len(manual_arclist) == 0:
            if run.nzb_name == "Manual Run":
                logger.info("%s No matches for Manual Run ... exiting." % module)
            return run.finish("stop", unmatched=run.unmatched, contradicted=run.contradicted, unreadable=run.unreadable)
        elif len(manual_arclist) > 0:
            if len(manual_arclist) > 1:
                logger.info(
                    "%s Manual post-processing completed for %s story-arc issues." % (module, len(manual_arclist))
                )
            try:
                dspcname = None
                dspcyear = None
                if len(manual_arclist) == 1:
                    dspcname = ml["ComicName"]
                    dspcyear = ml["SeriesYear"]
                    annualtype = ml["AnnualType"]
                    issuenumOG = ml["IssueNumber"]
                    logger.info(
                        "%s[STORY-ARC] Manual post-processing completed for %s issue belonging to %s"
                        % (module, len(manual_arclist), ml["StoryArc"])
                    )
            except Exception:
                dspcname = None
                dspcyear = None
        i = 0
        run.closes_with = _grabbed_among(run, manual_list)

        for ml in manual_list:
            i += 1
            comicid = ml["ComicID"]
            issueid = ml["IssueID"]
            issuenumOG = ml["IssueNumber"]
            dspcname = ml["ComicName"]
            dspcyear = ml["SeriesYear"]
            deps.settle(ml["ComicLocation"])
            if (
                run.nzb_name == "Manual Run"
                and run.context.canonical_release_key is None
                and runtime.current().stopping.is_set()
            ):
                i -= 1
                logger.info(
                    "%s Comicarr is stopping: %s matched files stay in the folder for the next scan."
                    % (module, len(manual_list) - i)
                )
                break

            dupthis = downloads_service.duplicate_filecheck(
                ml["ComicLocation"], ComicID=comicid, IssueID=issueid, came_along=_came_along(run, issueid)
            )
            # Before the library's own copy makes way for this one.
            if dupthis["action"] in ("write", "dupe_src") and _damaged_since_it_passed(run, ml["ComicLocation"]):
                continue
            if dupthis["action"] == "dupe_src" or dupthis["action"] == "dupe_file":
                if runtime.current().config.DDUMP and not all(
                    [runtime.current().config.DUPLICATE_DUMP is None, runtime.current().config.DUPLICATE_DUMP == ""]
                ):
                    dupchkit = _move_duplicate(deps, dupthis)
                    if not dupchkit:
                        logger.warn("Unable to move duplicate file - skipping post-processing of this file.")
                        continue

            if any([dupthis["action"] == "write", dupthis["action"] == "dupe_src"]):
                stat = " [%s/%s]" % (i, len(manual_list))
                _process_library_issue(run, deps, comicid, issueid, issuenumOG, ml, stat)

        if run.failed_files == 0:
            if all([run.context.comic_id is not None, run.context.issue_id is None]):
                try:
                    logger.info(
                        "%s post-processing of pack completed for %s issues of %s (%s)."
                        % (module, i, dspcname, dspcyear)
                    )
                    global_line = "Successfully post-processed pack for %s issues of %s (%s)" % (
                        i,
                        dspcname,
                        dspcyear,
                    )
                except Exception:
                    logger.info("%s post-processing of pack completed for %s issues." % (module, i))
                    global_line = "Successfully post-processed pack for %s issues." % (i)

            elif run.context.issue_id is not None:
                if ml:
                    t_comicname = ml["ComicName"]
                    t_annualtype = ml["AnnualType"]
                    if t_annualtype is not None:
                        try:
                            t_comicname = ml["AnnualSeries"]
                        except Exception:
                            pass
                        else:
                            if t_annualtype == "Annual":
                                t_annualtype = None
                    t_issuenumber = ml["IssueNumber"]
                else:
                    t_comicname = dspcname
                    t_annualtype = annualtype
                    t_issuenumber = issuenumOG
                if t_annualtype is not None:
                    logger.info(
                        "%s direct post-processing of issue completed for %s %s #%s."
                        % (module, t_comicname, t_annualtype, t_issuenumber)
                    )
                    global_line = "Successfully post-processed</br> %s %s %s" % (
                        t_comicname,
                        t_annualtype,
                        t_issuenumber,
                    )
                else:
                    if t_issuenumber is not None:
                        logger.info(
                            "%s direct post-processing of issue completed for %s #%s."
                            % (module, t_comicname, t_issuenumber)
                        )
                        global_line = "Successfully post-processed</br> %s #%s" % (t_comicname, t_issuenumber)
                    else:
                        logger.info("%s direct post-processing of issue completed for %s." % (module, t_comicname))
                        global_line = "Successfully post-processed</br> %s" % (t_comicname)
            else:
                if i == 0 and len(manual_arclist) >= 1:
                    global_line = "Successfully post-processed</br> %s storyarc issues" % len(manual_arclist)
                else:
                    logger.info("%s Manual post-processing completed for %s issues." % (module, i))
                    global_line = "Manual post-processing completed for %s issues" % (i)
        else:
            if run.context.comic_id is not None:
                logger.info(
                    "%s post-processing of pack completed for %s issues [FAILED: %s]" % (module, i, run.failed_files)
                )
                global_line = "Successfully post-processing of pack completed for %s issues [FAILED: %s]" % (
                    i,
                    run.failed_files,
                )
            else:
                logger.info(
                    "%s Manual post-processing completed for %s issues [FAILED: %s]" % (module, i, run.failed_files)
                )
                global_line = "Successfully post-processed %s issues [FAILED: %s]" % (i, run.failed_files)

        logger.fdebug("%s %s" % (module, global_line))

        return run.finish("stop", failed_files=run.failed_files)


def _grabbag_dir():
    config = runtime.current().config
    if config.GRABBAG_DIR is None:
        config.GRABBAG_DIR = os.path.join(config.DESTINATION_DIR, "Grabbag")
    return config.GRABBAG_DIR


def process_snatched_match(run: PostProcessRun, deps: PostProcessItemDeps, tinfo=None, manual=None):
    """Process a download identified from what was snatched, not its filename."""
    from comicarr.app.downloads._postprocess_completion import complete

    module = run.module
    manual_list = None
    if tinfo is not None:
        sandwich = None
        issueid = tinfo["issueid"]
        comicid = tinfo["comicid"]
        comicname = tinfo["comicname"]
        seriesyear = tinfo["seriesyear"]
        seriesvolume = tinfo["seriesvolume"]
        issuearcid = None
        issuenumber = tinfo["issuenumber"]
        tinfo["publisher"]
        sarc = tinfo["sarc"]
        oneoff = tinfo["oneoff"]
        if all([oneoff is True, tinfo["comiclocation"] is not None]):
            location = os.path.abspath(os.path.join(tinfo["comiclocation"], os.pardir))
        else:
            location = run.nzb_folder
        issuenzb = db.select_one(
            select(issues).where(and_(issues.c.IssueID == issueid, issues.c.ComicName.isnot(None)))
        )
        if issuenzb is None:
            logger.info("%s Could not detect as a standard issue - checking against annuals." % module)
            issuenzb = db.select_one(
                select(annuals).where(
                    and_(annuals.c.IssueID == issueid, annuals.c.ComicName.isnot(None), annuals.c.Deleted != 1)
                )
            )
            if issuenzb is None:
                logger.info("%s issuenzb not found." % module)
                if "S" in issueid:
                    sandwich = issueid
                    if oneoff is False:
                        onechk = db.select_one(
                            select(storyarcs).where(storyarcs.c.IssueArcID == re.sub("S", "", issueid).strip())
                        )
                        if onechk is not None:
                            issuearcid = onechk["IssueArcID"]
                            issuenzb = db.select_one(
                                select(issues).where(
                                    and_(issues.c.IssueID == onechk["IssueID"], issues.c.ComicName.isnot(None))
                                )
                            )
                            if issuenzb is None:
                                issuenzb = db.select_one(
                                    select(annuals).where(
                                        and_(
                                            annuals.c.IssueID == onechk["IssueID"],
                                            annuals.c.ComicName.isnot(None),
                                            annuals.c.Deleted != 1,
                                        )
                                    )
                                )
                        if issuenzb is not None:
                            issueid = issuenzb["IssueID"]
                            logger.fdebug(
                                "Reverse lookup discovered watchlisted series [issueid: %s] - adjusting so we can PP both properly."
                                % issueid
                            )
                elif "G" in issueid or "-" in issueid:
                    sandwich = 1
                elif any([oneoff is True, issueid >= "900000", issueid == "1"]):
                    logger.info(
                        "%s [ONE-OFF POST-PROCESSING] One-off download detected. Post-processing as a non-watchlist item."
                        % module
                    )
                    sandwich = None
                else:
                    logger.error(
                        "%s Unable to locate downloaded file as being initiated via Comicarr. Attempting to parse the filename directly and process."
                        % module
                    )
                    run.narrate(
                        "Unable to locate downloaded file within items I have snatched. Attempting to parse the filename directly and process."
                    )
                    return run.finish("outside")
            else:
                logger.info("%s Successfully located issue as an annual. Continuing." % module)

        if issuenzb is not None:
            logger.info("%s issuenzb found." % module)
            if common_numbers.is_number(issueid):
                sandwich = int(issuenzb["IssueID"])
        if all([sandwich is not None, common_numbers.is_number(sandwich), sarc is None]):
            if sandwich < 900000:
                pass
        else:
            if any([oneoff is True, issuenzb is None]) or int(sandwich) >= 900000:
                if sandwich is not None and "S" in sandwich:
                    run.narrate("One-off STORYARC mode enabled for Post-Processing for %s" % sarc)
                    logger.info("%s One-off STORYARC mode enabled for Post-Processing for %s" % (module, sarc))
                else:
                    run.narrate(
                        "One-off mode enabled for Post-Processing. All I'm doing is moving the file untouched into the Grab-bag directory."
                    )
                    grdst = _grabbag_dir()
                    logger.info(
                        "%s One-off mode enabled for Post-Processing. Will move into Grab-bag directory: %s"
                        % (module, grdst)
                    )
                    run.narrate("Grab-Bag Directory set to : %s" % grdst)

                odir = location

                if odir is None:
                    odir = run.nzb_folder

                ofilename = orig_filename = tinfo["comiclocation"]
                if ofilename is not None:
                    path, ext = os.path.splitext(ofilename)
                else:
                    if os.path.isfile(odir):
                        logger.fdebug(
                            "%s Assumed directory location (%s) is actually file location. Correcting..."
                            % (module, odir)
                        )
                        ofilename = orig_filename = os.path.basename(odir)
                        _, ext = os.path.splitext(ofilename)
                    else:
                        for root, _dirnames, filenames in safe_walk(odir):
                            for filename in filenames:
                                if filename.lower().endswith(run.extensions):
                                    ofilename = orig_filename = filename
                                    logger.fdebug("%s Valid filename located as : %s" % (module, ofilename))
                                    path, ext = os.path.splitext(ofilename)
                                    break

                if ofilename is None:
                    logger.error(
                        "%s Unable to post-process file as it is not in a valid cbr/cbz format or cannot be located in path. PostProcessing aborted."
                        % module
                    )
                    run.narrate("Unable to locate downloaded file to rename. PostProcessing aborted.")
                    return run.finish("stop")

                rdorder = None
                arcdata = None
                if sandwich is not None and "S" in sandwich:
                    issuearcid = re.sub("S", "", issueid)
                    logger.fdebug("%s issuearcid:%s" % (module, issuearcid))
                    arcdata = db.select_one(select(storyarcs).where(storyarcs.c.IssueArcID == issuearcid))
                    if arcdata is None:
                        logger.warn(
                            "%s Unable to locate issue within Story Arcs. Cannot post-process at this time - try to Refresh the Arc and manual post-process if necessary."
                            % module
                        )
                        run.narrate(
                            "Unable to locate issue within Story Arcs in orde to properly assign metadata. PostProcessing aborted."
                        )
                        return run.finish("stop")

                    if arcdata["Publisher"] is None:
                        arcpub = arcdata["IssuePublisher"]
                    else:
                        arcpub = arcdata["Publisher"]

                    grdst = storyarcs_service.arcformat(
                        arcdata["StoryArc"], storyarcs_service.spantheyears(arcdata["StoryArcID"]), arcpub
                    )
                    if grdst is None:
                        # Without a story arc folder the issue goes where other one-off downloads go.
                        grdst = _grabbag_dir()

                    if comicid is None:
                        comicid = arcdata["ComicID"]
                    if comicname is None:
                        comicname = arcdata["ComicName"]
                    if issuenumber is None:
                        issuenumber = arcdata["IssueNumber"]
                    issueid = arcdata["IssueID"]
                    rdorder = arcdata["ReadingOrder"]

                if runtime.current().config.CMTAG_START_YEAR_AS_VOLUME:
                    if arcdata:
                        vol_label = arcdata["SeriesYear"]
                    else:
                        vol_label = seriesyear
                else:
                    if arcdata:
                        # storyarcs has no ComicVersion; its Volume column is
                        # the same label the arc-only path uses (#1296).
                        vol_label = arcdata["Volume"]
                    else:
                        vol_label = seriesvolume

                if rdorder is not None:
                    roders = db.select_all(
                        select(storyarcs.c.StoryArc, storyarcs.c.ReadingOrder).where(
                            and_(storyarcs.c.ComicID == comicid, storyarcs.c.IssueID == issueid)
                        )
                    )
                    readingorder = None
                    if roders is not None:
                        readingorder = []
                        for rd in roders:
                            readingorder.append((rd["StoryArc"], rd["ReadingOrder"]))
                else:
                    readingorder = rdorder
                logger.fdebug("readingorder: %s" % (readingorder))

                tag_folder = None
                configured.crc(os.path.join(location, ofilename))

                if (
                    all([runtime.current().config.ENABLE_META, issueid is not None])
                    or runtime.current().config.CBR2CBZ_ONLY
                ):
                    run.narrate("Metatagging enabled - proceeding...")

                    pre_cmtag_info = ai_metatag.before_tagging(
                        odir if os.path.isfile(odir) else os.path.join(odir, ofilename)
                    )

                    try:
                        if os.path.isfile(odir):
                            tmp_ppdir = odir
                        else:
                            tmp_ppdir = os.path.join(odir, ofilename)
                        metaresponse = deps.tag_file(
                            location,
                            issueid=issueid,
                            comversion=vol_label,
                            filename=tmp_ppdir,
                            readingorder=readingorder,
                            agerating=None,
                        )
                    except ImportError:
                        logger.warn("%s the tagger could not be loaded." % module)
                        metaresponse = "fail"

                    if metaresponse == "fail":
                        logger.fdebug(
                            "%s Unable to write metadata successfully - check comicarr.log file. Attempting to continue without metatagging..."
                            % module
                        )
                    elif any([metaresponse == "unrar error", metaresponse == "corrupt"]):
                        logger.error(
                            "%s This is a corrupt archive - whether CRC errors or it is incomplete. Marking as BAD, and retrying it."
                            % module
                        )
                    elif metaresponse.startswith("file not found"):
                        filename_in_error = metaresponse.split("||")[1]
                        run.narrate(
                            "The file cannot be found in the location provided for metatagging [%s]. Please verify it exists, and re-run if necessary."
                            % filename_in_error
                        )
                        logger.error(
                            "%s The file cannot be found in the location provided for metagging [%s]. Please verify it exists, and re-run if necessary."
                            % (module, filename_in_error)
                        )
                    else:
                        tag_folder, ofilename = os.path.split(metaresponse)
                        logger.info("%s Sucessfully wrote metadata to .cbz (%s) - Continuing.." % (module, ofilename))
                        run.narrate("Sucessfully wrote metadata to .cbz (%s) - proceeding..." % ofilename)

                        ai_metatag.after_tagging(metaresponse, issueid, pre_cmtag_info)

                dfilename = os.path.basename(ofilename)
                grab_src = os.path.join(tag_folder or location or run.nzb_folder, ofilename)
                run.narrate("Source Path : %s" % grab_src)
                logger.info("%s Source Path : %s" % (module, grab_src))

                checkdirectory = deps.validate_directory(grdst, True, module=module)
                if not checkdirectory:
                    logger.warn(
                        "%s Error trying to validate/create directory. Aborting this process at this time." % module
                    )
                    return run.finish("stop")

                if runtime.current().config.RENAME_FILES:
                    renamed_file = downloads_service.rename_param(
                        comicid, comicname, issuenumber, dfilename, issueid=issueid, arc=sarc
                    )
                    if renamed_file:
                        dfilename = renamed_file["nfilename"]
                        logger.fdebug("%s Renaming file to conform to configuration: %s" % (module, dfilename))

                if sandwich is not None and "S" in sandwich:
                    if runtime.current().config.READ2FILENAME:
                        logger.fdebug("%s readingorder#: %s" % (module, arcdata["ReadingOrder"]))
                        if int(arcdata["ReadingOrder"]) < 10:
                            readord = "00" + str(arcdata["ReadingOrder"])
                        elif int(arcdata["ReadingOrder"]) >= 10 and int(arcdata["ReadingOrder"]) <= 99:
                            readord = "0" + str(arcdata["ReadingOrder"])
                        else:
                            readord = str(arcdata["ReadingOrder"])
                        dfilename = str(readord) + "-" + dfilename
                    else:
                        dfilename = ofilename
                    # A direct download's file still carries the id it was grabbed for.
                    dfilename = re.sub(r"\[__.*?__\]", "", dfilename)
                grab_dst = os.path.join(grdst, os.path.basename(dfilename))

                run.narrate("Destination Path : %s" % grab_dst)

                logger.info("%s Destination Path : %s" % (module, grab_dst))
                logger.info(
                    "%s[%s] %s into directory : %s" % (module, runtime.current().config.FILE_OPTS, ofilename, grab_dst)
                )

                # The arc's own download is recorded under the arc's id, not the issue's.
                journal_id, anchor_ids = issueid, (issueid,)
                if sandwich is not None and "S" in sandwich:
                    journal_id, anchor_ids = issuearcid, ("S" + issuearcid, issuearcid)
                run.journal("post_processing", issue_id=journal_id, issue_arc_id=issuearcid)

                try:
                    checkspace = disk_space.get_free_space(grdst)
                    if checkspace is False:
                        if tag_folder:
                            run.tidy(tag_folder, True, cacheonly=True)
                        raise OSError
                    deps.place(grab_src, grab_dst, Purpose.SERIES, on_existing=OnExisting.UNGUARDED)
                except Exception as e:
                    run.log_placement_failure(runtime.current().config.FILE_OPTS, grab_src, grab_dst, e)
                    run.narrate("Failed to %s %s: %s" % (runtime.current().config.FILE_OPTS, grab_src, e))
                    return run.finish("stop")

                run.journal("moved", issue_id=journal_id, issue_arc_id=issuearcid)

                if any([runtime.current().config.FILE_OPTS == "move", runtime.current().config.FILE_OPTS == "copy"]):
                    run.tidy(tag_folder, True, filename=os.path.basename(orig_filename), placed_path=grab_dst)

                completion = complete(
                    run.context,
                    issue_id=journal_id,
                    issue_arc_id=issuearcid,
                    anchor_ids=anchor_ids,
                    database=db,
                )

                if (sandwich is not None and "S" in sandwich) or "_" in issueid:
                    logger.info("%s IssueArcID is : %s" % (module, issuearcid))
                    ctrlVal = {"IssueArcID": issuearcid}
                    newVal = {"Status": "Downloaded", "Location": grab_dst}
                    db.upsert("storyarcs", newVal, ctrlVal)
                    deps.foundsearch(
                        ComicID=comicid,
                        mode="story_arc",
                        IssueID=issueid,
                        IssueArcID=issuearcid,
                        down="PP",
                    )
                    logger.info("%s Updated status to Downloaded" % module)

                    logger.info("%s Post-Processing completed for: [%s] %s" % (module, sarc, grab_dst))
                    run.narrate("Post Processing SUCCESSFUL! ")
                elif oneoff is True:
                    logger.info("%s IssueID is : %s" % (module, issueid))
                    ctrlVal = {"IssueID": issueid}
                    newVal = {"Status": "Downloaded"}
                    logger.info("%s Writing to db: %s -- %s" % (module, newVal, ctrlVal))
                    mark_pull_row_downloaded(issueid)
                    logger.info("%s Updated status to Downloaded" % module)
                    db.upsert("oneoffhistory", newVal, ctrlVal)
                    logger.info("%s Updated history for one-off's for tracking purposes" % module)
                    logger.info(
                        "%s Post-Processing completed for: [ %s #%s ] %s" % (module, comicname, issuenumber, grab_dst)
                    )
                    run.narrate("Post Processing SUCCESSFUL! ")

                _notify(
                    run,
                    deps,
                    completion,
                    series=comicname,
                    issue_year=None,
                    issue_number=issuenumber,
                    placed_path=grab_dst,
                    issue_id=issueid,
                )

                return run.finish("stop")

            else:
                try:
                    len(manual_arclist)
                except (TypeError, NameError):
                    manual_arclist = []

                if tinfo["comiclocation"] is None:
                    cloc = run.nzb_folder
                else:
                    cloc = tinfo["comiclocation"]

                clocation = cloc
                if os.path.isdir(cloc):
                    for root, _dirnames, filenames in safe_walk(cloc):
                        for filename in filenames:
                            if filename.lower().endswith(run.extensions):
                                clocation = os.path.join(root, filename)

                manual_list = {
                    "ComicID": tinfo["comicid"],
                    "IssueID": tinfo["issueid"],
                    "ComicLocation": clocation,
                    "SARC": tinfo["sarc"],
                    "IssueArcID": issuearcid,
                    "ComicName": tinfo["comicname"],
                    "IssueNumber": tinfo["issuenumber"],
                    "Publisher": tinfo["publisher"],
                    "OneOff": tinfo["oneoff"],
                    "ForcedMatch": False,
                }

    else:
        manual_list = manual

    if run.nzb_name == "Manual Run":
        if len(manual_list) == 0 and len(manual_arclist) == 0:
            logger.info("%s No matches for Manual Run ... exiting." % module)
            return run.finish("stop")
        elif len(manual_arclist) > 0 and len(manual_list) == 0:
            logger.info("%s Manual post-processing completed for %s story-arc issues." % (module, len(manual_arclist)))
            return run.finish("stop")
        elif len(manual_arclist) > 0:
            logger.info("%s Manual post-processing completed for %s story-arc issues." % (module, len(manual_arclist)))
        i = 0

        for ml in manual_list:
            i += 1
            comicid = ml["ComicID"]
            issueid = ml["IssueID"]
            issuenumOG = ml["IssueNumber"]
            deps.settle(ml["ComicLocation"])

            dupthis = downloads_service.duplicate_filecheck(
                ml["ComicLocation"], ComicID=comicid, IssueID=issueid, came_along=_came_along(run, issueid)
            )
            if dupthis["action"] == "dupe_src" or dupthis["action"] == "dupe_file":
                if runtime.current().config.DDUMP and not all(
                    [runtime.current().config.DUPLICATE_DUMP is None, runtime.current().config.DUPLICATE_DUMP == ""]
                ):
                    dupchkit = _move_duplicate(deps, dupthis)
                    if not dupchkit:
                        logger.warn("Unable to move duplicate file - skipping post-processing of this file.")
                        continue

            if any([dupthis["action"] == "write", dupthis["action"] == "dupe_src"]):
                stat = " [%s/%s]" % (i, len(manual_list))
                _process_library_issue(run, deps, comicid, issueid, issuenumOG, ml, stat)
                dupthis = None

        if run.failed_files == 0:
            logger.info("%s Manual post-processing completed for %s issues." % (module, i))
        else:
            logger.info(
                "%s Manual post-processing completed for %s issues [FAILED: %s]" % (module, i, run.failed_files)
            )
        return run.finish("stop")

    else:
        comicid = issuenzb["ComicID"]
        issuenumOG = issuenzb["Issue_Number"]
        dupthis = downloads_service.duplicate_filecheck(run.nzb_folder, ComicID=comicid, IssueID=issueid)
        if dupthis["action"] == "dupe_src" or dupthis["action"] == "dupe_file":
            if runtime.current().config.DUPLICATE_DUMP:
                if runtime.current().config.DDUMP and not all(
                    [runtime.current().config.DUPLICATE_DUMP is None, runtime.current().config.DUPLICATE_DUMP == ""]
                ):
                    dupchkit = _move_duplicate(deps, dupthis)
                    if not dupchkit:
                        logger.warn("Unable to move duplicate file - skipping post-processing of this file.")
                        return run.finish("stop", issueid=issueid, comicid=comicid)

        if dupthis["action"] == "write" or dupthis["action"] == "dupe_src":
            if manual_list is None:
                return _process_library_issue(run, deps, comicid, issueid, issuenumOG)
            else:
                logger.info("Post-processing issue is found in more than one destination - let us do this!")
                return _process_library_issue(run, deps, comicid, issueid, issuenumOG, manual_list)
        else:
            return run.finish("stop", issueid=issueid, comicid=comicid)


def _came_along(run, issueid):
    """Whether a download that was made for something else brought this issue too."""
    return run.nzb_name != "Manual Run" and str(run.context.issue_id) != str(issueid)


def _move_duplicate(deps, dupeinfo):

    path_to_move = dupeinfo["to_dupe"]
    file_to_move = os.path.split(path_to_move)[1]

    if dupeinfo["action"] == "dupe_src" and runtime.current().config.FILE_OPTS == "move":
        logger.info(
            "[DUPLICATE-CLEANUP] New File will be post-processed. Moving duplicate [%s] to Duplicate Dump Folder for manual intervention."
            % path_to_move
        )
    else:
        if runtime.current().config.FILE_OPTS == "move":
            logger.info(
                "[DUPLICATE-CLEANUP][MOVE-MODE] New File will not be post-processed. Moving duplicate [%s] to Duplicate Dump Folder for manual intervention."
                % path_to_move
            )
        else:
            logger.info(
                "[DUPLICATE-CLEANUP][COPY-MODE] NEW File will not be post-processed. Retaining file in original location [%s]"
                % path_to_move
            )
            return True

    if runtime.current().config.FILE_OPTS == "move":
        deps.validate_directory(runtime.current().config.DUPLICATE_DUMP, True, module="[DUPLICATE-CLEANUP]")

        if runtime.current().config.DUPLICATE_DATED_FOLDERS is True:
            todaydate = datetime.datetime.now().strftime("%Y-%m-%d")
            dump_folder = os.path.join(runtime.current().config.DUPLICATE_DUMP, todaydate)
            deps.validate_directory(dump_folder, True, module="[DUPLICATE-DATED CLEANUP]")
        else:
            dump_folder = runtime.current().config.DUPLICATE_DUMP

        # All library files of an issue can have the same name, and each one is kept.
        stem, ext = os.path.splitext(file_to_move)
        number = 2
        while os.path.lexists(os.path.join(dump_folder, file_to_move)):
            file_to_move = "%s (%d)%s" % (stem, number, ext)
            number += 1

        try:
            shutil.move(path_to_move, os.path.join(dump_folder, file_to_move))
        except (OSError, IOError):
            logger.warn(
                "[DUPLICATE-CLEANUP] Failed to move %s ... to ... %s"
                % (path_to_move, os.path.join(dump_folder, file_to_move))
            )
            return False

        logger.warn(
            "[DUPLICATE-CLEANUP] Successfully moved %s ... to ... %s"
            % (path_to_move, os.path.join(dump_folder, file_to_move))
        )
        return True
