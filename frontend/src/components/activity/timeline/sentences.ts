import { ph, plural, t } from "@lingui/core/macro";
/**
 * Client sentence templates + reason_code lexicon for the Activity timeline.
 *
 * Producers write data, never prose (Activity Center ADR §4). Unmapped reason
 * codes degrade to a generic phrase — never a snake_case token as the primary
 * line (#427).
 */

import type { AttentionGroup, RunCounts, Story, TimelineEvent } from "./types";

const REASON_LEXICON = (): Record<string, string> => ({
  downloader_unreachable: t`downloader unreachable`,
  no_acquisition_route: t`no complete acquisition route is ready`,
  provider_error: t`provider returned an error`,
  disk_full: t`not enough space on the destination volume`,
  checksum_mismatch: t`the downloaded file failed its integrity check`,
  unmatched_series: t`couldn't match the file to a series`,
  ambiguous_issue: t`more than one issue matches this file`,
  bad_archive: t`the archive wouldn't open`,
  missing_metadata: t`the file carries no usable metadata`,
  download_not_removed: t`it is in your library, but Comicarr may not delete the download, so that stays where it is`,
  path_conflict: t`a file already exists at the destination`,
  ignored_by_operator: t`you ignored this`,
  search_lock_held: t`another search was already running`,
  download_failed: t`the download failed`,
  import_failed: t`import failed`,
  refresh_failed: t`the refresh failed`,
  rescan_failed: t`the series folder couldn't be scanned`,
  comicvine_series_gone: t`Comic Vine no longer has this series`,
  comicvine_lists_none: t`Comic Vine lists no issues for this series any more, so yours stay as they were`,
  comicvine_lists_few: t`Comic Vine no longer lists most of your issues, so they stay as they were`,
  comicvine_other_series: t`Comic Vine now shows another series in its place, so this one is paused`,
  issue_not_found: t`the issue isn't in the library`,
  file_not_found: t`the comic file wasn't found`,
  metadata_write_failed: t`the metadata couldn't be written to the file`,
  rar_named_cbz: t`the file is a RAR archive named .cbz — rename it to .cbr to tag it`,
  untaggable_format: t`PDF and 7-Zip files can't hold tags`,
  no_pages: t`no pages were found in the file`,
  rar_not_unpacked: t`Comicarr found no working program to unpack RAR files`,
  comicvine_no_details: t`Comic Vine gave no details for this issue`,
  metatag_copy_failed: t`the tagged file couldn't be copied to the library`,
  cv_batch_limit: t`tagging this many issues would go over the Comic Vine batch limit`,
  nothing_to_search: t`no wanted issues to search for`,
  no_results: t`no results for any issue`,
  download_limit_reached: t`the download limit of this indexer is reached, so Comicarr tries again later`,
  cancelled_by_operator: t`it was stopped on request`,
  pack_reversed: t`the pack had no usable download link`,
  // Download failures. Same words as REASON_PHRASES and DISPLAY_REASON_PHRASES in
  // comicarr/app/attention/_policy.py; check_fail_reason_registry.py compares them.
  downloaded_invalid_artifact_command: t`downloaded file failed post-process checks`,
  invalid_recovered_postprocess_command: t`recovered download has a bad post-process command`,
  invalid_postprocess_command: t`post-process command is invalid`,
  postprocess_error: t`post-processing failed`,
  recovered_postprocess_error: t`recovered download failed post-processing`,
  ddl_artifact_state_persistence_error: t`could not save download state (direct download)`,
  torrent_artifact_state_persistence_error: t`could not save download state (torrent)`,
  nzb_artifact_state_persistence_error: t`could not save download state (NZB)`,
  sab_completed_file_not_found: t`completed download file was not found (path or storage mapping)`,
  sab_job_missing_from_client: t`SABnzbd no longer has this job (removed from queue or history)`,
  reserved_without_persisted_acceptance: t`download reserved but never fully accepted`,
  done_signal_without_library_placement: t`download finished but was never imported into the library`,
  route_acceptance_missing_identity: t`the downloader accepted it without identifying it`,
  submission_outcome_unknown: t`submission result unknown — check the downloader`,
  route_not_restart_safe: t`sent to a watch folder, where Comicarr can't follow it`,
  download_failed_no_auto_handling: t`the download failed`,
  download_failed_several_releases: t`three releases of this issue failed to download`,
  download_failed_no_other_release: t`the download failed and no other release has turned up yet`,
  submission_rejected: t`the downloader rejected the submission`,
  recovery_attempts_exhausted: t`post-processing could not finish after several tries`,
  ddl_interrupted_repeatedly: t`Comicarr stopped several times during this direct download`,
  no_matching_issue: t`no issue in the library matches the downloaded file`,
  download_unreadable: t`the downloaded file is damaged or not a comic archive`,
  torrent_monitor_item_rejected: t`torrent monitor hit an unexpected error on this download`,
  nzb_monitor_item_rejected: t`NZB monitor hit an unexpected error on this download`,
  torrent_monitor_unreachable: t`torrent client was unreachable while the download was still in progress`,
  torrent_autosnatch_script_error: t`the auto-snatch script failed while retrieving a completed torrent`,
  torrent_error: t`the torrent client reports an error for this torrent`,
  torrent_no_progress: t`the torrent stopped moving, maybe because nobody shares it any more`,
  torrent_queue_stands_still: t`the torrent waits in the client's queue, and nothing before it moves`,
  torrent_removed: t`the torrent client no longer has this torrent, and it was never imported`,
  torrent_copy_failed: t`Comicarr couldn't copy the finished torrent, so it left its files alone`,
  // Only Needs you shows this one: a rejection on a row with no release name.
  untraceable_record: t`no release name was saved for this download, so there is nothing to import`,
  // Download failures Comicarr handles itself, so they never reach Needs you.
  download_gone: t`the downloader no longer has this download`,
  download_failed_researching: t`the download failed, so Comicarr is searching for another copy`,
  download_failed_next_release: t`the download failed, so Comicarr is searching for another copy`,
  ddl_download_or_artifact_validation_failed: t`the direct download failed or its file didn't pass the checks`,
  "ddl-worker-rejected": t`the direct download hit an unexpected error`,
  ddl_stalled: t`the direct download stalled`,
  torrent_hash_not_in_client: t`the torrent client no longer has this torrent`,
  torrent_invalid_hash: t`the torrent's hash is invalid`,
  legacy_downloading_without_correlation: t`an older download can't be matched to its release`,
  ambiguous_ddl_acceptance_after_restart: t`a restart interrupted the direct download`,
  immutable_payload_conflict: t`new details for this download didn't match the saved ones`,
});

const unmappedReasonPhrase = () => t`something went wrong`;

/** `UNMAPPED_REASON_PHRASE` in comicarr/app/attention/_policy.py. */
const SERVER_UNMAPPED_PHRASE = "something went wrong";

/** A stored code can carry a cause after a colon: `postprocess_error:OSError`. */
function mappedReason(code: string): string | undefined {
  return new Map(Object.entries(REASON_LEXICON())).get(code.split(":", 1)[0]);
}

/**
 * Lexicon lookup. Unmapped codes return a generic phrase (not the raw token).
 */
export function reasonPhrase(code?: string | null): string | null {
  if (!code) return null;
  return mappedReason(code) ?? unmappedReasonPhrase();
}

/**
 * Why a Needs you group stopped, in the reader's language. The server's own
 * phrase is English; it only stands in for a code this build has no words for.
 */
export function attentionReason(
  group: Pick<AttentionGroup, "base_reason" | "reason_phrase">,
): string {
  const known = mappedReason(group.base_reason ?? "");
  if (known) return known;
  return group.reason_phrase === SERVER_UNMAPPED_PHRASE
    ? unmappedReasonPhrase()
    : group.reason_phrase;
}

/**
 * Secondary detail line: mapped phrase, plus raw token when unmapped. A mapped
 * code's cause leads the detail, so the line still names what failed.
 */
export function reasonDetailLine(
  code?: string | null,
  detail?: string | null,
): { phrase: string | null; rawCode: string | null; detail: string | null } {
  if (!code && !detail) {
    return { phrase: null, rawCode: null, detail: null };
  }
  if (!code) {
    return { phrase: null, rawCode: null, detail: detail ?? null };
  }
  const mapped = mappedReason(code);
  if (mapped) {
    const cause = code.split(":").slice(1).join(":");
    return {
      phrase: mapped,
      rawCode: null,
      detail: [cause, detail].filter(Boolean).join(" · ") || null,
    };
  }
  return {
    phrase: unmappedReasonPhrase(),
    rawCode: code,
    detail: detail ?? null,
  };
}

/**
 * Run counts: the envelope field when present, else the JSON producers put in
 * `reason_detail` for run rows.
 */
export function countsOf(event: TimelineEvent): RunCounts | null {
  if (event.counts) return event.counts;
  if (event.subject_type !== "run" || !event.reason_detail) return null;
  try {
    const parsed: unknown = JSON.parse(event.reason_detail);
    if (parsed && typeof parsed === "object" && "accepted" in parsed) {
      const c = parsed as Partial<RunCounts>;
      return {
        accepted: Number(c.accepted) || 0,
        grabbed: Number(c.grabbed) || 0,
        no_match: Number(c.no_match) || 0,
        failed: Number(c.failed) || 0,
      };
    }
  } catch {
    // Not JSON: an older row or a free-text detail.
  }
  return null;
}

/**
 * Run-scoped search sentences carry counts when present; a fruitless sweep
 * still says how many it looked at (#432 anti-silence).
 */
function runSentence(event: TimelineEvent): string {
  const c = countsOf(event);
  if (event.status === "started") {
    if (!c || c.accepted === 0) return t`Nothing to search`;
    return plural(c.accepted, {
      one: "Searching # wanted issue",
      other: "Searching # wanted issues",
    });
  }
  if (event.status === "succeeded") {
    if (!c) return t`Search finished`;
    const parts: string[] = [];
    if (c.grabbed > 0) parts.push(t`grabbed ${ph({ count: c.grabbed })}`);
    if (c.no_match > 0)
      parts.push(t`no results for ${ph({ count: c.no_match })}`);
    if (c.failed > 0) parts.push(t`${ph({ count: c.failed })} failed`);
    if (parts.length === 0) {
      return plural(c.accepted, {
        one: "Searched # wanted issue",
        other: "Searched # wanted issues",
      });
    }
    const details = parts.join(", ");
    return plural(c.accepted, {
      one: `Searched # wanted issue — ${details}`,
      other: `Searched # wanted issues — ${details}`,
    });
  }
  if (event.status === "blocked") return t`Search blocked`;
  if (event.status === "cancelled") return t`Search stopped`;
  if (event.status === "no_match") return t`Search found nothing`;
  if (event.status === "failed") return t`Couldn't finish search`;
  return t`Search finished`;
}

const ACTOR_LABELS = (): Record<string, string> => ({
  mcp: t`via MCP`,
});

/** "via MCP" when an agent asked for the change; null for Comicarr's own work. */
export function actorLabel(event: TimelineEvent): string | null {
  if (!event.actor) return null;
  const actor = event.actor;
  return ACTOR_LABELS()[actor] ?? t`via ${actor}`;
}

/** An operator-requested status change; `reason_detail` carries the new status. */
function statusChangeSentence(event: TimelineEvent): string {
  const label = event.subject_label;
  const status = event.reason_detail;
  if (event.subject_type === "series") {
    if (status === "Paused") return t`Paused ${label}`;
    if (status === "Active") return t`Resumed ${label}`;
  } else {
    if (status === "Wanted") return t`Marked ${label} wanted`;
    if (status === "Skipped") return t`Marked ${label} skipped`;
  }
  return status ? t`Set ${label} to ${status}` : t`Changed ${label}`;
}

/**
 * Voice rule (#426): Comicarr is the implicit subject; failures read
 * "Couldn't ⟨verb⟩", never "⟨Noun⟩ failed".
 */
export function sentenceFor(event: TimelineEvent): string {
  const label = event.subject_label;

  if (event.subject_type === "run") return runSentence(event);
  if (event.activity === "status_change") return statusChangeSentence(event);

  switch (`${event.activity}.${event.status}`) {
    case "search.no_match":
      return t`No results for ${label}`;
    case "search.failed":
    case "search.blocked":
      return t`Couldn't search for ${label}`;
    case "search.needs_attention":
      return t`${label} needs attention`;
    case "search.cancelled":
      return t`Stopped searching for ${label}`;
    case "search.started":
      return t`Searching for ${label}`;
    case "search.succeeded":
      return t`Searched for ${label}`;

    case "grab.succeeded":
      return event.provider
        ? t`Grabbed ${label} from ${ph({ provider: event.provider })}`
        : t`Grabbed ${label}`;
    case "grab.failed":
      return t`Couldn't grab ${label}`;
    case "grab.blocked":
      return t`Couldn't send ${label} to the downloader`;
    case "grab.cancelled":
      return t`Stopped grabbing ${label}`;

    case "download.succeeded":
      return t`Downloaded ${label}`;
    case "download.failed":
      return t`Couldn't download ${label}`;
    case "download.cancelled":
      return t`Stopped downloading ${label}`;

    case "import.started":
      return t`Importing ${label}`;
    case "import.succeeded":
      return t`Imported ${label}`;
    case "import.failed":
      return t`Couldn't import ${label}`;
    case "import.needs_attention":
      return t`Stopped on ${label} — needs your decision`;
    case "import.cancelled":
      return t`Stopped importing ${label}`;

    case "tag.started":
      return t`Tagging ${label}`;
    case "tag.succeeded":
      return t`Tagged ${label}`;
    case "tag.failed":
      return t`Couldn't tag ${label}`;
    case "tag.needs_attention":
      return t`Tagging stopped on ${label} — needs your decision`;

    case "refresh.succeeded":
      return event.counts?.accepted
        ? plural(event.counts.accepted, {
            one: `Refreshed ${label} — # new issue`,
            other: `Refreshed ${label} — # new issues`,
          })
        : t`Refreshed ${label}`;
    case "refresh.failed":
      return t`Couldn't refresh ${label}`;
    case "refresh.started":
      return t`Refreshing ${label}`;

    case "add.succeeded": {
      const added = event.counts?.accepted;
      if (event.subject_type === "arc") {
        return added == null
          ? t`Added story arc ${label}`
          : plural(added, {
              one: `Added story arc ${label} — # issue`,
              other: `Added story arc ${label} — # issues`,
            });
      }
      return added == null
        ? t`Added ${label}`
        : plural(added, {
            one: `Added ${label} — # issue`,
            other: `Added ${label} — # issues`,
          });
    }
    case "add.failed":
      return t`Couldn't add ${label}`;
    case "add.started":
      return t`Adding ${label}`;

    default:
      return t`${label} — ${ph({ activity: event.activity })} ${ph({ status: event.status })}`;
  }
}

/**
 * Header while open uses the furthest advance sentence; once closed, the
 * closer's own sentence (Activity Center ADR §5). Live journal stage is out
 * of scope for this ticket (status indicator owns derived open-work).
 */
export function storyHeadline(story: Story): string {
  if (story.closer) return sentenceFor(story.closer);
  const last = story.events[story.events.length - 1];
  return last ? sentenceFor(last) : story.subject_label;
}

/** Determinate per-run progress when counts are present; never a percentage. */
export function runProgress(story: Story): string | null {
  if (story.closer || story.subject_type !== "run") return null;
  const counts = story.events[0]?.counts;
  if (!counts || counts.resolved == null) return null;
  return t`${ph({ resolved: counts.resolved })} of ${ph({ total: counts.accepted })} resolved`;
}
