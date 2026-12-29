import { t } from "@lingui/core/macro";
/**
 * Client contract for the single `activity` SSE stream (Activity Center ADR §8).
 *
 * Pure composition — no React, no I/O, no query client. Everything decidable
 * from one payload lives here; `useServerEvents` owns only the socket, the
 * timers and the dispatch.
 *
 * The stream is never read as a list: a payload says *what to refetch* and
 * *whether to interrupt the operator*, never *what to render*.
 */

import { severityOf } from "@/components/activity/timeline/types";
import type { TimelineEvent } from "@/components/activity/timeline/types";
import { sentenceFor } from "@/components/activity/timeline/sentences";
import type { ComicAddedDetail } from "@/types/events";

/** Trailing window that collapses an event burst into one invalidation pass. */
export const ACTIVITY_COALESCE_MS = 250;

/** The library list is the largest payload, so a run of series events refetches it this often at most. */
export const LIBRARY_REFRESH_MS = 2_000;

/** Refetches a page has in hand for issue events, a second apart. It gets one back every `ISSUE_REFRESH_MS`. */
export const ISSUE_REFRESHES = 5;
export const ISSUE_REFRESH_GAP_MS = 1_000;
export const ISSUE_REFRESH_MS = 15_000;
/** The same for the library list, which a long run of imports would send over and over. */
export const LIBRARY_IMPORT_MS = 60_000;

/** The same for the activity surfaces and Wanted. Their answers are small, but a pack import tells several things a second. */
export const ACTIVITY_REFRESHES = 10;
export const ACTIVITY_REFRESH_MS = 3_000;

/** How often live events may refetch one thing: `burst` times, `gap` apart, and one more `every` so often. */
export interface RefreshPace {
  burst: number;
  gap: number;
  every: number;
}

export const LIBRARY_PACE: RefreshPace = {
  burst: 1,
  gap: 0,
  every: LIBRARY_REFRESH_MS,
};
export const ISSUE_PACE: RefreshPace = {
  burst: ISSUE_REFRESHES,
  gap: ISSUE_REFRESH_GAP_MS,
  every: ISSUE_REFRESH_MS,
};
/** The library list for imports. The counts beside it keep the pace of an issue page. */
export const IMPORTED_LIST_PACE: RefreshPace = {
  ...ISSUE_PACE,
  every: LIBRARY_IMPORT_MS,
};
export const ACTIVITY_PACE: RefreshPace = {
  burst: ACTIVITY_REFRESHES,
  gap: 0,
  every: ACTIVITY_REFRESH_MS,
};

/** Timeline rows read to work out what a tab missed while it had no stream. */
export const CATCH_UP_LIMIT = 100;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/**
 * Parse an `activity` frame into a narrative row, or null when the frame is
 * unusable. A row without stable identity cannot key anything, so it is
 * dropped rather than half-trusted.
 */
export function parseActivityEvent(
  raw: string | null | undefined,
): TimelineEvent | null {
  if (!raw) return null;
  let decoded: unknown;
  try {
    decoded = JSON.parse(raw);
  } catch {
    return null;
  }
  if (!isRecord(decoded)) return null;

  const {
    event_id,
    activity,
    status,
    subject_type,
    subject_id,
    subject_label,
  } = decoded;
  if (event_id === null || event_id === undefined) return null;
  if (typeof activity !== "string" || activity === "") return null;
  if (typeof status !== "string" || status === "") return null;
  if (typeof subject_type !== "string" || subject_type === "") return null;
  if (typeof subject_id !== "string" || subject_id === "") return null;
  if (typeof subject_label !== "string" || subject_label === "") return null;

  return decoded as unknown as TimelineEvent;
}

/**
 * Extra caches a narration stales beyond the activity surfaces — what the
 * retired `addbyid` / `storyarc_added` / generic `message` handlers used to
 * own, now keyed off the one event type instead of their own dead channels.
 *
 * Wanted is included for issue-scoped narration because its sticky annotation
 * is read from the same acquisition ledger the event just moved (ADR §2), and
 * its query has no poll of its own to fall back on.
 */
export function collateralKeys(event: TimelineEvent): string[][] {
  if (event.subject_type === "series") {
    // The page that opens now is the only one with news: the library waits for
    // the cover, and an <img> that failed once does not try again.
    if (event.activity === "add" && event.status === "started") {
      return [["series", event.subject_id]];
    }
    return [["series"], ["series", event.subject_id], ["wanted"]];
  }
  if (event.subject_type === "arc") {
    return [["storyArcs"]];
  }
  if (event.subject_type === "issue" || event.subject_type === "annual") {
    return [["wanted"]];
  }
  return [];
}

/**
 * Whether an issue's own status may have moved. A tag, a start and a finished
 * transfer leave it as it was, so no page has to read it again for them.
 */
export function movesIssue(event: TimelineEvent): boolean {
  if (event.subject_type !== "issue" && event.subject_type !== "annual") {
    return false;
  }
  if (event.activity === "tag" || event.status === "started") return false;
  return !(event.activity === "download" && event.status === "succeeded");
}

/** The pages and counts that show the issue whose status moved. */
export function issueKeys(event: TimelineEvent): string[][] {
  if (!movesIssue(event)) return [];
  // A manga volume is no issue, so it has no parent. Its id starts with the series'.
  const seriesId =
    event.parent_series_id ||
    /^(.+)-v[\d.]+$/.exec(event.subject_id)?.[1] ||
    null;
  const keys = seriesId
    ? [
        ["series", seriesId],
        ["issue-detail", seriesId, event.subject_id],
      ]
    : [];
  if (event.activity === "import" && event.status === "succeeded") {
    keys.push(["series"], ["dashboard", "library"]);
  }
  return keys;
}

/** Cached lists of issues from many series: refetched only when they list the one that moved. */
export const ISSUE_LIST_KEYS = [
  ["upcoming"],
  ["dashboard", "upcoming"],
  ["storyArcs"],
];

type IssueRow = { IssueID?: unknown; IssueArcID?: unknown };

/** Whether a cached answer of one of those lists has a row for this issue. */
export function listsIssue(data: unknown, issueId: string): boolean {
  const { issues, releases } = isRecord(data) ? data : {};
  const rows = [data, issues, releases].find(Array.isArray) as
    IssueRow[] | undefined;
  return (rows ?? []).some(
    (row) =>
      String(row.IssueID) === issueId || String(row.IssueArcID) === issueId,
  );
}

/** How often a page was refetched for live events, as the two times that decide on the next one. */
export interface RefreshBudget {
  last: number;
  /** When every refetch it spent will have come back. */
  full: number;
}

export const FULL_BUDGET: RefreshBudget = { last: -Infinity, full: -Infinity };

/** When the next refetch may run. */
export function nextRefresh(
  { last, full }: RefreshBudget,
  { burst, gap, every }: RefreshPace,
): number {
  return Math.max(last + gap, full - (burst - 1) * every);
}

export function spendRefresh(
  { full }: RefreshBudget,
  { burst, every }: RefreshPace,
  now: number,
): RefreshBudget {
  return {
    last: now,
    full: Math.min(Math.max(full, now) + every, now + burst * every),
  };
}

/**
 * Events recorded after `since`, oldest first. Not `complete` when the page
 * does not reach back to `since`, so more than these may have been missed.
 */
export function eventsSince(
  newestFirst: TimelineEvent[],
  since: TimelineEvent["event_id"] | null,
): { events: TimelineEvent[]; complete: boolean } {
  if (since === null) return { events: [], complete: false };
  const seen = newestFirst.findIndex((event) => event.event_id === since);
  const newer = seen === -1 ? newestFirst : newestFirst.slice(0, seen);
  return { events: [...newer].reverse(), complete: seen !== -1 };
}

/** The first of these events, oldest first, whose subject is still in trouble at the end of them. */
export function openTrouble(events: TimelineEvent[]): TimelineEvent | null {
  const last = new Map(
    events.map((event) => [`${event.subject_type}:${event.subject_id}`, event]),
  );
  return (
    [...last.values()].find(
      (event) => severityOf(event.status) === "action_required",
    ) ?? null
  );
}

const ADD_OUTCOMES: Partial<Record<string, ComicAddedDetail["status"]>> = {
  started: "started",
  succeeded: "success",
  failed: "failure",
};

/**
 * Detail for the `comic-added` window event the search cards await to settle
 * their add button. Non-series narration stays silent, and so does a `started`
 * with an actor: that one is written when the add is queued, before the series
 * has a page.
 */
export function comicAddedDetail(event: TimelineEvent): string | null {
  if (event.activity !== "add" || event.subject_type !== "series") return null;
  const status = ADD_OUTCOMES[event.status];
  if (!status || (status === "started" && event.actor)) return null;
  const detail: ComicAddedDetail = {
    comicid: event.subject_id,
    comicname: event.subject_label,
    status,
    message: sentenceFor(event),
  };
  return JSON.stringify(detail);
}

export interface TroubleToast {
  title: string;
  description: string;
}

/**
 * Enter-trouble session latch. Trouble interrupts the operator once on the way
 * in; while it stays open the timeline carries the rest.
 */
export interface TroubleLatch {
  latched: boolean;
  /**
   * When the latch closed. Attention counts observed at or before this instant
   * predate the trouble and cannot clear it — the count the client has cached
   * mid-burst is still the pre-trouble one, and treating it as proof of
   * resolution would let the very next event toast again.
   */
  since: number;
}

export const NO_TROUBLE: TroubleLatch = { latched: false, since: 0 };

/**
 * Fold one narration into the latch. `normal` severity never toasts — it is
 * timeline material — and a second `action_required` inside an open trouble
 * session is silent.
 */
export function latchOnEvent(
  latch: TroubleLatch,
  event: TimelineEvent,
  now: number,
): { latch: TroubleLatch; toast: TroubleToast | null } {
  if (severityOf(event.status) !== "action_required") {
    return { latch, toast: null };
  }
  if (latch.latched) {
    return { latch, toast: null };
  }
  return {
    latch: { latched: true, since: now },
    toast: { title: t`Needs attention`, description: sentenceFor(event) },
  };
}

/**
 * Fold an observed attention count into the latch. Open trouble the client can
 * already see arms it — a new failure is not news to an operator staring at
 * `⚠ 3 need attention`. A zero re-arms it, but only when that zero was
 * observed *after* the latch closed; `observedAt` is the query's
 * `dataUpdatedAt`, so a stale cache read cannot unlock it.
 *
 * An unknown count (status query still loading or failed) changes nothing —
 * silence is not evidence of resolution.
 */
export function latchOnAttention(
  latch: TroubleLatch,
  attention: number | undefined,
  observedAt: number,
): TroubleLatch {
  if (attention === undefined) return latch;
  if (attention > 0) {
    return latch.latched ? latch : { latched: true, since: observedAt };
  }
  if (!latch.latched || observedAt <= latch.since) return latch;
  return NO_TROUBLE;
}
