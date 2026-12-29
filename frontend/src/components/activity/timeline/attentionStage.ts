import { ph, plural, t } from "@lingui/core/macro";
/**
 * Stage display for needs-attention groups.
 *
 * `failed` and `manual_review` are the same band with a different obligation:
 * one went wrong, the other is waiting on a decision. Colour carries that so
 * the operator can tell them apart without opening triage — the same band, not
 * a second one (#526).
 */

import type { Tone } from "@/lib/tone";
import type { BandBatchResult, BandBatchResultRow } from "@/hooks/useActivity";
import type { BandAction } from "./types";

export function stageTone(stage: string): Tone {
  if (stage === "failed") return "error";
  if (stage === "manual_review") return "paused";
  return "muted";
}

export function stageLabel(stage: string): string {
  if (stage === "failed") return t`failed`;
  if (stage === "manual_review") return t`review`;
  return t`mixed`;
}

export function stageDescription(stage: string): string {
  if (stage === "failed") return t`Comicarr couldn't finish this.`;
  if (stage === "manual_review") return t`Waiting on your decision.`;
  return t`Members are at different stages — select the rows you mean.`;
}

const ACTION_LABELS = (): Record<BandAction, string> => ({
  retry: t`Retry`,
  search_again: t`Search again`,
  import: t`Import`,
  stop_wanting: t`Stop wanting`,
});

export function actionLabel(action: BandAction): string {
  return ACTION_LABELS()[action] ?? action;
}

/**
 * Consequence sentence for stop-wanting. Shared by the single-row path and the
 * multi-member confirmation so the two can never describe the same act
 * differently (#525).
 */
export function stopWantingConsequence(count: number, seriesLabel?: string) {
  if (seriesLabel) {
    return plural(count, {
      one: `This issue in ${seriesLabel} will be marked ignored in your library, leave Needs attention, and will not be searched again until you want it back.`,
      other: `These # issues in ${seriesLabel} will be marked ignored in your library, leave Needs attention, and will not be searched again until you want them back.`,
    });
  }
  return plural(count, {
    one: "This issue will be marked ignored in your library, leave Needs attention, and will not be searched again until you want it back.",
    other:
      "These # issues will be marked ignored in your library, leave Needs attention, and will not be searched again until you want them back.",
  });
}

/** A toast that lists reasons stays up long enough to read them. */
export const BATCH_REASONS_TOAST_MS = 15_000;

/**
 * Why one row could not be resolved, in the operator's language. The server
 * sends a stable `problem` code; its English `error` text is the fallback for
 * a code this build does not know.
 */
export function resolutionProblemText(
  row: Pick<BandBatchResultRow, "problem" | "error">,
): string {
  switch (row.problem) {
    case "missing_import_source":
      return t`No download folder is recorded. Use Import manually to choose the files.`;
    case "invalid_import_source":
      return t`The download folder is gone or outside your download folders. Search again, or use Import manually to choose another folder.`;
    case "import_failed":
      return t`The import could not be queued.`;
    case "search_blocked":
      return t`Searching is blocked right now. Check Activity → Health for the cause.`;
    case "search_failed":
      return t`The search could not be started.`;
    case "missing_issue":
    case "issue_not_found":
      return t`The issue is no longer in your library.`;
    case "row_not_found":
    case "not_in_attention":
    case "already_resolved":
      return t`Already handled. Refresh to update the list.`;
    case "action_not_allowed":
      return t`This action does not apply to this problem.`;
    default:
      return row.error?.trim() || t`Comicarr did not say why.`;
  }
}

/**
 * One line per distinct reason among the failed rows, most common first:
 * "4 issues: The download folder is gone…".
 */
export function batchFailureLines(rows: BandBatchResultRow[]): string[] {
  const counts = new Map<string, number>();
  for (const row of rows) {
    if (row.ok) continue;
    const reason = resolutionProblemText(row);
    counts.set(reason, (counts.get(reason) ?? 0) + 1);
  }
  return [...counts.entries()]
    .sort((a, b) => b[1] - a[1])
    .map(([reason, count]) =>
      plural(count, {
        one: `# issue: ${reason}`,
        other: `# issues: ${reason}`,
      }),
    );
}

/** Headline for a batch in which every row failed. */
export function batchFailureTitle(action: BandAction, failed: number): string {
  const verb = actionLabel(action);
  return plural(failed, {
    one: `“${verb}” did not work for # issue.`,
    other: `“${verb}” did not work for # issues.`,
  });
}

/** Headline for a run that ended before every row was sent. */
export function batchInterruptedTitle(action: BandAction): string {
  return t`“${ph({ verb: actionLabel(action) })}” stopped before the end.`;
}

/** What an interrupted run did and what is left, then why it stopped, if the user did not. */
export function batchInterruptedLines(
  result: BandBatchResult,
  left: number,
  reason: string | null,
): string[] {
  const done = result.succeeded;
  const total = result.processed + left;
  return [
    // "Up to": the request that got no answer may have been applied.
    t`${done} of ${total} issues done, up to ${left} left.`,
    ...batchFailureLines(result.results),
    ...(reason ? [reason] : []),
  ];
}
