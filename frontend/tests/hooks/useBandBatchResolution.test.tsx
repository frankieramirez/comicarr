import { afterEach, describe, expect, it, vi } from "vitest";
import { http, HttpResponse } from "msw";
import { server } from "../mocks/server";
import {
  act,
  createAllProviders,
  createTestQueryClient,
  renderHook,
  waitFor,
} from "../test-utils";
import {
  BandBatchError,
  BandBatchInterruptedError,
  useBandBatchResolution,
  useBandBatchRun,
} from "@/hooks/useActivity";
import { ACTIVITY_BAND_QUERY_KEY } from "@/lib/activityKeys";

const CAP = 25;

interface ResolveBody {
  action: string;
  release_keys: string[];
}

const keys = (n: number) => Array.from({ length: n }, (_, i) => `rk-${i}`);

/** Answers like the server: at most 25 rows, 409 when it changed none. */
function answer(body: ResolveBody, refused: Set<string> = new Set()) {
  const taken = body.release_keys.slice(0, CAP);
  const results = taken.map((release_key) =>
    refused.has(release_key)
      ? { release_key, ok: false, problem: "already_resolved" }
      : { release_key, ok: true, status: "ignored" },
  );
  const succeeded = results.filter((row) => row.ok).length;
  return HttpResponse.json(
    {
      success: succeeded > 0,
      partial: succeeded > 0 && succeeded < taken.length,
      action: body.action,
      requested: body.release_keys.length,
      processed: taken.length,
      succeeded,
      failed: taken.length - succeeded,
      capped: body.release_keys.length > CAP,
      skipped_for_cap: body.release_keys.length - taken.length,
      cap: CAP,
      results,
      ...(succeeded ? {} : { error: "No rows could be resolved" }),
    },
    { status: succeeded ? 200 : 409 },
  );
}

function capture(
  respond: (body: ResolveBody, request: number) => Response = (body) =>
    answer(body),
) {
  const bodies: ResolveBody[] = [];
  server.use(
    http.post("/api/attention/resolve", async ({ request }) => {
      const body = (await request.json()) as ResolveBody;
      bodies.push(body);
      return respond(body, bodies.length);
    }),
  );
  return bodies;
}

function renderBatch() {
  const queryClient = createTestQueryClient();
  const invalidate = vi.spyOn(queryClient, "invalidateQueries");
  const view = renderHook(
    () => ({ batch: useBandBatchResolution(), run: useBandBatchRun() }),
    { wrapper: createAllProviders({ queryClient }) },
  );
  const start = (action: "stop_wanting" | "retry", releaseKeys: string[]) => {
    let outcome!: Promise<unknown>;
    act(() => {
      outcome = view.result.current.batch
        .mutateAsync({ action, releaseKeys })
        .catch((error: unknown) => error);
    });
    return outcome;
  };
  return { ...view, invalidate, start };
}

afterEach(() => vi.restoreAllMocks());

describe("useBandBatchResolution", () => {
  it("stops wanting every row, 25 per request, and adds the counts up", async () => {
    const bodies = capture();
    const { start } = renderBatch();

    const result = await start("stop_wanting", keys(60));

    expect(bodies.map((body) => body.release_keys.length)).toEqual([
      25, 25, 10,
    ]);
    expect(bodies.flatMap((body) => body.release_keys)).toEqual(keys(60));
    expect(result).toMatchObject({
      success: true,
      partial: false,
      processed: 60,
      succeeded: 60,
      failed: 0,
      capped: false,
      skipped_for_cap: 0,
    });
  });

  it("leaves the cap to the server for actions that start searches", async () => {
    const bodies = capture();
    const { start } = renderBatch();

    const result = await start("retry", keys(60));

    expect(bodies).toHaveLength(1);
    expect(result).toMatchObject({
      processed: 25,
      capped: true,
      skipped_for_cap: 35,
    });
  });

  it("goes on past rows that someone else resolved meanwhile", async () => {
    // The whole second request is refused, which the server answers with 409.
    const refused = new Set(keys(60).slice(25, 50));
    const bodies = capture((body) => answer(body, refused));
    const { start } = renderBatch();

    const result = await start("stop_wanting", keys(60));

    expect(bodies).toHaveLength(3);
    expect(result).toMatchObject({
      success: true,
      partial: true,
      succeeded: 35,
      failed: 25,
    });
  });

  it("reports every row when all of them were refused", async () => {
    capture((body) => answer(body, new Set(keys(60))));
    const { start } = renderBatch();

    const error = await start("stop_wanting", keys(60));

    expect(error).toBeInstanceOf(BandBatchError);
    expect((error as BandBatchError).result).toMatchObject({
      success: false,
      failed: 60,
    });
    expect((error as BandBatchError).result.results).toHaveLength(60);
  });

  it("keeps the counts when the connection breaks, stops, and refreshes the list", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const bodies = capture((body, request) =>
      request === 3 ? HttpResponse.error() : answer(body),
    );
    const { start, invalidate } = renderBatch();

    const error = await start("stop_wanting", keys(110));

    expect(bodies).toHaveLength(3);
    expect(error).toBeInstanceOf(BandBatchInterruptedError);
    const interrupted = error as BandBatchInterruptedError;
    expect(interrupted.result.succeeded).toBe(50);
    expect(interrupted.result.results.map((row) => row.release_key)).toEqual(
      keys(50),
    );
    expect(interrupted.left).toBe(60);
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ACTIVITY_BAND_QUERY_KEY,
    });
  });

  it("does not wait for good on a connection that died without an error", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    vi.useFakeTimers();
    try {
      vi.spyOn(globalThis, "fetch").mockImplementation(
        (_url, init) =>
          new Promise((_resolve, reject) => {
            init?.signal?.addEventListener("abort", () =>
              reject(new DOMException("Aborted", "AbortError")),
            );
          }),
      );
      const { start } = renderBatch();
      const outcome = start("stop_wanting", ["rk-1"]);
      await vi.advanceTimersByTimeAsync(60_000);

      expect((await outcome) as Error).toMatchObject({
        message: "The server took more than 60 seconds to answer. Try again.",
      });
    } finally {
      vi.useRealTimers();
    }
  });

  it("reports its progress and is busy until the last answer", async () => {
    const open: (() => void)[] = [];
    server.use(
      http.post("/api/attention/resolve", async ({ request }) => {
        const body = (await request.json()) as ResolveBody;
        await new Promise<void>((resolve) => open.push(resolve));
        return answer(body);
      }),
    );
    const { result, start } = renderBatch();
    const outcome = start("stop_wanting", keys(30));

    expect(result.current.run.isRunning()).toBe(true);
    await waitFor(() =>
      expect(result.current.run).toMatchObject({
        busy: true,
        progress: { done: 0, total: 30, stopping: false },
      }),
    );
    await waitFor(() => expect(open).toHaveLength(1));
    open[0]();
    await waitFor(() =>
      expect(result.current.run.progress).toMatchObject({
        done: 25,
        total: 30,
      }),
    );
    await waitFor(() => expect(open).toHaveLength(2));
    open[1]();
    await outcome;
    await waitFor(() =>
      expect(result.current.run).toMatchObject({ busy: false, progress: null }),
    );
  });

  it("stops after the request on its way when the user asks for it", async () => {
    const open: (() => void)[] = [];
    server.use(
      http.post("/api/attention/resolve", async ({ request }) => {
        const body = (await request.json()) as ResolveBody;
        await new Promise<void>((resolve) => open.push(resolve));
        return answer(body);
      }),
    );
    const { result, start } = renderBatch();
    const outcome = start("stop_wanting", keys(80));
    await waitFor(() => expect(open).toHaveLength(1));

    act(() => void result.current.run.stop());
    await waitFor(() =>
      expect(result.current.run.progress).toMatchObject({ stopping: true }),
    );
    open[0]();
    const error = (await outcome) as BandBatchInterruptedError;

    expect(open).toHaveLength(1);
    expect(error).toBeInstanceOf(BandBatchInterruptedError);
    expect(error).toMatchObject({
      left: 55,
      cause: null,
      result: { succeeded: 25 },
    });

    // A stop that comes too late, or none running, does not reach the next run.
    act(() => void result.current.run.stop());
    capture();
    expect(await start("stop_wanting", keys(30))).toMatchObject({
      succeeded: 30,
    });
  });
});
