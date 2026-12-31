import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, renderHook } from "../test-utils";
import {
  QueryClient,
  QueryClientProvider,
  QueryObserver,
} from "@tanstack/react-query";
import type { ReactNode } from "react";
import { addEvent } from "../addEvent";
import { MockEventSource } from "../mocks/eventSource";
import { ACTIVITY_STATUS_QUERY_KEY } from "@/lib/activityKeys";
import {
  ACTIVITY_COALESCE_MS,
  ACTIVITY_REFRESHES,
  ACTIVITY_REFRESH_MS,
  CATCH_UP_LIMIT,
  ISSUE_REFRESHES,
  ISSUE_REFRESH_GAP_MS,
  ISSUE_REFRESH_MS,
  LIBRARY_IMPORT_MS,
  LIBRARY_REFRESH_MS,
} from "@/lib/activityLive";
import { SETTLE_MS } from "@/lib/pacedRefresh";
import { ApiError } from "@/lib/api";
import {
  acceptSeriesAdd,
  forgetSeriesAdds,
  getLastAttempt,
  startSearchVisit,
  startSeriesAdd,
  useSeriesAdd,
} from "@/lib/seriesAdds";
import type { TimelineEvent } from "@/components/activity/timeline/types";

const { addToast, removeToast } = vi.hoisted(() => ({
  addToast: vi.fn(() => "toast-1"),
  removeToast: vi.fn(),
}));
vi.mock("@/components/ui/toast", () => ({
  useToast: () => ({ addToast, removeToast }),
}));

const {
  HIDDEN_RELEASE_MS,
  MAX_RECONNECT_DELAY_MS,
  PROLONGED_LOSS_MS,
  PROXY_RELOAD_MS,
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
  removeToast.mockClear();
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
      "series",
      "series/names",
      "dashboard/library",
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

  describe("a tab whose session is over", () => {
    const PAGE = "/library/42";
    let location: { pathname: string; origin: string; reload: () => void };

    /** `session` answers the sign-in check, `page` a load of this page. */
    async function open(
      session: () => Response | Promise<Response>,
      page: () => Response = () => new Response("<html>"),
    ) {
      location = {
        pathname: PAGE,
        origin: window.location.origin,
        reload: vi.fn(),
      };
      vi.stubGlobal("location", location);
      vi.stubGlobal(
        "fetch",
        vi.fn(async (input: URL | string) => {
          if (String(input).includes("check-session")) return session();
          return input === location.pathname
            ? page()
            : Response.json({ status: "ok" });
        }),
      );
      mount();
      act(() => MockEventSource.latest.open());
      await act(() => vi.advanceTimersByTimeAsync(PROXY_RELOAD_MS));
    }

    async function failPoll(error: Error = new ApiError(401)) {
      await act(async () => {
        await queryClient
          .fetchQuery({
            queryKey: ["poll"],
            queryFn: () => Promise.reject(error),
          })
          .catch(() => {});
        await vi.advanceTimersByTimeAsync(5_000);
      });
    }

    async function refuseStream(times = 1) {
      for (let i = 0; i < times; i += 1) {
        act(refuse);
        await act(() => vi.advanceTimersByTimeAsync(2 ** i * 1_000));
      }
    }

    function type() {
      const field = document.body.appendChild(document.createElement("input"));
      field.dispatchEvent(new Event("input", { bubbles: true }));
      field.remove();
    }

    const signedOut = () =>
      Response.json({ success: true, authenticated: false });
    const status = (code: number) => () => new Response("", { status: code });
    const redirect = () => ({ type: "opaqueredirect", status: 0 }) as Response;

    it("is loaded again when the stream is refused", async () => {
      await open(signedOut);
      await refuseStream(3);
      expect(location.reload).toHaveBeenCalledTimes(1);
    });

    it.each([
      ["is refused", new ApiError(401)],
      ["is sent to a sign-in page elsewhere", new TypeError("Failed to fetch")],
      ["gets a sign-in page", new SyntaxError("Unexpected token <")],
    ])(
      "is loaded again when a request %s and the stream is open",
      async (_, error) => {
        await open(signedOut);
        await failPoll(error);
        await failPoll(error);
        expect(location.reload).toHaveBeenCalledTimes(1);
      },
    );

    it.each([
      ["a redirect", redirect],
      ["401", status(401)],
      ["403", status(403)],
    ])("is loaded again when a proxy answers %s", async (_, proxy) => {
      await open(proxy, proxy);
      await failPoll();
      expect(location.reload).toHaveBeenCalledTimes(1);
    });

    it("is not loaded again for a proxy that lets the page through", async () => {
      await open(status(403));
      await failPoll();
      await refuseStream(3);
      expect(location.reload).not.toHaveBeenCalled();
    });

    it("is not loaded again right after it was loaded", async () => {
      await open(status(403), status(403));
      act(() => cleanup());
      mount();
      await failPoll();
      expect(location.reload).not.toHaveBeenCalled();
      await act(() => vi.advanceTimersByTimeAsync(PROXY_RELOAD_MS));
      await failPoll();
      expect(location.reload).toHaveBeenCalledTimes(1);
    });

    it("keeps what the user typed, and says so until they sign in", async () => {
      let session = signedOut;
      await open(() => session());
      type();
      await failPoll();
      await failPoll();
      expect(location.reload).not.toHaveBeenCalled();
      expect(addToast).toHaveBeenCalledTimes(1);
      expect(addToast).toHaveBeenCalledWith(
        expect.objectContaining({ title: "You are signed out" }),
      );

      session = () => Response.json({ authenticated: true });
      window.dispatchEvent(new Event("focus"));
      await act(() => vi.advanceTimersByTimeAsync(0));
      expect(removeToast).toHaveBeenCalledExactlyOnceWith("toast-1");

      session = signedOut;
      location.pathname = "/library/43";
      await failPoll();
      expect(location.reload).toHaveBeenCalledTimes(1);
    });

    it.each([
      ["is not over", () => Response.json({ authenticated: true })],
      ["could not be checked", status(500)],
      ["could not be checked, Comicarr is away", status(502)],
      ["was checked by a proxy", () => new Response("<html>")],
      [
        "could not be asked for",
        () => Promise.reject(new TypeError("Failed to fetch")),
      ],
    ])("stays when the session %s", async (_, session) => {
      await open(session);
      await failPoll(new TypeError("Failed to fetch"));
      await refuseStream(3);
      expect(location.reload).not.toHaveBeenCalled();
      expect(addToast).not.toHaveBeenCalled();
    });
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

/** Put a page on the screen that answers with `data`; returns its reads. */
function watch(queryKey: string[], data: unknown = []) {
  const queryFn = vi.fn(() => Promise.resolve(data));
  const observer = new QueryObserver(queryClient, {
    queryKey,
    queryFn,
    staleTime: Infinity,
  });
  observer.subscribe(() => {});
  return queryFn;
}

describe("pages that show an issue", () => {
  let event_id = 100;
  const emit = async (partial: Partial<TimelineEvent> = {}, wait = 0) => {
    event_id += 1;
    act(() =>
      MockEventSource.latest.emit(
        "activity",
        narrative({ event_id, parent_series_id: "42", ...partial }),
      ),
    );
    await act(() => vi.advanceTimersByTimeAsync(wait));
  };

  async function open() {
    mount();
    act(() => MockEventSource.latest.open());
    await act(() => vi.advanceTimersByTimeAsync(0));
  }

  it("shows an import on its own pages at once, and leaves the others alone", async () => {
    const related = [
      watch(["series", "42"]),
      watch(["issue-detail", "42", "9001"]),
      watch(["upcoming"], [{ IssueID: "9001" }]),
      watch(["dashboard", "upcoming"], { releases: [{ IssueID: "9001" }] }),
      watch(["storyArcs", "a"], { issues: [{ IssueID: "9001" }] }),
    ];
    const unrelated = [
      watch(["series", "7"]),
      watch(["issue-detail", "42", "9002"]),
      watch(["storyArcs", "b"], { issues: [{ IssueID: "9002" }] }),
      // Asks ComicVine.
      watch(["storyArcs", "a", "missing"], { series: [] }),
    ];
    await open();

    await emit({}, ACTIVITY_COALESCE_MS);
    for (const read of related) expect(read).toHaveBeenCalledTimes(2);
    for (const read of unrelated) expect(read).toHaveBeenCalledTimes(1);
  });

  it("shows each of a few issues at once", async () => {
    const series = watch(["series", "42"]);
    await open();
    for (let i = 1; i <= ISSUE_REFRESHES; i += 1) {
      await emit({}, ISSUE_REFRESH_GAP_MS);
      expect(series).toHaveBeenCalledTimes(1 + i);
    }
  });

  it.each([
    ["50 events in 10 seconds", 50, 200, 6],
    ["100 imports, one every 2 seconds", 100, 2_000, 19],
    ["100 imports, one every 10 seconds", 100, 10_000, 72],
  ])("folds %s", async (_, count, gap, most) => {
    const series = watch(["series", "42"]);
    const list = watch(["series"]);
    await open();
    for (let i = 1; i < count; i += 1) await emit({}, gap);
    await emit();
    const beforeLast = series.mock.calls.length;
    await act(() => vi.advanceTimersByTimeAsync(ISSUE_REFRESH_MS));

    // Whatever was folded, the page is refetched after the last event.
    expect(series.mock.calls.length).toBeGreaterThan(beforeLast);
    expect(series.mock.calls.length - 1).toBeLessThanOrEqual(most);
    expect(list.mock.calls.length - 1).toBeLessThanOrEqual(most);
  });

  it("waits for a hidden tab to be looked at", async () => {
    serveTimeline([]);
    const series = watch(["series", "42"]);
    await open();
    await emit({}, ACTIVITY_COALESCE_MS);
    await emit();
    await show(true);
    await act(() => vi.advanceTimersByTimeAsync(ISSUE_REFRESH_GAP_MS * 3));
    expect(series).toHaveBeenCalledTimes(2);

    await show(false);
    expect(MockEventSource.instances).toHaveLength(1);
    expect(series).toHaveBeenCalledTimes(3);
  });

  it("refetches the library list less often in a long run", async () => {
    const list = watch(["series"]);
    const counts = watch(["dashboard", "library"]);
    await open();
    for (let i = 1; i < 500; i += 1) await emit({}, 1_000);
    await emit();
    expect(list.mock.calls.length - 1).toBeLessThanOrEqual(14);
    expect(counts.mock.calls.length - 1).toBeLessThanOrEqual(39);

    const beforeLast = list.mock.calls.length;
    await act(() =>
      vi.advanceTimersByTimeAsync(ACTIVITY_COALESCE_MS + SETTLE_MS),
    );
    expect(list).toHaveBeenCalledTimes(beforeLast + 1);

    // The next one on its own shows at once again.
    await act(() => vi.advanceTimersByTimeAsync(LIBRARY_IMPORT_MS));
    await emit({}, ACTIVITY_COALESCE_MS);
    expect(list).toHaveBeenCalledTimes(beforeLast + 2);
  });

  it("catches up after the connection was down", async () => {
    const series = watch(["series", "42"]);
    const other = watch(["series", "7"]);
    await open();
    await emit({ event_id: 10, subject_type: "run", activity: "search" });
    serveTimeline([
      narrative({ event_id: 11, parent_series_id: "42" }),
      narrative({ event_id: 10 }),
    ]);
    act(() => MockEventSource.latest.fail());
    await act(() => vi.advanceTimersByTimeAsync(1_000));
    expect(series).toHaveBeenCalledTimes(1);

    act(() => MockEventSource.latest.open());
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(series).toHaveBeenCalledTimes(2);
    // No event names it, but another device may have changed it meanwhile.
    expect(other).toHaveBeenCalledTimes(2);
  });
});

describe("a page that loads while something changes", () => {
  /** A first load whose answers are given by hand. */
  function load(queryKey: string[]) {
    const answers: ((data: unknown) => void)[] = [];
    new QueryObserver(queryClient, {
      queryKey,
      queryFn: () => new Promise((resolve) => answers.push(resolve)),
      staleTime: Infinity,
    }).subscribe(() => {});
    return answers;
  }

  it.each([
    [["series", "42"], 2],
    [["issue-detail", "42", "9001"], 2],
    [["wanted"], 2],
    [["upcoming"], 2],
    [["storyArcs", "a"], 2],
    [["activity", "in-flight"], 2],
    [["series", "7"], 1],
    // Asks Comic Vine.
    [["storyArcs", "a", "missing"], 1],
  ])("%j is read %d times", async (queryKey, reads) => {
    const answers = load(queryKey);
    mount();
    act(() => MockEventSource.latest.open());
    for (let event_id = 1; event_id <= 20; event_id += 1) {
      act(() =>
        MockEventSource.latest.emit(
          "activity",
          narrative({ event_id, parent_series_id: "42" }),
        ),
      );
      await act(() => vi.advanceTimersByTimeAsync(200));
    }
    await act(() => vi.advanceTimersByTimeAsync(1_000));
    expect(answers).toHaveLength(1);

    answers[0]({});
    await act(() => vi.advanceTimersByTimeAsync(1));
    expect(answers).toHaveLength(reads);
  });
});

describe("a change that no event tells", () => {
  async function leaveAndReturn(seconds = 6) {
    await show(true);
    await act(() => vi.advanceTimersByTimeAsync(seconds * 1_000));
    await show(false);
    act(() => MockEventSource.latest.open());
    await act(() => vi.advanceTimersByTimeAsync(0));
  }
  async function open() {
    serveTimeline([narrative({ event_id: 10 })]);
    mount();
    act(() => MockEventSource.latest.open());
    await act(() => vi.advanceTimersByTimeAsync(0));
  }

  it("is on the page after a return, without the large or outside reads", async () => {
    const pages = [
      ["series", "42"],
      ["wanted", "50"],
      ["issue-detail", "42", "9001"],
      ["upcoming", "current"],
      ["storyArcs", "a"],
    ].map((key) => watch(key, {}));
    const others = [
      ["series"],
      ["series", "names"],
      ["storyArcs", "a", "missing"],
      ["config"],
    ].map((key) => watch(key, {}));
    await open();
    await leaveAndReturn();

    for (const read of pages) expect(read).toHaveBeenCalledTimes(2);
    for (const read of others) expect(read).toHaveBeenCalledTimes(1);
  });

  it("is read when a page that was left is opened again", async () => {
    queryClient.setQueryData(["series", "42"], {});
    await open();
    await leaveAndReturn();
    expect(queryClient.getQueryState(["series", "42"])?.isInvalidated).toBe(
      true,
    );
  });

  it("does not overwrite a change that is being saved", async () => {
    const arc = watch(["storyArcs", "a"], {});
    await open();
    void queryClient
      .getMutationCache()
      .build(queryClient, { mutationFn: () => new Promise(() => {}) })
      .execute(undefined);
    await leaveAndReturn();
    expect(arc).toHaveBeenCalledTimes(1);
  });

  it("costs a tab that is switched all the time a read every so often", async () => {
    const page = watch(["series", "42"], {});
    await open();
    for (let i = 0; i < 100; i += 1) await leaveAndReturn(6);
    const most = ISSUE_REFRESHES + (100 * 6_000) / ISSUE_REFRESH_MS;
    expect(page.mock.calls.length - 1).toBeGreaterThan(ISSUE_REFRESHES);
    expect(page.mock.calls.length - 1).toBeLessThanOrEqual(most + 1);
  });
});

describe("a long run of events", () => {
  const run = async (count: number, gap: number) => {
    for (let i = 1; i <= count; i += 1) {
      act(() =>
        MockEventSource.latest.emit("activity", narrative({ event_id: i })),
      );
      await act(() => vi.advanceTimersByTimeAsync(gap));
    }
  };
  const mounted = async () => {
    mount();
    act(() => MockEventSource.latest.open());
    await act(() => vi.advanceTimersByTimeAsync(0));
  };

  it("asks for the activity surfaces and Wanted at a steady pace", async () => {
    const read = [watch(["activity", "status"]), watch(["wanted"])];
    await mounted();
    await run(500, 100);
    await act(() => vi.advanceTimersByTimeAsync(ACTIVITY_REFRESH_MS));
    const most = ACTIVITY_REFRESHES + 50_000 / ACTIVITY_REFRESH_MS + 2;
    for (const query of read) {
      expect(query.mock.calls.length - 1).toBeGreaterThan(ACTIVITY_REFRESHES);
      expect(query.mock.calls.length - 1).toBeLessThanOrEqual(most);
    }
  });

  it("waits for a slow answer instead of asking again before it arrives", async () => {
    const answers: (() => void)[] = [];
    const wanted = watch(["wanted"]);
    await mounted();
    wanted.mockImplementation(
      () => new Promise((resolve) => answers.push(() => resolve([]))),
    );

    await run(20, 200);
    expect(answers).toHaveLength(1);

    await act(async () => answers[0]());
    // Then once more for the rest, after a rest as long as the answer took.
    expect(answers).toHaveLength(1);
    await act(() => vi.advanceTimersByTimeAsync(4_000));
    expect(answers).toHaveLength(2);
  });

  it("asks for nothing in a hidden tab until it is shown", async () => {
    serveTimeline([]);
    const status = watch(["activity", "status"]);
    const list = watch(["series"]);
    await mounted();
    await show(true);
    act(() => MockEventSource.latest.emit("activity", seriesEvent(1, "42")));
    await act(() => vi.advanceTimersByTimeAsync(LIBRARY_REFRESH_MS));
    for (const query of [status, list]) expect(query).toHaveBeenCalledTimes(1);

    await show(false);
    for (const query of [status, list]) expect(query).toHaveBeenCalledTimes(2);
  });
});

describe("library list", () => {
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

  /** A mounted status query: open trouble before the tab was left, and after. */
  function watchAttention(before: number, after: number) {
    const observer = new QueryObserver(queryClient, {
      queryKey: ACTIVITY_STATUS_QUERY_KEY,
      queryFn: () =>
        Promise.resolve({
          in_flight: 0,
          recovery_pending: 0,
          attention: MockEventSource.instances.length > 1 ? after : before,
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
  const state = (id: string) =>
    renderHook(() => useSeriesAdd(id)).result.current?.state;
  const emit = (event: TimelineEvent) =>
    act(() => MockEventSource.latest.emit("activity", event));
  const seen = narrative({ event_id: 10 });
  const failure = (id: string) => ({
    type: "error",
    title: "Failed to Add Series",
    description: `Couldn't add Series ${id}`,
  });

  /** What the server answers for each series, and its timeline, newest first. */
  const answers: Record<string, object | Promise<object>> = {};
  let timeline: TimelineEvent[] | Promise<TimelineEvent[]> = [];

  beforeEach(() => {
    for (const id of Object.keys(answers)) delete answers[id];
    timeline = [seen];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: Request | URL | string, init?: RequestInit) => {
        const url = input instanceof Request ? input.url : String(input);
        if (url.includes("timeline")) {
          return Response.json({ results: await timeline });
        }
        const id = /series\/(.+)\/add-status/.exec(url)?.[1];
        const isGivenUp = new Promise((_, reject) =>
          init?.signal?.addEventListener("abort", reject),
        );
        const answer = id && (await Promise.race([answers[id], isGivenUp]));
        return Response.json(answer || {}, { status: answer ? 200 : 503 });
      }),
    );
    mount();
    act(() => MockEventSource.latest.open());
    emit(seen);
  });

  /** Click Add, and let the server accept it. */
  function run(...ids: string[]) {
    for (const id of ids) {
      answers[id] ??= { status: "adding" };
      void acceptSeriesAdd(id, startSeriesAdd(id, `Series ${id}`), id);
    }
  }

  const settle = () => act(() => vi.advanceTimersByTimeAsync(10));

  async function open() {
    act(() => MockEventSource.latest.open());
    await settle();
  }

  async function loseConnection() {
    act(() => MockEventSource.latest.fail());
    await act(() => vi.advanceTimersByTimeAsync(5000));
    await open();
  }

  async function hideAndShow() {
    await show(true);
    await act(() => vi.advanceTimersByTimeAsync(HIDDEN_RELEASE_MS));
    await show(false);
    await open();
  }

  /** The user has seen to the trouble: the next one is told again. */
  function clearTrouble() {
    for (const attention of [1, 0]) {
      act(() => {
        vi.advanceTimersByTime(1000);
        queryClient.setQueryData(ACTIVITY_STATUS_QUERY_KEY, { attention });
      });
    }
  }

  it("settles them and names the one that failed", () => {
    run("1", "2");
    emit(addEvent("1", "succeeded"));
    emit(addEvent("2", "failed"));
    expect(["1", "2"].map(state)).toEqual(["added", "failed"]);
    // Once, not also as "Needs attention".
    expect(addToast).toHaveBeenCalledExactlyOnceWith(failure("2"));
  });

  it.each([
    ["a lost connection", loseConnection],
    ["a hidden tab", hideAndShow],
  ])("asks for the running ones after %s", async (_, away) => {
    run("1", "2", "3", "4");
    answers["1"] = { status: "added" };
    answers["2"] = { status: "failed", event: addEvent("2", "failed") };
    answers["4"] = { status: "missing" };
    await away();
    expect(["1", "2", "3", "4"].map(state)).toEqual([
      "added",
      "failed",
      "adding",
      "unknown",
    ]);
    expect(addToast).toHaveBeenCalledExactlyOnceWith(failure("2"));

    // Opening the Search page again changes nothing for those without an end.
    act(startSearchVisit);
    expect(["2", "3", "4"].map(state)).toEqual([
      undefined,
      "adding",
      "unknown",
    ]);
    emit(addEvent("3", "succeeded"));
    emit(addEvent("4", "started"));
    expect(["3", "4"].map(state)).toEqual(["added", "adding"]);
  });

  it("asks for one that finished before the stream first opened", async () => {
    cleanup();
    mount();
    run("1");
    answers["1"] = { status: "added" };
    await open();
    expect(state("1")).toBe("added");
  });

  it("offers Add again when the server does not answer, and asks later", async () => {
    run("1", "2");
    answers["1"] = new Promise(() => {});
    answers["2"] = { status: "failed", event: addEvent("2", "failed") };
    await loseConnection();
    // One slow answer keeps no other message back.
    expect(addToast).toHaveBeenCalledExactlyOnceWith(failure("2"));
    expect(state("1")).toBe("adding");
    await act(() => vi.advanceTimersByTimeAsync(30_000));
    expect(state("1")).toBe("unknown");
    answers["1"] = { status: "adding" };
    await loseConnection();
    expect(state("1")).toBe("adding");
  });

  it("tells a failure once, however it is heard", async () => {
    const failed = addEvent("1", "failed");
    run("1");
    answers["1"] = { status: "failed", event: failed };
    timeline = [failed, seen];
    await loseConnection();
    emit(failed);
    await loseConnection();
    expect(state("1")).toBe("failed");
    expect(addToast).toHaveBeenCalledExactlyOnceWith(failure("1"));
  });

  it("does not take an old failure for the retry", async () => {
    const failed = addEvent("1", "failed");
    let read = (_: TimelineEvent[]) => {};
    run("1");
    answers["1"] = { status: "missing" };
    timeline = new Promise((resolve) => (read = resolve));
    await loseConnection();
    // The user tries again before the timeline answers.
    run("1");
    await act(async () => {
      read([failed, seen]);
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(state("1")).toBe("adding");
    expect(addToast).not.toHaveBeenCalled();
  });

  it.each([
    ["failed", "failed"],
    ["succeeded", "added"],
  ] as const)(
    "takes the live report of an add that began after the timeline was asked: %s",
    async (status, expected) => {
      const end = addEvent("1", status);
      let read = (_: TimelineEvent[]) => {};
      timeline = new Promise((resolve) => (read = resolve));
      await loseConnection();
      run("1");
      await act(async () => {
        read([end, seen]);
        await vi.advanceTimersByTimeAsync(10);
      });
      emit(end);
      expect(state("1")).toBe(expected);
      expect(addToast).toHaveBeenCalledTimes(status === "failed" ? 1 : 0);
    },
  );

  it("lets no request without an answer overrule a later one", async () => {
    run("1");
    answers["1"] = new Promise(() => {});
    await loseConnection();
    answers["1"] = { status: "adding" };
    await loseConnection();
    await act(() => vi.advanceTimersByTimeAsync(30_000));
    expect(state("1")).toBe("adding");
  });

  it("lets no late answer overrule a start or a later answer", async () => {
    const late: ((answer: object) => void)[] = [];
    const hold = (id: string) =>
      (answers[id] = new Promise((resolve) => late.push(resolve)));
    run("1", "2", "3");
    for (const id of ["1", "2", "3"]) hold(id);
    await loseConnection();
    emit(addEvent("1", "started"));
    answers["1"] = { status: "adding" };
    answers["2"] = { status: "missing" };
    answers["3"] = { status: "adding" };
    await loseConnection();
    expect(["2", "3"].map(state)).toEqual(["unknown", "adding"]);
    late[0]({ status: "missing" });
    late[1]({ status: "adding" });
    late[2]({ status: "failed", event: addEvent("3", "failed") });
    await settle();
    expect(["1", "2", "3"].map(state)).toEqual(["adding", "unknown", "failed"]);
  });

  it("tells the failure of a retry by a missed report", async () => {
    run("1");
    emit(addEvent("1", "failed"));
    run("1");
    answers["1"] = { status: "failed", event: addEvent("1", "failed") };
    await loseConnection();
    expect(state("1")).toBe("failed");
    expect(addToast).toHaveBeenCalledTimes(2);
  });

  it("tells a later failure of a series that failed before", async () => {
    run("1");
    answers["1"] = { status: "failed", event: addEvent("1", "failed") };
    await loseConnection();
    clearTrouble();
    // Added again elsewhere, whether or not it was deleted here.
    emit(addEvent("1", "failed"));
    expect(addToast).toHaveBeenCalledTimes(2);
    act(() => forgetSeriesAdds(["1"]));
    clearTrouble();
    emit(addEvent("1", "failed"));
    expect(addToast).toHaveBeenCalledTimes(3);
  });

  it("tells a failure once that a late deletion answer overtakes", async () => {
    const until = getLastAttempt();
    const failed = addEvent("1", "failed");
    run("1");
    answers["1"] = { status: "failed", event: failed };
    await loseConnection();
    act(() => forgetSeriesAdds(["1"], until));
    emit(failed);
    expect(state("1")).toBe("failed");
    expect(addToast).toHaveBeenCalledExactlyOnceWith(failure("1"));
  });

  it("tells one failure of a series added from two results", async () => {
    run("1");
    void acceptSeriesAdd("other", startSeriesAdd("other", "Series 1"), "1");
    answers["1"] = { status: "failed", event: addEvent("1", "failed") };
    await loseConnection();
    expect(["1", "other"].map(state)).toEqual(["failed", "failed"]);
    expect(addToast).toHaveBeenCalledExactlyOnceWith(failure("1"));
  });

  it("notes an early failure that it told", async () => {
    const failed = addEvent("7", "failed");
    const attempt = startSeriesAdd("metron-7", "Alpha");
    emit(failed);
    expect(addToast).toHaveBeenCalledTimes(1);
    answers["7"] = { status: "failed", event: failed };
    const accepted = await acceptSeriesAdd("metron-7", attempt, "7");
    expect(accepted).toMatchObject({ state: "failed", isNews: false });
  });

  it("tells Discover of an end that a newer start overtook", async () => {
    const heard: string[] = [];
    const note = (event: Event) =>
      heard.push(JSON.parse((event as CustomEvent<string>).detail).status);
    window.addEventListener("comic-added", note);
    const failed = addEvent("1", "failed");
    const started = addEvent("1", "started");
    let read = (_: TimelineEvent[]) => {};
    timeline = new Promise((resolve) => (read = resolve));
    await loseConnection();
    emit(started);
    await act(async () => {
      read([started, failed, seen]);
      await vi.advanceTimersByTimeAsync(10);
    });
    window.removeEventListener("comic-added", note);
    expect(heard).toContain("failure");
  });

  it("lets no older report overrule a newer one", async () => {
    const failed = addEvent("1", "failed");
    let read = (_: TimelineEvent[]) => {};
    run("1");
    timeline = new Promise((resolve) => (read = resolve));
    await loseConnection();
    emit(failed);
    emit(addEvent("1", "succeeded"));
    await act(async () => {
      read([failed, seen]);
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(state("1")).toBe("added");
    expect(addToast).toHaveBeenCalledExactlyOnceWith(failure("1"));
  });

  it("says nothing after the user signed out before the answer", async () => {
    run("1");
    answers["1"] = { status: "failed", event: addEvent("1", "failed") };
    act(() => MockEventSource.latest.fail());
    await act(() => vi.advanceTimersByTimeAsync(5000));
    act(() => MockEventSource.latest.open());
    cleanup();
    await settle();
    expect(addToast).not.toHaveBeenCalled();
  });

  it.each([
    ["refresh", "issue"],
    ["refresh", "series"],
    ["add", "arc"],
  ])(
    "still tells of a failed %s of an %s with the same ID beside a failed add",
    async (activity, subject_type) => {
      const failed = addEvent("2", "failed");
      const other = {
        ...addEvent("2", "failed"),
        activity,
        subject_type,
      } as TimelineEvent;
      run("2");
      timeline = [other, failed, seen];
      await loseConnection();
      expect(addToast).toHaveBeenCalledTimes(2);
      expect(addToast).toHaveBeenCalledWith(failure("2"));
    },
  );

  it("tells two missed failures of one series once", async () => {
    const failed = [addEvent("2", "failed"), addEvent("2", "failed")];
    run("2");
    timeline = [failed[1], failed[0], seen];
    await loseConnection();
    expect(addToast).toHaveBeenCalledExactlyOnceWith(failure("2"));
  });

  it("takes reports of a server that counts from the start again", async () => {
    run("1");
    emit(addEvent("1", "failed"));
    timeline = [];
    run("1");
    await loseConnection();
    emit({
      ...addEvent("1", "succeeded"),
      event_id: 1,
      created_at: "2026-08-01T12:00:01+00:00",
    });
    expect(state("1")).toBe("added");
  });
});
