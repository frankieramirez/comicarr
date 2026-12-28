import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, renderHook } from "../test-utils";
import {
  QueryClient,
  QueryClientProvider,
  QueryObserver,
} from "@tanstack/react-query";
import type { ReactNode } from "react";
import { MockEventSource } from "../mocks/eventSource";
import { ACTIVITY_STATUS_QUERY_KEY } from "@/lib/activityKeys";
import {
  ACTIVITY_COALESCE_MS,
  CATCH_UP_LIMIT,
  LIBRARY_REFRESH_MS,
} from "@/lib/activityLive";
import { ApiError } from "@/lib/api";
import {
  acceptSeriesAdd,
  DOUBTFUL_ADD_MS,
  forgetFailedAdds,
  forgetSeriesAdds,
  giveUpDoubtfulAdds,
  startSeriesAdd,
  useSeriesAdd,
} from "@/lib/seriesAdds";
import type { TimelineEvent } from "@/components/activity/timeline/types";

const { addToast } = vi.hoisted(() => ({ addToast: vi.fn() }));
vi.mock("@/components/ui/toast", () => ({
  useToast: () => ({ addToast }),
}));

const {
  HIDDEN_RELEASE_MS,
  MAX_RECONNECT_DELAY_MS,
  PROLONGED_LOSS_MS,
  REFUSED_RECONNECT_DELAY_MS,
  useServerEvents,
} = await import("@/hooks/useServerEvents");

function narrative(partial: Partial<TimelineEvent> = {}): TimelineEvent {
  return {
    event_id: 1,
    created_at: "2026-08-01T12:00:00+00:00",
    activity: "import",
    status: "succeeded",
    subject_type: "issue",
    subject_id: "9001",
    subject_label: "Saga #12",
    ...partial,
  };
}

/**
 * Like the shared test client, but queries survive without observers — these
 * tests seed the status cache directly, and `gcTime: 0` would collect it
 * before the hook ever reads it back.
 */
function createClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
        gcTime: Infinity,
        staleTime: 0,
        refetchOnWindowFocus: false,
        refetchOnMount: false,
        refetchOnReconnect: false,
      },
    },
  });
}

let queryClient: QueryClient;
let invalidateSpy: ReturnType<typeof vi.spyOn>;

function wrapper({ children }: { children: ReactNode }) {
  return (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
}

function mount() {
  return renderHook(() => useServerEvents(true), { wrapper });
}

/** Keys passed to invalidateQueries, as "a/b" strings. */
function invalidatedKeys(): string[] {
  return invalidateSpy.mock.calls.map((call) => {
    const filters = call[0] as { queryKey?: readonly unknown[] };
    return (filters.queryKey ?? []).join("/");
  });
}

function setHidden(hidden: boolean) {
  vi.spyOn(document, "hidden", "get").mockReturnValue(hidden);
}

async function show(hidden: boolean) {
  setHidden(hidden);
  await act(async () => {
    document.dispatchEvent(new Event("visibilitychange"));
    await vi.advanceTimersByTimeAsync(0);
  });
}

/** Serve these rows, newest first, as the timeline; returns the URLs read. */
function serveTimeline(rows: TimelineEvent[]): string[] {
  const urls: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn((input: URL | string) => {
      const url = String(input);
      const limit = Number(new URL(url, "http://x").searchParams.get("limit"));
      if (url.includes("timeline")) urls.push(url);
      return Promise.resolve(
        Response.json(
          url.includes("timeline")
            ? { results: rows.slice(0, limit) }
            : { authenticated: true },
        ),
      );
    }),
  );
  return urls;
}

const seriesEvent = (event_id: number, subject_id: string) =>
  narrative({
    event_id,
    activity: "refresh",
    subject_type: "series",
    subject_id,
  });

beforeEach(() => {
  setHidden(false);
  vi.useFakeTimers();
  MockEventSource.reset();
  vi.stubGlobal("EventSource", MockEventSource);
  vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("offline")));
  addToast.mockClear();
  queryClient = createClient();
  invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
});

afterEach(() => {
  // Unmount while the clock is still fake so the hook's cleanup can clear its
  // own reconnect and coalesce timers.
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("listener surface", () => {
  it("listens for activity plus the three surviving system channels", () => {
    mount();
    expect(MockEventSource.latest.registeredTypes.sort()).toEqual([
      "activity",
      "ai_activity",
      "restart",
      "shutdown",
    ]);
  });

  it("opens exactly one stream per tab", () => {
    mount();
    act(() => MockEventSource.latest.open());
    expect(MockEventSource.instances).toHaveLength(1);
    expect(MockEventSource.latest.url).toBe("/api/events/stream");
  });
});

describe("coalesced invalidation", () => {
  it("collapses an event burst into one pass over every activity surface", () => {
    mount();
    act(() => MockEventSource.latest.open());
    invalidateSpy.mockClear();

    act(() => {
      for (let i = 0; i < 40; i += 1) {
        MockEventSource.latest.emit("activity", narrative({ event_id: i }));
      }
    });
    expect(invalidatedKeys()).toEqual([]);

    act(() => vi.advanceTimersByTime(ACTIVITY_COALESCE_MS));
    expect(invalidatedKeys()).toEqual([
      "activity/timeline",
      "activity/band",
      "activity/status",
      "activity/in-flight",
      "wanted",
    ]);
  });

  it("folds collateral into the same pass, deduplicated", () => {
    mount();
    act(() => MockEventSource.latest.open());
    invalidateSpy.mockClear();

    act(() => {
      MockEventSource.latest.emit(
        "activity",
        narrative({
          activity: "add",
          subject_type: "series",
          subject_id: "42",
        }),
      );
      MockEventSource.latest.emit(
        "activity",
        narrative({
          activity: "refresh",
          subject_type: "series",
          subject_id: "42",
        }),
      );
      vi.advanceTimersByTime(ACTIVITY_COALESCE_MS);
    });

    expect(invalidatedKeys()).toEqual([
      "activity/timeline",
      "activity/band",
      "activity/status",
      "activity/in-flight",
      "series",
      "series/names",
      "series/42",
      "wanted",
    ]);
  });

  it("keeps the Wanted annotation fresh from issue narration", () => {
    mount();
    act(() => MockEventSource.latest.open());
    invalidateSpy.mockClear();

    act(() => {
      MockEventSource.latest.emit("activity", narrative());
      vi.advanceTimersByTime(ACTIVITY_COALESCE_MS);
    });

    expect(invalidatedKeys()).toContain("wanted");
  });

  it("ignores a malformed frame entirely", () => {
    mount();
    act(() => MockEventSource.latest.open());
    invalidateSpy.mockClear();

    act(() => {
      MockEventSource.latest.emit("activity", "not json");
      MockEventSource.latest.emit("activity", { event_id: 7 });
      vi.advanceTimersByTime(ACTIVITY_COALESCE_MS * 4);
    });

    expect(invalidatedKeys()).toEqual([]);
  });

  it("refetches the activity and AI surfaces immediately on reconnect", () => {
    mount();
    act(() => MockEventSource.latest.open());

    act(() => MockEventSource.latest.fail());
    invalidateSpy.mockClear();
    act(() => vi.advanceTimersByTime(1000));
    expect(MockEventSource.instances).toHaveLength(2);

    act(() => MockEventSource.latest.open());
    expect(invalidatedKeys()).toEqual([
      "activity/timeline",
      "activity/band",
      "activity/status",
      "activity/in-flight",
      "ai/activity",
      "ai/status",
      "ai/recommendations",
      "dashboard",
    ]);
  });

  it("does not refetch on the first connection of the session", () => {
    mount();
    invalidateSpy.mockClear();
    act(() => MockEventSource.latest.open());
    expect(invalidatedKeys()).toEqual([]);
  });
});

describe("enter-trouble toast latch", () => {
  it("interrupts once on the way into trouble, then stays quiet", () => {
    mount();
    act(() => MockEventSource.latest.open());

    act(() => {
      MockEventSource.latest.emit(
        "activity",
        narrative({ status: "failed", reason_code: "download_failed" }),
      );
    });
    expect(addToast).toHaveBeenCalledTimes(1);
    expect(addToast).toHaveBeenCalledWith({
      type: "error",
      title: "Needs attention",
      description: "Couldn't import Saga #12",
    });

    act(() => {
      MockEventSource.latest.emit(
        "activity",
        narrative({ event_id: 2, status: "needs_attention" }),
      );
    });
    expect(addToast).toHaveBeenCalledTimes(1);
  });

  it("never toasts normal severity", () => {
    mount();
    act(() => MockEventSource.latest.open());

    act(() => {
      for (const status of ["started", "succeeded", "no_match", "cancelled"]) {
        MockEventSource.latest.emit("activity", narrative({ status }));
      }
    });
    expect(addToast).not.toHaveBeenCalled();
  });

  it("re-arms when the visible attention count clears", () => {
    mount();
    act(() => MockEventSource.latest.open());

    act(() => {
      MockEventSource.latest.emit("activity", narrative({ status: "failed" }));
    });
    expect(addToast).toHaveBeenCalledTimes(1);

    act(() => {
      vi.advanceTimersByTime(1);
      queryClient.setQueryData(ACTIVITY_STATUS_QUERY_KEY, {
        in_flight: 0,
        attention: 0,
      });
    });

    act(() => {
      MockEventSource.latest.emit(
        "activity",
        narrative({ event_id: 3, status: "blocked" }),
      );
    });
    expect(addToast).toHaveBeenCalledTimes(2);
  });

  it("survives its own invalidation reading a stale zero", () => {
    // The status count cached before the burst is still 0 while the refetch
    // it just triggered is in flight. That stale zero must not re-arm.
    queryClient.setQueryData(ACTIVITY_STATUS_QUERY_KEY, {
      in_flight: 0,
      attention: 0,
    });
    mount();
    act(() => MockEventSource.latest.open());

    act(() => {
      MockEventSource.latest.emit("activity", narrative({ status: "failed" }));
      vi.advanceTimersByTime(ACTIVITY_COALESCE_MS);
    });
    expect(addToast).toHaveBeenCalledTimes(1);

    act(() => {
      MockEventSource.latest.emit(
        "activity",
        narrative({ event_id: 5, status: "needs_attention" }),
      );
      vi.advanceTimersByTime(ACTIVITY_COALESCE_MS);
    });
    expect(addToast).toHaveBeenCalledTimes(1);
  });

  it("stays latched while attention is still visible", () => {
    mount();
    act(() => MockEventSource.latest.open());

    act(() => {
      MockEventSource.latest.emit("activity", narrative({ status: "failed" }));
      vi.advanceTimersByTime(1);
      queryClient.setQueryData(ACTIVITY_STATUS_QUERY_KEY, {
        in_flight: 1,
        attention: 2,
      });
    });

    act(() => {
      MockEventSource.latest.emit(
        "activity",
        narrative({ event_id: 4, status: "blocked" }),
      );
    });
    expect(addToast).toHaveBeenCalledTimes(1);
  });
});

describe("reconnect", () => {
  /** Drop the stream, then check that the next attempt comes at `delay`. */
  async function expectRetryAfter(delay: number, drop: () => void) {
    const before = MockEventSource.instances.length;
    await act(async () => {
      drop();
      await vi.advanceTimersByTimeAsync(delay - 1);
    });
    expect(MockEventSource.instances).toHaveLength(before);
    await act(() => vi.advanceTimersByTimeAsync(1));
    expect(MockEventSource.instances).toHaveLength(before + 1);
  }

  const lose = () => MockEventSource.latest.fail();
  const refuse = () => MockEventSource.latest.refuse();

  it("keeps asking a server that is away every few seconds", async () => {
    mount();
    act(() => MockEventSource.latest.open());

    for (const delay of [1000, 2000, 4000, 4000, 4000]) {
      await expectRetryAfter(delay, lose);
    }
    expect(MAX_RECONNECT_DELAY_MS).toBe(4000);
    expect(fetch).not.toHaveBeenCalled();
  });

  it("backs off to the long ceiling when Comicarr is up but refuses", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json({})));
    mount();

    for (const seconds of [1, 2, 4, 8, 16, 32, 64, 64]) {
      await expectRetryAfter(seconds * 1000, refuse);
    }
    expect(REFUSED_RECONNECT_DELAY_MS).toBe(64_000);
  });

  it("keeps asking a proxy whose Comicarr is away", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response("", { status: 502 }))),
    );
    mount();

    for (const delay of [1000, 2000, 4000, 4000]) {
      await expectRetryAfter(delay, refuse);
    }
  });

  it("comes back after the server said it was shutting down", async () => {
    const { result } = mount();
    act(() => MockEventSource.latest.open());

    await expectRetryAfter(1000, () =>
      MockEventSource.latest.emit("shutdown", {}),
    );
    act(() => MockEventSource.latest.open());
    expect(result.current.live).toBe("connected");
    expect(addToast).toHaveBeenCalledTimes(1);
  });

  it("makes no attempt from a hidden tab", async () => {
    serveTimeline([]);
    mount();
    act(() => MockEventSource.latest.open());
    await show(true);
    act(() => MockEventSource.latest.fail());
    await act(() => vi.advanceTimersByTimeAsync(3_600_000));
    expect(MockEventSource.instances).toHaveLength(1);
  });

  describe("a page that failed during the outage", () => {
    /** An on-screen series page whose first load failed with this error. */
    async function failedPage(error: Error, queryKey = ["series", "42"]) {
      const queryFn = vi.fn().mockRejectedValueOnce(error);
      queryFn.mockResolvedValue({ name: "Saga" });
      const observer = new QueryObserver(queryClient, { queryKey, queryFn });
      const unsubscribe = observer.subscribe(() => {});
      await act(() => vi.advanceTimersByTimeAsync(0));
      expect(observer.getCurrentResult().status).toBe("error");
      return { observer, queryFn, unsubscribe };
    }

    /** The stream drops and returns to a tab that knows its last event. */
    async function dropAndReturn() {
      serveTimeline([narrative({ event_id: 10 })]);
      mount();
      act(() => {
        MockEventSource.latest.open();
        MockEventSource.latest.emit("activity", narrative({ event_id: 10 }));
        vi.advanceTimersByTime(ACTIVITY_COALESCE_MS);
        MockEventSource.latest.fail();
        vi.advanceTimersByTime(1000);
      });
      return async () => {
        await act(async () => {
          MockEventSource.latest.open();
          await vi.advanceTimersByTimeAsync(0);
        });
      };
    }

    const offline = () => new TypeError("Failed to fetch");

    it.each([
      ["the network", offline()],
      ["a proxy without a Comicarr behind it", new ApiError(502)],
    ])("loads by itself after %s failed it", async (_, error) => {
      const comeBack = await dropAndReturn();
      const { observer, queryFn } = await failedPage(error);
      await comeBack();

      expect(observer.getCurrentResult().status).toBe("success");
      expect(queryFn).toHaveBeenCalledTimes(2);
    });

    it("is not asked again when Comicarr itself answered", async () => {
      const comeBack = await dropAndReturn();
      const { queryFn } = await failedPage(
        new ApiError(504, "ComicVine timed out", {
          detail: "ComicVine timed out",
        }),
      );
      await comeBack();
      expect(queryFn).toHaveBeenCalledTimes(1);
    });

    it("is not asked again once it is off the screen", async () => {
      const comeBack = await dropAndReturn();
      const { queryFn, unsubscribe } = await failedPage(offline());
      unsubscribe();
      await comeBack();
      expect(queryFn).toHaveBeenCalledTimes(1);
    });

    it("is asked once when the catch-up already refetches it", async () => {
      const comeBack = await dropAndReturn();
      const { queryFn } = await failedPage(offline(), ["dashboard"]);
      queryFn.mockReturnValue(new Promise(() => {}));
      await comeBack();
      expect(queryFn).toHaveBeenCalledTimes(2);
    });
  });

  it("retries immediately on focus instead of waiting out the ceiling", () => {
    mount();
    act(() => MockEventSource.latest.open());
    act(() => MockEventSource.latest.fail());
    const parked = MockEventSource.instances.length;

    act(() => {
      window.dispatchEvent(new Event("focus"));
    });
    expect(MockEventSource.instances).toHaveLength(parked + 1);
  });

  it("leaves a healthy stream alone on focus", () => {
    mount();
    act(() => MockEventSource.latest.open());
    const before = MockEventSource.instances.length;

    act(() => {
      window.dispatchEvent(new Event("focus"));
      document.dispatchEvent(new Event("visibilitychange"));
    });
    expect(MockEventSource.instances).toHaveLength(before);
  });
});

describe("connection health", () => {
  it("stays quiet through a brief drop and reports a prolonged one", () => {
    const { result } = mount();
    act(() => MockEventSource.latest.open());
    expect(result.current.live).toBe("connected");

    act(() => MockEventSource.latest.fail());
    expect(result.current.isReconnecting).toBe(true);
    expect(result.current.live).toBe("reconnecting");

    act(() => vi.advanceTimersByTime(PROLONGED_LOSS_MS));
    expect(result.current.connectionLost).toBe(true);
    expect(result.current.live).toBe("lost");

    act(() => MockEventSource.latest.open());
    expect(result.current.live).toBe("connected");
    expect(result.current.connectionLost).toBe(false);
  });
});

describe("library list", () => {
  function watch(queryKey: string[]) {
    const queryFn = vi.fn(() => Promise.resolve([]));
    const observer = new QueryObserver(queryClient, {
      queryKey,
      queryFn,
      staleTime: Infinity,
    });
    observer.subscribe(() => {});
    return queryFn;
  }

  it("leaves an unrelated series page alone", async () => {
    const list = watch(["series"]);
    const names = watch(["series", "names"]);
    const same = watch(["series", "42"]);
    const other = watch(["series", "7"]);
    mount();
    act(() => MockEventSource.latest.open());
    await act(() => vi.advanceTimersByTimeAsync(0));

    act(() => MockEventSource.latest.emit("activity", seriesEvent(1, "42")));
    await act(() => vi.advanceTimersByTimeAsync(ACTIVITY_COALESCE_MS));
    expect(list).toHaveBeenCalledTimes(2);
    expect(names).toHaveBeenCalledTimes(2);
    expect(same).toHaveBeenCalledTimes(2);
    expect(other).toHaveBeenCalledTimes(1);
  });

  it("refetches at once, then once more for the rest of a run", async () => {
    const list = watch(["series"]);
    mount();
    act(() => MockEventSource.latest.open());
    await act(() => vi.advanceTimersByTimeAsync(0));
    list.mockClear();

    for (let i = 0; i < 8; i += 1) {
      act(() =>
        MockEventSource.latest.emit("activity", seriesEvent(i, String(i))),
      );
      await act(() => vi.advanceTimersByTimeAsync(200));
    }
    expect(list).toHaveBeenCalledTimes(1);

    await act(() => vi.advanceTimersByTimeAsync(LIBRARY_REFRESH_MS * 3));
    expect(list).toHaveBeenCalledTimes(2);
  });
});

describe("hidden tab", () => {
  /** A tab that has seen event 10, then stayed hidden past the grace period. */
  async function leave() {
    mount();
    act(() => {
      MockEventSource.latest.open();
      MockEventSource.latest.emit("activity", narrative({ event_id: 10 }));
      vi.advanceTimersByTime(ACTIVITY_COALESCE_MS);
    });
    await show(true);
    await act(() => vi.advanceTimersByTimeAsync(HIDDEN_RELEASE_MS));
    invalidateSpy.mockClear();
  }

  async function comeBack() {
    await show(false);
    await act(async () => {
      MockEventSource.latest.open();
      await vi.advanceTimersByTimeAsync(0);
    });
  }

  it("closes its stream after the grace period and stays quiet", async () => {
    serveTimeline([]);
    await leave();
    expect(MockEventSource.latest.readyState).toBe(MockEventSource.CLOSED);

    await act(() => vi.advanceTimersByTimeAsync(3_600_000));
    expect(MockEventSource.instances).toHaveLength(1);
  });

  it("keeps its stream through a quick flick between tabs", async () => {
    serveTimeline([]);
    mount();
    act(() => MockEventSource.latest.open());
    await show(true);
    await act(() => vi.advanceTimersByTimeAsync(HIDDEN_RELEASE_MS - 1));
    await show(false);
    await act(() => vi.advanceTimersByTimeAsync(HIDDEN_RELEASE_MS * 2));

    expect(MockEventSource.instances).toHaveLength(1);
    expect(MockEventSource.latest.readyState).toBe(MockEventSource.OPEN);
  });

  it("does not report a closed stream as a lost server", async () => {
    serveTimeline([]);
    const { result } = mount();
    act(() => MockEventSource.latest.open());
    await show(true);
    act(() => MockEventSource.latest.fail());
    await act(() =>
      vi.advanceTimersByTimeAsync(HIDDEN_RELEASE_MS + PROLONGED_LOSS_MS),
    );
    expect(result.current.connectionLost).toBe(false);
    expect(MockEventSource.instances).toHaveLength(1);
  });

  it("refetches no library data when nothing happened", async () => {
    serveTimeline([narrative({ event_id: 10 })]);
    await leave();
    await comeBack();

    expect(MockEventSource.instances).toHaveLength(2);
    expect(invalidatedKeys()).toContain("activity/status");
    expect(invalidatedKeys()).not.toContain("series");
    expect(invalidatedKeys()).not.toContain("wanted");
  });

  it("refetches once what the missed events touched", async () => {
    const urls = serveTimeline([
      ...Array.from({ length: 20 }, (_, i) => seriesEvent(30 - i, "42")),
      narrative({ event_id: 10 }),
    ]);
    await leave();
    await comeBack();

    expect(urls).toEqual([
      expect.stringContaining(`/timeline?limit=${CATCH_UP_LIMIT}`),
    ]);
    const keys = invalidatedKeys();
    for (const key of ["series", "series/42", "wanted"]) {
      expect(keys.filter((k) => k === key)).toHaveLength(1);
    }
    expect(keys).not.toContain("storyArcs");
  });

  it.each([
    ["the timeline does not reach back far enough", [seriesEvent(500, "42")]],
    ["the timeline cannot be read", null],
  ])("refetches everything when %s", async (_, rows) => {
    if (rows) serveTimeline(rows);
    await leave();
    await comeBack();

    expect(invalidatedKeys()).toEqual(
      expect.arrayContaining(["series", "wanted", "storyArcs"]),
    );
  });

  /** A mounted status query that reads these open-trouble counts in turn. */
  function watchAttention(before: number, after: number) {
    const counts = [before, after];
    let read = 0;
    const observer = new QueryObserver(queryClient, {
      queryKey: ACTIVITY_STATUS_QUERY_KEY,
      queryFn: () =>
        Promise.resolve({
          in_flight: 0,
          recovery_pending: 0,
          attention: counts[Math.min(read++, 1)],
        }),
      staleTime: Infinity,
    });
    observer.subscribe(() => {});
  }

  const missedFailures = (...later: TimelineEvent[]) =>
    serveTimeline([
      ...later,
      narrative({ event_id: 12, status: "failed" }),
      narrative({ event_id: 11, status: "failed" }),
      narrative({ event_id: 10 }),
    ]);

  it("interrupts once for trouble that started while away", async () => {
    missedFailures();
    watchAttention(0, 2);
    await leave();
    await comeBack();
    expect(addToast).toHaveBeenCalledTimes(1);

    act(() =>
      MockEventSource.latest.emit(
        "activity",
        narrative({ event_id: 13, status: "failed" }),
      ),
    );
    expect(addToast).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["is over", 0, [narrative({ event_id: 13 })]],
    ["was already open before", 1, []],
  ])("stays quiet about missed trouble that %s", async (_, before, later) => {
    missedFailures(...later);
    watchAttention(before, before);
    await leave();
    await comeBack();
    expect(addToast).not.toHaveBeenCalled();
  });

  it("does not repeat trouble that also arrives live", async () => {
    missedFailures();
    watchAttention(0, 2);
    await leave();
    await show(false);
    await act(async () => {
      MockEventSource.latest.open();
      MockEventSource.latest.emit(
        "activity",
        narrative({ event_id: 12, status: "failed" }),
      );
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(addToast).toHaveBeenCalledTimes(1);
  });

  it("reconnects after a sleep that stopped its timers", async () => {
    serveTimeline([narrative({ event_id: 10 })]);
    mount();
    act(() => MockEventSource.latest.open());
    await show(true);
    vi.setSystemTime(Date.now() + 3_600_000);
    await show(false);

    expect(MockEventSource.instances).toHaveLength(2);
    expect(MockEventSource.instances[0].readyState).toBe(
      MockEventSource.CLOSED,
    );
  });

  it("settles a series add that finished while away", async () => {
    const added = vi.fn();
    window.addEventListener("comic-added", added);
    serveTimeline([
      narrative({
        event_id: 12,
        activity: "add",
        status: "failed",
        subject_type: "series",
        subject_id: "42",
      }),
      // Event 10 is off the page: more was missed than one read returns.
      seriesEvent(11, "7"),
    ]);
    await leave();
    await comeBack();
    window.removeEventListener("comic-added", added);

    expect(added).toHaveBeenCalledTimes(1);
    expect(invalidatedKeys()).toContain("storyArcs");
  });

  it("learns the last event before letting go", async () => {
    const urls = serveTimeline([narrative({ event_id: 10 })]);
    mount();
    act(() => MockEventSource.latest.open());
    await show(true);
    await act(() => vi.advanceTimersByTimeAsync(HIDDEN_RELEASE_MS));
    expect(urls).toEqual([expect.stringContaining("/timeline?limit=1")]);

    invalidateSpy.mockClear();
    await comeBack();
    expect(invalidatedKeys()).not.toContain("series");
  });

  it("opens no stream until a background tab is first shown", async () => {
    serveTimeline([seriesEvent(11, "42")]);
    setHidden(true);
    mount();
    expect(MockEventSource.instances).toHaveLength(0);

    invalidateSpy.mockClear();
    await comeBack();
    expect(MockEventSource.instances).toHaveLength(1);
    expect(invalidatedKeys()).toContain("series");
  });
});

describe("adds from the Search page", () => {
  let nextId = 100;
  const add = (status: string, subject_id: string) =>
    narrative({
      event_id: nextId++,
      activity: "add",
      status,
      subject_type: "series",
      subject_id,
    });
  const state = (id: string) =>
    renderHook(() => useSeriesAdd(id)).result.current?.state;

  it("settles them and names the one that failed", () => {
    mount();
    startSeriesAdd("1", "Alpha");
    startSeriesAdd("2", "Beta");
    act(() => MockEventSource.latest.open());
    act(() => MockEventSource.latest.emit("activity", add("succeeded", "1")));
    act(() => MockEventSource.latest.emit("activity", add("failed", "2")));

    expect([state("1"), state("2")]).toEqual(["added", "failed"]);
    // Once, not also as "Needs attention".
    expect(addToast).toHaveBeenCalledExactlyOnceWith({
      type: "error",
      title: "Failed to Add Series",
      description: "Couldn't add Beta",
    });
  });

  it("looks up the running ones after a lost connection", async () => {
    const series: Record<string, object> = {
      "1": { Status: "Active", ComicName: "Alpha" },
      "2": { Status: "Loading", ComicName: "Beta" },
      "3": { Status: "Active", ComicName: "Fetch failed, try refreshing. (3)" },
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: Request | URL | string) => {
        const url = input instanceof Request ? input.url : String(input);
        const row = series[url.split("/api/series/")[1]];
        return Response.json(row ? { comic: [row] } : {}, {
          status: row ? 200 : 404,
        });
      }),
    );
    mount();
    act(() => MockEventSource.latest.open());
    for (const id of ["1", "2", "3", "4"]) {
      acceptSeriesAdd(id, startSeriesAdd(id, id), id);
    }
    act(() => MockEventSource.latest.fail());
    await act(() => vi.advanceTimersByTimeAsync(1000));
    await act(async () => {
      MockEventSource.latest.open();
      await vi.advanceTimersByTimeAsync(10);
    });

    expect(["1", "2", "3", "4"].map(state)).toEqual([
      "added",
      "adding",
      "failed",
      "failed",
    ]);
    // A restart may have ended the begun one for good.
    await act(() => vi.advanceTimersByTimeAsync(DOUBTFUL_ADD_MS));
    act(giveUpDoubtfulAdds);
    expect(state("2")).toBe("failed");
    // Its report still counts when it does come.
    act(() => MockEventSource.latest.emit("activity", add("succeeded", "2")));
    expect(state("2")).toBe("added");
  });

  /** Serve these library rows by ID, and this timeline, newest first. */
  function serve(
    rows: Record<string, object>,
    timeline: TimelineEvent[] = [narrative({ event_id: 10 })],
  ) {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: Request | URL | string) => {
        const url = input instanceof Request ? input.url : String(input);
        if (url.includes("timeline")) {
          return Response.json({ results: timeline });
        }
        const row = rows[url.split("/api/series/")[1]];
        return Response.json(row ? { comic: [row] } : {}, {
          status: row ? 200 : 404,
        });
      }),
    );
  }

  function run(ids: string[]) {
    act(() =>
      MockEventSource.latest.emit("activity", narrative({ event_id: 10 })),
    );
    for (const id of ids) {
      acceptSeriesAdd(id, startSeriesAdd(id, `Series ${id}`), id);
    }
  }

  async function open() {
    await act(async () => {
      MockEventSource.latest.open();
      await vi.advanceTimersByTimeAsync(10);
    });
  }

  async function hideAndShow() {
    await show(true);
    await act(() => vi.advanceTimersByTimeAsync(HIDDEN_RELEASE_MS));
    await show(false);
    await open();
  }

  const failure = (id: string) => ({
    type: "error",
    title: "Failed to Add Series",
    description: `Couldn't add Series ${id}`,
  });

  it("keeps the running ones after a hidden tab", async () => {
    serve({ "4": { Status: "Active", ComicName: "Delta" } }, [
      { ...add("failed", "2"), event_id: 12 },
      { ...add("succeeded", "1"), event_id: 11 },
      narrative({ event_id: 10 }),
    ]);
    mount();
    act(() => MockEventSource.latest.open());
    run(["1", "2", "3", "4"]);
    await hideAndShow();

    expect(["1", "2", "3", "4"].map(state)).toEqual([
      "added",
      "failed",
      "adding",
      "added",
    ]);
    // Once, not also as "Needs attention".
    expect(addToast).toHaveBeenCalledExactlyOnceWith(failure("2"));

    // Leaving the Search page and coming back changes nothing.
    act(forgetFailedAdds);
    act(giveUpDoubtfulAdds);
    expect(state("3")).toBe("adding");
    act(() => MockEventSource.latest.emit("activity", add("succeeded", "3")));
    expect(state("3")).toBe("added");
  });

  it("gives up after a while, but still takes the report", async () => {
    serve({});
    mount();
    act(() => MockEventSource.latest.open());
    run(["1", "2"]);
    await act(() => vi.advanceTimersByTimeAsync(DOUBTFUL_ADD_MS));
    await hideAndShow();
    act(giveUpDoubtfulAdds);
    expect(state("1")).toBe("adding");

    await act(() => vi.advanceTimersByTimeAsync(DOUBTFUL_ADD_MS / 2));
    await hideAndShow();
    await act(() => vi.advanceTimersByTimeAsync(DOUBTFUL_ADD_MS / 2));
    act(giveUpDoubtfulAdds);
    act(forgetFailedAdds);
    expect(["1", "2"].map(state)).toEqual(["failed", "failed"]);

    act(() => MockEventSource.latest.emit("activity", add("succeeded", "1")));
    act(() => MockEventSource.latest.emit("activity", add("failed", "2")));
    expect(["1", "2"].map(state)).toEqual(["added", "failed"]);
    expect(addToast).toHaveBeenCalledExactlyOnceWith(failure("2"));
    act(forgetFailedAdds);
    expect(state("2")).toBeUndefined();
  });

  it("does not take the row of an earlier failure for this one", async () => {
    serve({
      "1": { Status: "Active", ComicName: "Fetch failed, try refreshing. (1)" },
    });
    mount();
    act(() => MockEventSource.latest.open());
    run(["1"]);
    act(() => MockEventSource.latest.emit("activity", add("failed", "1")));
    addToast.mockClear();
    act(forgetFailedAdds);
    run(["1"]);
    await hideAndShow();
    expect(state("1")).toBe("adding");
    expect(addToast).not.toHaveBeenCalled();
  });

  it("keeps a guess after a lost connection for its report", async () => {
    const rows: Record<string, object> = {};
    serve(rows);
    mount();
    act(() => MockEventSource.latest.open());
    run(["1", "2", "3"]);
    act(() => MockEventSource.latest.fail());
    await act(() => vi.advanceTimersByTimeAsync(1000));
    await open();
    act(forgetFailedAdds);
    expect(["1", "2", "3"].map(state)).toEqual(["failed", "failed", "failed"]);
    // Only a known failure gets a message.
    expect(addToast).not.toHaveBeenCalled();

    act(() => MockEventSource.latest.emit("activity", add("succeeded", "1")));
    expect(state("1")).toBe("added");
    act(forgetFailedAdds);
    expect(state("2")).toBe("failed");

    // Without a report it is looked up again.
    rows["2"] = { Status: "Active", ComicName: "Beta" };
    await hideAndShow();
    expect(["2", "3"].map(state)).toEqual(["added", "failed"]);
    // Begun after all.
    rows["3"] = { Status: "Loading", ComicName: "Gamma" };
    await hideAndShow();
    expect(state("3")).toBe("adding");
    // What it found is no guess any more.
    delete rows["2"];
    act(() => MockEventSource.latest.fail());
    await act(() => vi.advanceTimersByTimeAsync(1000));
    await open();
    expect(state("2")).toBe("added");
    expect(addToast).not.toHaveBeenCalled();
  });

  it("gives up after a while on a page that stays open", async () => {
    serve({});
    mount();
    act(() => MockEventSource.latest.open());
    run(["1", "2"]);
    await hideAndShow();
    act(() => MockEventSource.latest.emit("activity", add("succeeded", "2")));
    await act(() => vi.advanceTimersByTimeAsync(DOUBTFUL_ADD_MS));
    await hideAndShow();
    expect(["1", "2"].map(state)).toEqual(["failed", "added"]);
  });

  it.each([
    ["after an error", true],
    ["late", false],
  ])(
    "finds an add that finished before a first connection %s",
    async (_, fails) => {
      serve({
        "1": { Status: "Active", ComicName: "Alpha" },
      });
      mount();
      for (const id of ["1", "2"]) {
        acceptSeriesAdd(id, startSeriesAdd(id, id), id);
      }
      if (fails) act(() => MockEventSource.latest.fail());
      await act(() => vi.advanceTimersByTimeAsync(1000));
      await open();
      expect(state("1")).toBe("added");
      // One not begun only counts as lost after an error.
      expect(state("2")).toBe(fails ? "failed" : "adding");
    },
  );

  const fetchFailed = {
    Status: "Active",
    ComicName: "Fetch failed, try refreshing. (1)",
  };

  it("tells a failure it looked up once, not again for the retry", async () => {
    serve({ "1": fetchFailed });
    mount();
    act(() => MockEventSource.latest.open());
    run(["1"]);
    await hideAndShow();
    expect(state("1")).toBe("failed");
    run(["1"]);
    await hideAndShow();
    expect(state("1")).toBe("adding");
    expect(addToast).toHaveBeenCalledExactlyOnceWith(failure("1"));
  });

  it("finds the failure of a series that was deleted and added again", async () => {
    serve({ "1": fetchFailed });
    mount();
    act(() => MockEventSource.latest.open());
    run(["1"]);
    act(() => MockEventSource.latest.emit("activity", add("failed", "1")));
    act(() => forgetSeriesAdds(["1"]));
    addToast.mockClear();
    run(["1"]);
    await hideAndShow();
    expect(state("1")).toBe("failed");
    expect(addToast).toHaveBeenCalledExactlyOnceWith(failure("1"));
  });

  it("finds the failure of both results of one series", async () => {
    serve({ "1": fetchFailed });
    mount();
    act(() => MockEventSource.latest.open());
    run(["1"]);
    acceptSeriesAdd("other", startSeriesAdd("other", "Series 1"), "1");
    // The report comes before the second lookup is answered.
    const lookup = vi.mocked(fetch).getMockImplementation()!;
    let answer = () => {};
    let lookups = 0;
    vi.mocked(fetch).mockImplementation(async (...args) => {
      if (String(args[0]).includes("/api/series/") && ++lookups === 2) {
        await new Promise<void>((resolve) => (answer = resolve));
      }
      return lookup(...args);
    });
    await hideAndShow();
    act(() => MockEventSource.latest.emit("activity", add("failed", "1")));
    await act(async () => {
      answer();
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(lookups).toBe(2);
    expect(["1", "other"].map(state)).toEqual(["failed", "failed"]);
    expect(addToast).toHaveBeenCalledExactlyOnceWith(failure("1"));
  });

  it("does not take the failure for one that was added during the lookup", async () => {
    serve({ "1": fetchFailed });
    mount();
    act(() => MockEventSource.latest.open());
    run(["1"]);
    const lookup = vi.mocked(fetch).getMockImplementation()!;
    vi.mocked(fetch).mockImplementation(async (...args) => {
      if (String(args[0]).includes("/api/series/")) {
        acceptSeriesAdd("other", startSeriesAdd("other", "Series 1"), "1");
      }
      return lookup(...args);
    });
    await hideAndShow();
    expect(["1", "other"].map(state)).toEqual(["failed", "adding"]);
  });

  it("gives up by itself on a page that stays open", async () => {
    serve({ "1": { Status: "Loading", ComicName: "Alpha" } });
    mount();
    act(() => MockEventSource.latest.open());
    run(["1"]);
    await hideAndShow();
    expect(state("1")).toBe("adding");
    await act(() => vi.advanceTimersByTimeAsync(DOUBTFUL_ADD_MS + 1000));
    expect(state("1")).toBe("failed");
  });

  it("tells a later failure of a series that failed before", async () => {
    mount();
    act(() => MockEventSource.latest.open());
    run(["1"]);
    act(() => MockEventSource.latest.emit("activity", add("failed", "1")));
    // The trouble is over, and the series is added elsewhere.
    act(() => {
      vi.advanceTimersByTime(1000);
      queryClient.setQueryData(ACTIVITY_STATUS_QUERY_KEY, { attention: 1 });
    });
    act(() => {
      vi.advanceTimersByTime(1000);
      queryClient.setQueryData(ACTIVITY_STATUS_QUERY_KEY, { attention: 0 });
    });
    act(() => MockEventSource.latest.emit("activity", add("failed", "1")));
    expect(addToast).toHaveBeenCalledTimes(2);
  });

  it("notes an early failure that it told", () => {
    mount();
    act(() => MockEventSource.latest.open());
    const attempt = startSeriesAdd("metron-7", "Alpha");
    act(() => MockEventSource.latest.emit("activity", add("failed", "7")));
    expect(addToast).toHaveBeenCalledTimes(1);
    expect(acceptSeriesAdd("metron-7", attempt, "7")?.isTold).toBe(true);
  });

  it("tells Discover of an end that a newer start overtook", async () => {
    const seen: string[] = [];
    const note = (event: Event) =>
      seen.push(JSON.parse((event as CustomEvent<string>).detail).status);
    window.addEventListener("comic-added", note);
    const failed = { ...add("failed", "1"), event_id: 11 };
    const started = { ...add("started", "1"), event_id: 12 };
    let answer = (_: Response) => {};
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: Request | URL | string) => {
        const url = input instanceof Request ? input.url : String(input);
        return url.includes("timeline")
          ? new Promise<Response>((resolve) => (answer = resolve))
          : Response.json({}, { status: 404 });
      }),
    );
    mount();
    act(() => MockEventSource.latest.open());
    run([]);
    act(() => MockEventSource.latest.fail());
    await act(() => vi.advanceTimersByTimeAsync(1000));
    await open();
    act(() => MockEventSource.latest.emit("activity", started));
    await act(async () => {
      answer(
        Response.json({
          results: [started, failed, narrative({ event_id: 10 })],
        }),
      );
      await vi.advanceTimersByTimeAsync(10);
    });
    window.removeEventListener("comic-added", note);
    expect(seen).toContain("failure");
  });

  it("lets no older report overrule a newer one after a second loss", async () => {
    const failed = { ...add("failed", "1"), event_id: 11 };
    const read: ((response: Response) => void)[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: Request | URL | string) => {
        const url = input instanceof Request ? input.url : String(input);
        return url.includes("timeline")
          ? new Promise<Response>((resolve) => read.push(resolve))
          : Response.json({}, { status: 404 });
      }),
    );
    const lose = async () => {
      act(() => MockEventSource.latest.fail());
      await act(() => vi.advanceTimersByTimeAsync(5000));
      await open();
    };
    mount();
    act(() => MockEventSource.latest.open());
    run(["1"]);
    await lose();
    act(() => MockEventSource.latest.emit("activity", failed));
    await lose();
    startSeriesAdd("1", "Series 1");
    await act(async () => {
      read[0](
        Response.json({ results: [failed, narrative({ event_id: 10 })] }),
      );
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(state("1")).toBe("adding");
    expect(addToast).toHaveBeenCalledExactlyOnceWith(failure("1"));
  });

  it("tells a failure once that also comes live after the timeline", async () => {
    const failed = { ...add("failed", "1"), event_id: 11 };
    serve({}, [
      { ...add("started", "2"), event_id: 12 },
      failed,
      narrative({ event_id: 10 }),
    ]);
    mount();
    act(() => MockEventSource.latest.open());
    run(["1"]);
    await hideAndShow();
    startSeriesAdd("1", "Series 1");
    act(() => MockEventSource.latest.emit("activity", failed));
    expect(state("1")).toBe("adding");
    expect(addToast).toHaveBeenCalledExactlyOnceWith(failure("1"));
  });

  it("tells a guess that turns out to have failed once", async () => {
    const rows: Record<string, object> = {};
    serve(rows);
    mount();
    act(() => MockEventSource.latest.open());
    run(["1"]);
    act(() => MockEventSource.latest.fail());
    await act(() => vi.advanceTimersByTimeAsync(1000));
    await open();
    expect(addToast).not.toHaveBeenCalled();
    rows["1"] = fetchFailed;
    await hideAndShow();
    act(forgetFailedAdds);
    expect(state("1")).toBeUndefined();
    expect(addToast).toHaveBeenCalledExactlyOnceWith(failure("1"));
  });

  it("says nothing after the user signed out during a lookup", async () => {
    serve({ "1": fetchFailed });
    const { unmount } = mount();
    acceptSeriesAdd("1", startSeriesAdd("1", "Alpha"), "1");
    act(() => MockEventSource.latest.open());
    unmount();
    await act(() => vi.advanceTimersByTimeAsync(10));
    expect(addToast).not.toHaveBeenCalled();
  });

  it("finds a failure that is not in the timeline", async () => {
    serve({
      "1": { Status: "Active", ComicName: "Fetch failed, try refreshing. (1)" },
    });
    mount();
    act(() => MockEventSource.latest.open());
    run(["1"]);
    await hideAndShow();
    expect(state("1")).toBe("failed");
    expect(addToast).toHaveBeenCalledExactlyOnceWith(failure("1"));
  });

  it("still tells of other trouble beside a failed add", async () => {
    serve({}, [
      narrative({ event_id: 12, status: "failed", subject_id: "2" }),
      { ...add("failed", "2"), event_id: 11 },
      narrative({ event_id: 10 }),
    ]);
    mount();
    act(() => MockEventSource.latest.open());
    run(["2"]);
    await hideAndShow();
    expect(addToast).toHaveBeenCalledTimes(2);
  });

  it("tells a failed refresh beside the failed add of the same series", async () => {
    serve({}, [
      {
        ...add("failed", "2"),
        activity: "refresh",
        event_id: 12,
      },
      { ...add("failed", "2"), event_id: 11 },
      narrative({ event_id: 10 }),
    ]);
    mount();
    act(() => MockEventSource.latest.open());
    run(["2"]);
    await hideAndShow();
    expect(addToast).toHaveBeenCalledTimes(2);
    expect(addToast).toHaveBeenCalledWith(failure("2"));
  });

  it("tells two missed failures of one series once", async () => {
    serve({}, [
      { ...add("failed", "2"), event_id: 12 },
      { ...add("failed", "2"), event_id: 11 },
      narrative({ event_id: 10 }),
    ]);
    mount();
    act(() => MockEventSource.latest.open());
    run(["2"]);
    await hideAndShow();
    expect(addToast).toHaveBeenCalledExactlyOnceWith(failure("2"));
  });

  it("takes reports of a server that counts from the start again", async () => {
    serve({}, []);
    mount();
    act(() => MockEventSource.latest.open());
    run(["1"]);
    act(() => MockEventSource.latest.emit("activity", add("failed", "1")));
    act(() => MockEventSource.latest.fail());
    await act(() => vi.advanceTimersByTimeAsync(1000));
    await open();
    run(["1"]);
    act(() =>
      MockEventSource.latest.emit("activity", {
        ...add("succeeded", "1"),
        event_id: 1,
        created_at: "2026-08-01T12:00:01+00:00",
      }),
    );
    expect(state("1")).toBe("added");
  });

  it("takes them also when the timeline can't be read", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json({}, { status: 503 })),
    );
    mount();
    act(() => MockEventSource.latest.open());
    act(() => MockEventSource.latest.emit("activity", add("failed", "1")));
    act(() => MockEventSource.latest.fail());
    await act(() => vi.advanceTimersByTimeAsync(1000));
    await open();
    run([]);
    startSeriesAdd("1", "Series 1");
    act(() =>
      MockEventSource.latest.emit("activity", {
        ...add("succeeded", "1"),
        event_id: 1,
        created_at: "2026-08-01T12:00:01+00:00",
      }),
    );
    expect(state("1")).toBe("added");
  });

  it("does not tell a failure again that it looked up", async () => {
    serve({ "1": fetchFailed });
    mount();
    act(() => MockEventSource.latest.open());
    run(["1"]);
    await hideAndShow();
    act(() => MockEventSource.latest.emit("activity", add("failed", "1")));
    expect(addToast).toHaveBeenCalledExactlyOnceWith(failure("1"));
  });

  it("lets no older report overrule a newer one", async () => {
    const failed = add("failed", "1");
    let answer = (_: Response) => {};
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: Request | URL | string) => {
        const url = input instanceof Request ? input.url : String(input);
        return url.includes("timeline")
          ? new Promise<Response>((resolve) => (answer = resolve))
          : Response.json({}, { status: 404 });
      }),
    );
    mount();
    act(() => MockEventSource.latest.open());
    run(["1"]);
    act(() => MockEventSource.latest.fail());
    await act(() => vi.advanceTimersByTimeAsync(1000));
    await open();
    act(() => MockEventSource.latest.emit("activity", failed));
    run(["1"]);
    act(() => MockEventSource.latest.emit("activity", add("succeeded", "1")));

    await act(async () => {
      answer(Response.json({ results: [failed, narrative({ event_id: 10 })] }));
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(state("1")).toBe("added");
    expect(addToast).toHaveBeenCalledExactlyOnceWith(failure("1"));
  });

  it("gives an add that begins after all a new time limit", async () => {
    serve({});
    mount();
    act(() => MockEventSource.latest.open());
    run(["1", "2"]);
    await hideAndShow();
    await act(() => vi.advanceTimersByTimeAsync(DOUBTFUL_ADD_MS));
    act(giveUpDoubtfulAdds);
    expect(state("1")).toBe("failed");

    act(() => MockEventSource.latest.emit("activity", add("started", "1")));
    act(giveUpDoubtfulAdds);
    expect(state("1")).toBe("adding");
  });

  it("follows a retry past the failure of the attempt before", () => {
    mount();
    act(() => MockEventSource.latest.open());
    run(["1"]);
    act(() => MockEventSource.latest.emit("activity", add("failed", "1")));
    expect(state("1")).toBe("failed");
    act(() => MockEventSource.latest.emit("activity", add("started", "1")));
    expect(state("1")).toBe("adding");
  });

  it("offers Add again after the server shut down", async () => {
    serve({});
    mount();
    act(() => MockEventSource.latest.open());
    run(["1"]);
    act(() => MockEventSource.latest.emit("shutdown", {}));
    act(() => window.dispatchEvent(new Event("focus")));
    await open();
    expect(state("1")).toBe("failed");
  });

  it.each([
    ["the first connection", false],
    ["an earlier one", true],
  ])("does not mistake a hidden tab for a loss of %s", async (_, wasOpen) => {
    serve({});
    mount();
    if (wasOpen) act(() => MockEventSource.latest.open());
    act(() => MockEventSource.latest.fail());
    await act(() => vi.advanceTimersByTimeAsync(1000));
    await open();
    run(["1"]);
    await hideAndShow();
    expect(state("1")).toBe("adding");
  });
});
