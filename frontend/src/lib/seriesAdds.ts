import { useSyncExternalStore } from "react";
import { ApiError, apiRequest } from "@/lib/api";
import type { ComicAddedDetail } from "@/types/events";
import type { SeriesDetail } from "@/types/entities";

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
  /**
   * Until the server answers the request: the reports that came meanwhile, by
   * library ID, as one of them may be for this add. The user knows of a `told`
   * failure already.
   */
  heard?: Record<string, "added" | "failed" | "told">;
  /** `failed` offers Add again, also when the server left a row behind. */
  state: "adding" | "added" | "failed";
  /** Its page has something to show, the rest is on its way. */
  hasPage?: boolean;
  /** Since when reports may be missing: a restart may have emptied the queue. */
  doubtfulSince?: number;
  /** `failed` without a report, so that Add is offered again. */
  isGuess?: boolean;
  /** When it was `added`, or last looked up since. */
  seenAt?: number;
}

/** How long a doubtful add counts as running. Most reports come much sooner. */
export const DOUBTFUL_ADD_MS = 600_000;

/** How long an added series counts as being in the library without a look. */
export const SEEN_MS = 60_000;

let adds: ReadonlyMap<string, SeriesAdd> = new Map();
const listeners = new Set<() => void>();
/** Library IDs of known failures: a retry finds the row of that attempt. */
const failedIds = new Set<string>();
/** Library IDs of failures a lookup found before their report came. */
const lookedUpIds = new Set<string>();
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
      heard: {},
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
 * whether the user was told already that it failed.
 */
export function acceptSeriesAdd(
  resultId: string,
  attempt: number,
  libraryId: string,
) {
  const add = findAttempt(resultId, attempt);
  if (!add) return undefined;
  const heard = add.heard?.[libraryId];
  const isTold = heard === "told";
  const state = isTold ? "failed" : (heard ?? add.state);
  const accepted: SeriesAdd = {
    name: add.name,
    attempt,
    libraryId,
    state,
    seenAt: state === "added" ? Date.now() : undefined,
  };
  update((next) => next.set(resultId, accepted));
  return { ...accepted, isTold };
}

/**
 * The server refused the add. Returns whether that is news: not after a report
 * of its failure, nor when a later one runs already.
 */
export function refuseSeriesAdd(resultId: string, attempt: number) {
  const add = findAttempt(resultId, attempt);
  if (!add) return !adds.has(resultId);
  update((next) =>
    next.set(resultId, { ...add, heard: undefined, state: "failed" }),
  );
  return add.state !== "failed";
}

/** The user goes on with the results: from now on adds leave the page open. */
export function moveOn() {
  hasMovedOn = true;
}

export function mayOpenSeries() {
  return !hasMovedOn;
}

/** The Search page opens: the next add may open its series again. */
export function startSearchVisit() {
  hasMovedOn = false;
  giveUpDoubtfulAdds();
}

/** Forget everything (tests). */
export function clearSeriesAdds() {
  hasMovedOn = false;
  failedIds.clear();
  lookedUpIds.clear();
  update((next) => next.clear());
}

/** The user was told of this failure as of any other trouble. */
export function noteToldFailure(comicid: string) {
  update((next) => {
    for (const [resultId, add] of next) {
      if (add.heard?.[comicid] !== "failed") continue;
      next.set(resultId, {
        ...add,
        heard: { ...add.heard, [comicid]: "told" },
      });
    }
  });
}

/** For `forgetSeriesAdds`, read before the deletion is asked for. */
export function getLastAttempt() {
  return lastAttempt;
}

/**
 * Forget the adds of series that were deleted from the library, but none that
 * was started after `until`: the series was added again meanwhile.
 */
export function forgetSeriesAdds(libraryIds: string[], until = lastAttempt) {
  for (const id of libraryIds) failedIds.delete(id);
  update((next) => {
    for (const [resultId, add] of next) {
      if (add.attempt > until) continue;
      if (libraryIds.includes(add.libraryId)) next.delete(resultId);
    }
  });
}

/** Look up a series. `null`: the server says that it is not in the library. */
async function readSeries(libraryId: string) {
  try {
    const { comic } = await apiRequest<SeriesDetail>(
      "GET",
      `/api/series/${libraryId}`,
    );
    return (Array.isArray(comic) ? comic[0] : comic) ?? null;
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return null;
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
      const series = await readSeries(add.libraryId);
      if (series === null && adds.get(resultId) === seen) {
        forgetSeriesAdds([add.libraryId], add.attempt);
      }
    }),
  );
}

/**
 * Forget reported failures, so that a later search shows what the server says.
 * A guess stays: its report may still come.
 */
export function forgetFailedAdds() {
  update((next) => {
    for (const [resultId, add] of next) {
      if (add.state === "failed" && !add.isGuess) next.delete(resultId);
    }
  });
}

/** Offer Add again for adds that have been doubtful for long. */
export function giveUpDoubtfulAdds() {
  update((next) => {
    for (const [resultId, add] of next) {
      if (add.state !== "adding" || !add.doubtfulSince) continue;
      if (Date.now() - add.doubtfulSince < DOUBTFUL_ADD_MS) continue;
      next.set(resultId, { ...add, state: "failed", isGuess: true });
    }
  });
}

/** The server is on this add, and its page can be opened. */
function markSeriesPage(comicid: string) {
  update((next) => {
    for (const [resultId, add] of next) {
      // A failure heard before is about an earlier attempt.
      const heard = add.heard && { ...add.heard };
      delete heard?.[comicid];
      if (add.libraryId !== comicid || add.state === "added") {
        if (heard) next.set(resultId, { ...add, heard });
        continue;
      }
      next.set(resultId, {
        ...add,
        heard,
        state: "adding",
        isGuess: undefined,
        doubtfulSince: undefined,
        hasPage: true,
      });
    }
  });
}

/**
 * Apply the server's report. Returns the add when it has just failed, and
 * whether the user knows that it failed, from this or from a lookup.
 */
export function settleSeriesAdd({ comicid, status }: ComicAddedDetail): {
  failed?: SeriesAdd;
  isKnown: boolean;
} {
  const isKnown = lookedUpIds.delete(comicid) && status === "failure";
  if (status === "started") {
    markSeriesPage(comicid);
    return { isKnown };
  }
  const state = status === "success" ? "added" : "failed";
  if (state === "failed") failedIds.add(comicid);
  let failed: SeriesAdd | undefined;
  update((next) => {
    for (const [resultId, add] of next) {
      const isMatch = add.libraryId === comicid;
      if (!isMatch && !add.heard) continue;
      const isNews = add.state !== state || add.isGuess;
      if (isMatch && state === "failed" && isNews) failed = add;
      next.set(resultId, {
        ...add,
        state: isMatch ? state : add.state,
        isGuess: undefined,
        seenAt:
          isMatch && state === "added" ? (add.seenAt ?? Date.now()) : undefined,
        heard: add.heard && { ...add.heard, [comicid]: state },
      });
    }
  });
  return { failed, isKnown: isKnown || !!failed };
}

/**
 * Look up what may still be running after a time without reports. A finished
 * series counts as added, and one without data as failed; those are returned.
 *
 * One the server has begun stays as it is, but not for ever, as a restart ends
 * it silently (`giveUpDoubtfulAdds`). One not begun may be waiting its turn, or
 * gone from the queue with a restart. A lost connection suggests the restart, so
 * it offers Add again until its report does come; after a hidden tab it stays.
 */
export async function recheckSeriesAdds(wasLost: boolean) {
  // An unanswered request still gets its answer.
  const running = [...adds].filter(
    ([, add]) => !add.heard && (add.state === "adding" || add.isGuess),
  );
  const until = lastAttempt;
  const failed: SeriesAdd[] = [];
  await Promise.all(
    running.map(async ([resultId, add]) => {
      const doubtful = { doubtfulSince: add.doubtfulSince ?? Date.now() };
      let found: Partial<SeriesAdd> = wasLost
        ? { state: "failed", isGuess: true }
        : doubtful;
      const series = await readSeries(add.libraryId);
      if (series?.Status === "Loading") {
        found = { state: "adding", isGuess: undefined, ...doubtful };
      } else if (series) {
        const hasFailed = series.ComicName.startsWith("Fetch failed");
        if (!hasFailed) {
          found = { state: "added", isGuess: undefined, seenAt: Date.now() };
        } else if (!failedIds.has(add.libraryId)) {
          found = { state: "failed", isGuess: undefined };
        }
      }
      // Unless its report came, or it was added again, during the lookup.
      if (adds.get(resultId) !== add) return;
      if (found.state !== "failed" || found.isGuess) {
        update((next) => next.set(resultId, { ...add, ...found }));
        return;
      }
      failedIds.add(add.libraryId);
      lookedUpIds.add(add.libraryId);
      failed.push(add);
      // Two results can be the same series.
      update((next) => {
        for (const [id, other] of next) {
          if (other.libraryId !== add.libraryId || other.heard) continue;
          if (other.attempt > until) continue;
          next.set(id, { ...other, ...found });
        }
      });
    }),
  );
  giveUpDoubtfulAdds();
  // Also on a page that stays open. A little later, as timers can be early.
  if (running.length > 0) {
    setTimeout(giveUpDoubtfulAdds, DOUBTFUL_ADD_MS + 1000);
  }
  return failed;
}
