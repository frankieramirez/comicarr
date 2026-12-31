# Post-processing migration map

This map records how `comicarr.postprocessor.PostProcessor` was strangled one
restart-safe stage at a time. All eight stages have landed: the class is
gone, and `comicarr.app.downloads.postprocessing` is the only entry point.

## Entry points and callers

| Entry point | First-party callers | Observable result |
|---|---|---|
| `postprocessing.run` / `recover` | download queue, API, folder monitor, restart recovery | `PostProcessResult`: status, outcome, fail reason |
| `postprocess_pipeline.process_download` | `postprocessing._run_processor` | library file, issue state, notifications, cleanup |
| `postprocessor.match_folder` | `process_download` (passed in by the facade) | typed `FolderMatches`; no side effects |
| `process_comic_issue` / `process_manga_download` | `process_download` and focused tests | one issue processed, or a manga download's chapters |
| Folder monitor | `app/downloads/folder_monitor.FolderCheck` | each monitored folder sent to `postprocessing.run` as a manual run; a finished grab that this leaves behind follows as its known issue (`app/downloads/left_behind.py`) |

Until stage 8 the table read `PostProcessor.Process()`, `Process_next()` and
`_process_manga()`; the contract below is what those methods kept.

## Inputs, outputs, and collaborators

- Inputs: download name/path, optional issue/comic identity, manual/API/DDL
  mode, queue, and an optional canonical recovery-journal release key.
- Outputs: historical status strings/dicts, queue messages, logs, notifications,
  and mutated instance fields used by later facade stages.
- Filesystem: archive inspection, metadata staging, rename, copy/move, duplicate
  handling, permissions, source/cache cleanup, and optional story-arc copies.
- Persistence: comics, issues, annuals, story arcs, snatched/nzblog rows, weekly
  and one-off history, plus the durable pipeline journal.
- External collaborators: downloader cleanup, metadata tools, pre/post scripts,
  image lookup, notifications, weekly/read-list projection, and runtime locks.
- Mutable runtime state: configuration, API lock, cache/program directories,
  current week/year, and user-visible global messages.

## Failure and recovery contract

The durable journal brackets irreversible work as
`post_processing -> moved -> post_processed`. A primary download must reuse the
canonical release key claimed by the queue consumer. A secondary story-arc copy
must derive its own arc-scoped key. Additive pre-commit journal failures are
logged and do not abort processing; the terminal transition joins the
`nzblog` deletion transaction and must propagate so both changes roll back.
Duplicate or regressing journal writes are monotonic no-ops. Manual processing
may clean the selected file in move mode but must not delete the selected root.

The durable journal/database facts are the recovery source of truth. Cleanup
and notification happen only after durable move/status work; retries detect
completed journal stages rather than repeating irreversible file work.

## Characterization evidence

- `test_pp_idempotency_guard.py`: atomic claim, retry, duplicate, manual, and
  canonical-key threading.
- `test_pp_complete_ordering.py`: move/cleanup ordering and transactional
  journal completion.
- `test_journal_pp_seam.py`: lifecycle, failure, story-arc, one-off, and manga
  paths.
- `test_manga_postprocessor.py`: manga filename, destination, and failure
  behavior.
- `test_placement.py`: the four file-operation modes against the four
  on-existing policies, plus the cross-filesystem and symlink fallbacks.
- `test_pp_placement_sites.py`: what each post-processor site hands the
  placement stage, and what it does when placement fails.
- `test_storyarc_placement.py`: the story-arc directory placement, which had
  no coverage of any kind before the stage existed.

## Extraction sequence

1. Journal transition stage with explicit context and an injectable journal
   adapter; `_journal_release_key()` and `_journal_pp()` remain facade methods.
2. Downloader input-resolution stage with explicit SAB/NZBGet configuration
   and an injectable path probe; `Process()` retains the historical queue-stop
   facade for missing SAB paths.
3. Filesystem operation/result stage, preserving the journal bracket and
   retry rule. **Landed as `comicarr/app/common/placement.py`, not as part of
   `app/downloads/postprocess_pipeline.py`.** Manual import finalization
   (`app/imports/finalization.py`) and story arcs (`app/storyarcs/service.py`)
   both place files, and neither may depend on the downloads package to do it,
   so the stage lives in `app/common/`. An architecture test
   (`tests/unit/test_placement_bracket_boundary.py`) asserts that
   `placement.py` imports nothing from `app/downloads/`, and that the stage is
   journal-blind: the caller owns the `post_processing`/`moved` bracket, which
   is why the bracket and retry rule are preserved by the callers rather than
   by the stage.
4. Database reconciliation stage using downloads/series query boundaries.
   **Landed as `PostProcessReconcileStage` in
   `app/downloads/postprocess_pipeline.py`.** It takes a
   `PostProcessPlacedItem` (series, issue, kind: issue, annual or manga, and
   the placed path) and writes through `app/series/queries.py` and
   `app/downloads/queries.py`. For comics and annuals it still runs
   `folder_rescan.totals` and `snatch_record.foundsearch`, which the facade passes in so the
   stage imports no legacy module. The facade calls it where the
   inline writes sat, so its position against the journal is unchanged. The
   inherited `snatched` writes do not converge on their own (a NULL `Provider`
   never conflicts), so the stage skips an item whose row already records the
   placed file; a re-run after a restart writes nothing.
5. Cleanup and notification stages after durable completion.
   **Landed as `PostProcessCleanupStage` and `PostProcessNotifyStage` in
   `app/downloads/postprocess_pipeline.py`.** Cleanup takes a
   `PostProcessCleanupContext` and removes download files and folders only
   when `FILE_OPTS` is `move`, keeps the `mega` DDL folder, and empties the
   metadata cache folder only when tagging made one and it is a tagger
   folder (`comicarr_*`, or `mylar_*`) directly inside `CACHE_DIR`. A cleanup failure is
   narrated and logged, never raised, so it cannot touch the journal or the
   library. The facade still calls it where `tidyup` ran, after `moved`, so
   its order against the journal is unchanged. Notification goes through
   `app/notifications/service.py` and replaces `sendnotify`. It sends only
   when the caller's own `complete()` call wrote `post_processed`, so a
   re-run after a restart sends nothing. The cover reader is passed in by the
   facade, so the stage imports no legacy module.

Each stage must retain focused success, expected-failure, and
side-effect/idempotency coverage before the next extraction begins.

## End state

Decided on the [Foundations map](https://github.com/frankieramirez/comicarr/issues/1189).
"Retiring the facade" means all of the following are true:

- No class named `PostProcessor` exists, and `comicarr/process.py` is deleted.
- `comicarr.app.downloads.postprocessing` is the only entry point. Its `run`
  and `recover` return `PostProcessResult`; the queue messages with
  `mode: stop | fail | outside` are gone.
- The success, failed-download and "outside" retry loop that `process.py` runs
  today lives in `app/downloads/postprocessing.py`.
- What remains at the root is one module-level function in
  `comicarr/app/downloads/postprocess_match.py` (formerly `comicarr/postprocessor.py`) that matches the files in a folder and returns
  typed matches. A match is one of two kinds: a library issue, or an arc-only
  match for a file that belongs to a watched story arc and to no watched
  series. The pipeline places arc-only matches in the arc folder under an
  arc-scoped journal key, which keeps the deprecated `storyarc-folder-match`
  behavior working. The function moves no files, writes no rows and sends
  nothing. It is a Foundations legacy module with
  `app/downloads/postprocessing.py` as its only seam (ADR-0005).

The folder matcher stays at the root on purpose. It is about 2,900 lines of
inherited matching rules, and moving it under `comicarr/app/` would mean either
rewriting it or weakening the modern lint lane. Neither is worth doing before
1.0.

All eight stages have landed:

4. Database reconciliation stage (landed, see above).
5. Cleanup and notification stages (landed, see above).
6. Per-item processing (landed). `process_comic_issue` and
   `process_manga_download` in `app/downloads/postprocess_pipeline.py` take
   one match plus a `PostProcessRun` (the request's journal context, log and
   queue messages) and a `PostProcessItemDeps` of legacy collaborators the
   facade passes in. `Process_next` and `_process_manga` only delegate.
   A library issue in a watched arc gets its arc copy through
   `copy_issue_to_arc`, under its own arc-scoped key. That key is claimed
   (`post_processing`, with the library file and arc membership in its
   payload) after the library `moved` and before the library completes, so a
   restart in between leaves the copy owed. `recover` finishes an owed copy
   from the payload alone: at `post_processing` it copies from the library
   file, at `moved` it only records `arc_destination`. The download is never
   re-processed for it.
   The library copy itself is claimed with its `library_file` and
   `library_size` just before the move. When a restart cut the run off after
   the move, `recover` records that file for its issue (`record_placed_file`):
   the download is gone, and a rescan may not read the issue from its name.
7. Orchestration (landed). `comicarr/process.py` is deleted. The retry loop
   is `_post_process` in `app/downloads/postprocessing.py`: the folder is
   processed, a failed download goes to `FailedProcessor` unchanged, and a
   download outside its folder is processed again as a manual run.
   `FailedProcessor` is reached through `run_failed_processor` and
   `terminalize_unhandled_failed_download` in `app/downloads/service.py`,
   which already held that crossing. `PostProcessResult` now carries
   `outcome` (`completed`, `failed`, `deferred` or `nothing`) and
   `fail_reason` next to `status`, which keeps its old values so the 409,
   queue-retry and monitor-deferral contracts are unchanged.
8. Folder matching (landed). The class is deleted. The body of `Process()`
   is `match_folder` in `comicarr/app/downloads/postprocess_match.py`: it returns
   `FolderMatches`, whose `library` holds `LibraryIssueMatch` and whose
   `arc_only` holds `ArcOnlyMatch`, plus the downloads identified from what
   was snatched and how the rules ended the request. It moves no files,
   writes no rows and sends nothing. Its two old side effects, stripping a
   forced `[__issueid__]` tag and refreshing a series with incomplete dates,
   are the `rename` and `refresh_series` callables its caller passes. The tag
   is a direct download's grabbed issue. It no longer wins over a name that
   plainly shows another comic (`tag_contradiction`): such a download goes to
   Needs you, and Import there files it anyway (`trust_tag`). Other downloads
   have no tag. There Import files the one file the operator named
   (`file_chosen`), and gives it the issue's name. What the library's file of
   an issue means for a new one is decided by `duplicate_filecheck` with
   `app/downloads/library_file.py`, and `_replaceable` picks a name that loses
   no other file. The
   pipeline does the rest in `process_download`, in the old order: arc-only
   files are placed first (`place_arc_only_matches`), then each snatched
   download (`process_snatched_match`), then the library matches
   (`dispatch_library_matches`). There is no queue any more:
   `process_download` returns the `mode` entries the run posted, and
   `_run_processor` is the only reader. `FolderCheck` lives in
   `app/downloads/folder_monitor.py` and calls `postprocessing.run`.
   Characterization tests in `tests/unit/test_folder_matcher.py` were
   recorded against the old `Process()` first and still pass.

The deprecated story-arc paths (`storyarc-oneoff`, `storyarc-folder-match`, see
the [Foundations plan](foundations-plan.md#4-story-arc-file-handling)) travel
inside the folder matcher and the one-off branch unchanged.

An architecture test proves the end state: it fails if `comicarr.postprocessor`
defines `PostProcessor`, if `comicarr/process.py` exists, or if anything under
`comicarr/` other than `app/downloads/postprocessing.py` imports
`comicarr.postprocessor`.

