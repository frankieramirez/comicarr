import {
  FULL_BUDGET,
  nextRefresh,
  spendRefresh,
  type RefreshBudget,
  type RefreshPace,
} from "@/lib/activityLive";

/** A refetch that got no answer for this long no longer holds up the next one. */
export const STUCK_REFETCH_MS = 60_000;

/** The longest rest a slow answer earns, and the longest a page is out of date once the events stop. */
export const SETTLE_MS = 15_000;

type Refetch = () => Promise<unknown>;

interface Page {
  budget: RefreshBudget;
  /** Earliest time for the next refetch, whatever the budget says. */
  notBefore: number;
  /** The last refetch asked for, waiting for its turn or for a look. */
  wanted?: { pace: RefreshPace; refetch: Refetch; at: number };
  running: boolean;
  timer?: ReturnType<typeof setTimeout>;
}

/**
 * Refetches pages for live events without piling up. While a refetch is on its
 * way, new events ask for one more after it: starting over would leave a slow
 * connection loading forever and never showing anything. The next one then
 * waits as long as the last one took. A hidden tab refetches nothing until
 * `resume`.
 */
export function createPacedRefresh() {
  const pages = new Map<string, Page>();
  let stopped = false;

  const next = (page: Page) => {
    if (stopped || page.running || page.timer || !page.wanted) return;
    if (document.hidden) return;
    const { pace, refetch, at } = page.wanted;
    const turn = Math.min(nextRefresh(page.budget, pace), at + SETTLE_MS);
    const wait = Math.max(turn, page.notBefore) - Date.now();
    if (wait > 0) {
      page.timer = setTimeout(() => {
        page.timer = undefined;
        next(page);
      }, wait);
      return;
    }
    const started = Date.now();
    page.wanted = undefined;
    page.budget = spendRefresh(page.budget, pace, started);
    page.running = true;
    let stuck: ReturnType<typeof setTimeout>;
    const gaveUp = new Promise((resolve) => {
      stuck = setTimeout(resolve, STUCK_REFETCH_MS);
    });
    const done = () => {
      clearTimeout(stuck);
      page.running = false;
      const now = Date.now();
      page.notBefore = now + Math.min(now - started, SETTLE_MS);
      next(page);
    };
    Promise.race([refetch(), gaveUp]).then(done, done);
  };

  return {
    request(name: string, pace: RefreshPace, refetch: Refetch) {
      const page = pages.get(name) ?? {
        budget: FULL_BUDGET,
        notBefore: -Infinity,
        running: false,
      };
      pages.set(name, page);
      page.wanted = { pace, refetch, at: Date.now() };
      next(page);
    },
    /** Do what was asked for while the tab was hidden. */
    resume() {
      pages.forEach(next);
    },
    stop() {
      stopped = true;
      for (const { timer } of pages.values()) clearTimeout(timer);
    },
  };
}
