import { useSyncExternalStore } from "react";
import { apiGetWithTimeout } from "@/lib/api";
import type { TimelineEvent } from "@/components/activity/timeline/types";

/**
 * The series this tab added from the Search page, by the search result's ID.
 *
 * Kept outside the page: a result list can re-sort, change page or go away
 * while the server still works through its queue of adds.
 */
export interface SeriesAdd {
  name: string;
  /** Which click on Add this is: an answer to an earlier one doesn't count. */
  attempt: number;
  /** The series' ID in the library. A Metron result gets it with the answer. */
  libraryId: string;
  /** The server answered the request: it queued the add. */
  isQueued?: boolean;
  /**
   * `failed` offers Add again, also when the server left a row behind. So does
   * `unknown`, for an add the server knows nothing of, until a report says more.
   */
  state: "adding" | "added" | "failed" | "unknown";
  /** Its page has something to show, the rest is on its way. */
  hasPage?: boolean;
  /** When it was `added`, or last looked up since. */
  seenAt?: number;
}

/** How long an added series counts as being in the library without a look. */
export const SEEN_MS = 60_000;

/** The server's answer about the last add of a series. */
type AddStatus =
  | { status: "adding" | "added" | "missing" }
  | { status: "failed"; event: TimelineEvent };

const STATUS_TIMEOUT_MS = 30_000;

let adds: ReadonlyMap<string, SeriesAdd> = new Map();
const listeners = new Set<() => void>();
/** The newest report about each series, and whether the user knows it failed. */
const reports = new Map<string, { event: TimelineEvent; isTold: boolean }>();
let lastAttempt = 0;
/** Whether the user did something else while an add ran, since the page opened. */
let hasMovedOn = false;

function update(change: (next: Map<string, SeriesAdd>) => void) {
  const next = new Map(adds);
  change(next);
  adds = next;
  listeners.forEach((listener) => listener());
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function useSeriesAdd(resultId: string): SeriesAdd | undefined {
  return useSyncExternalStore(subscribe, () => adds.get(resultId));
}

/** Returns the attempt, for `acceptSeriesAdd` or `refuseSeriesAdd`. */
export function startSeriesAdd(resultId: string, name: string) {
  const attempt = ++lastAttempt;
  update((next) =>
    next.set(resultId, {
      name,
      attempt,
      libraryId: resultId,
      state: "adding",
    }),
  );
  return attempt;
}

function findAttempt(resultId: string, attempt: number) {
  const add = adds.get(resultId);
  return add?.attempt === attempt ? add : undefined;
}

/**
 * The server queued the add under `libraryId`. Returns the add as it is now, and
 * whether it is news that it failed.
 */
export async function acceptSeriesAdd(
  resultId: string,
  attempt: number,
  libraryId: string,
) {
  const add = findAttempt(resultId, attempt);
  if (!add) return undefined;
  update((next) => next.set(resultId, { ...add, libraryId, isQueued: true }));
  // Reports about a Metron result could not be told as such until now.
  const isNews = libraryId !== resultId && !!(await checkSeriesAdd(resultId));
  const accepted = findAttempt(resultId, attempt);
  return accepted && { ...accepted, isNews };
}

/**
 * The server refused the add. Returns whether that is news: not after a report
 * of its failure, nor when a later one runs already.
 */
export function refuseSeriesAdd(resultId: string, attempt: number) {
  const add = findAttempt(resultId, attempt);
  if (!add) return !adds.has(resultId);
  update((next) => next.set(resultId, { ...add, state: "failed" }));
  return add.state !== "failed";
}

/** The user goes on with the results: from now on adds leave the page open. */
export function moveOn() {
  hasMovedOn = true;
}

export function mayOpenSeries() {
  return !hasMovedOn;
}

/**
 * The Search page opens: the next add may open its series again. After a failure
 * the search shows what the server says.
 */
export function startSearchVisit() {
  hasMovedOn = false;
  update((next) => {
    for (const [resultId, add] of next) {
      if (add.state === "failed") next.delete(resultId);
    }
  });
}

/** Forget everything (tests). */
export function clearSeriesAdds() {
  hasMovedOn = false;
  reports.clear();
  update((next) => next.clear());
}

/** The user was told of the newest failure of this series as of other trouble. */
export function noteToldFailure(comicid: string) {
  const report = reports.get(comicid);
  if (report) report.isTold = true;
}

/** For the functions with `until`, read before the request is sent. */
export function getLastAttempt() {
  return lastAttempt;
}

/**
 * Forget the adds of series that were deleted from the library, but none that
 * was started after `until`: the series was added again meanwhile.
 */
export function forgetSeriesAdds(libraryIds: string[], until = lastAttempt) {
  update((next) => {
    for (const [resultId, add] of next) {
      if (add.attempt > until) continue;
      if (libraryIds.includes(add.libraryId)) next.delete(resultId);
    }
  });
}

/** Ask the server. `undefined`: it did not answer. */
async function readStatus(libraryId: string) {
  try {
    return await apiGetWithTimeout<AddStatus>(
      `/api/series/${encodeURIComponent(libraryId)}/add-status`,
      STATUS_TIMEOUT_MS,
    );
  } catch {
    return undefined;
  }
}

/**
 * A search answered at `answeredAt` that these results are not in the library.
 * The answer can be older than an add, and it doesn't know a Metron result by
 * its library ID. So look the added ones up, each once a minute at most, and
 * forget those that were deleted elsewhere.
 */
export async function forgetMissingAdds(
  resultIds: string[],
  answeredAt: number,
) {
  await Promise.all(
    resultIds.map(async (resultId) => {
      const add = adds.get(resultId);
      if (!add?.seenAt || answeredAt - add.seenAt < SEEN_MS) return;
      const seen = { ...add, seenAt: Date.now() };
      update((next) => next.set(resultId, seen));
      const answer = await readStatus(add.libraryId);
      if (answer?.status === "missing" && adds.get(resultId) === seen) {
        forgetSeriesAdds([add.libraryId], add.attempt);
      }
    }),
  );
}

/** Whether no newer report about the series came before. */
function noteReport(event: TimelineEvent) {
  const last = reports.get(event.subject_id)?.event;
  // Both, as a restored or emptied database counts from the start again.
  if (
    last &&
    Number(event.event_id) <= Number(last.event_id) &&
    event.created_at <= last.created_at
  ) {
    return false;
  }
  reports.set(event.subject_id, { event, isTold: false });
  return true;
}

/**
 * Apply a report about the add of a series. One read from the timeline can be
 * older than an attempt after `until`: that one waits for its live report.
 * Returns the add when it has just failed, to tell the user, and whether they
 * know of the failure then.
 */
export function settleSeriesAdd(
  event: TimelineEvent,
  until = lastAttempt,
): { failed?: SeriesAdd; isKnown: boolean } {
  for (const add of adds.values()) {
    if (add.libraryId === event.subject_id && add.attempt > until) {
      return { isKnown: event.status === "failed" };
    }
  }
  if (!noteReport(event)) return { isKnown: event.status === "failed" };
  let failed: SeriesAdd | undefined;
  update((next) => {
    for (const [resultId, add] of next) {
      if (add.libraryId !== event.subject_id) continue;
      if (event.status === "started") {
        // The server is on this add, and its page can be opened.
        if (add.state === "added") continue;
        next.set(resultId, { ...add, state: "adding", hasPage: true });
      } else if (event.status === "failed") {
        if (add.state !== "failed") failed = add;
        next.set(resultId, { ...add, state: "failed" });
      } else {
        next.set(resultId, {
          ...add,
          state: "added",
          seenAt: add.seenAt ?? Date.now(),
        });
      }
    }
  });
  if (failed) noteToldFailure(event.subject_id);
  return { failed, isKnown: !!failed };
}

/**
 * Ask the server what became of an add whose reports may have been missed.
 * Returns the add when it failed and the user doesn't know yet.
 */
async function checkSeriesAdd(resultId: string) {
  const current = adds.get(resultId);
  if (!current) return undefined;
  // A new object, so that an earlier request can tell that it is out of date.
  const asked = { ...current };
  update((next) => next.set(resultId, asked));
  const answer = await readStatus(asked.libraryId);
  const add = findAttempt(resultId, asked.attempt);
  // Its report came meanwhile, or it was added again.
  if (!add || add.state === "added" || add.state === "failed") return undefined;
  const status = answer?.status ?? "missing";
  // After a newer report or request, only an end counts.
  const isEnd = status === "added" || status === "failed";
  if (!isEnd && add !== asked) return undefined;
  update((next) =>
    next.set(resultId, {
      ...add,
      state: status === "missing" ? "unknown" : status,
      seenAt: status === "added" ? Date.now() : undefined,
    }),
  );
  if (answer?.status !== "failed") return undefined;
  noteReport(answer.event);
  if (reports.get(add.libraryId)?.isTold) return undefined;
  noteToldFailure(add.libraryId);
  return add;
}

/** Check all adds that may still run, after a time without a connection. */
export function checkSeriesAdds(onFailed: (add: SeriesAdd) => void) {
  for (const [resultId, add] of adds) {
    if (!add.isQueued || add.state === "added" || add.state === "failed") {
      continue;
    }
    void checkSeriesAdd(resultId).then((failed) => failed && onFailed(failed));
  }
}
