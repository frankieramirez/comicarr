import { describe, expect, it, vi } from "vitest";
import { QueryClientProvider } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import type { ReactNode } from "react";
import { server } from "../mocks/server";
import { createTestQueryClient, renderHook, waitFor } from "../test-utils";
import {
  useBulkDeleteSeries,
  useBulkPauseSeries,
  useDeleteSeries,
  usePauseSeries,
  useQueueIssue,
  useResumeSeries,
  useSeriesDetail,
  useSetIssueStatus,
  useUnqueueIssue,
} from "@/hooks/useSeries";
import { useBulkQueueIssues, useBulkUnqueueIssues } from "@/hooks/useQueue";

function invalidatedKeys(spy: ReturnType<typeof vi.spyOn>): string[] {
  return spy.mock.calls.map((call) => {
    const filters = call[0] as { queryKey?: readonly unknown[] };
    return (filters.queryKey ?? []).join("/");
  });
}

function wrapperFor(queryClient: ReturnType<typeof createTestQueryClient>) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
  };
}

describe("issue intent mutations stale every status view", () => {
  it("queue invalidates dashboard upcoming", async () => {
    const queryClient = createTestQueryClient();
    const spy = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useQueueIssue(), {
      wrapper: wrapperFor(queryClient),
    });
    await result.current.mutateAsync("iss-1");
    await waitFor(() => {
      expect(invalidatedKeys(spy)).toContain("dashboard/upcoming");
    });
  });

  it("unqueue invalidates dashboard upcoming", async () => {
    const queryClient = createTestQueryClient();
    const spy = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useUnqueueIssue(), {
      wrapper: wrapperFor(queryClient),
    });
    await result.current.mutateAsync("iss-1");
    await waitFor(() => {
      expect(invalidatedKeys(spy)).toContain("dashboard/upcoming");
    });
  });

  it("bulk queue invalidates dashboard upcoming", async () => {
    const queryClient = createTestQueryClient();
    const spy = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useBulkQueueIssues(), {
      wrapper: wrapperFor(queryClient),
    });
    await result.current.mutateAsync(["iss-1"]);
    await waitFor(() => {
      expect(invalidatedKeys(spy)).toContain("dashboard/upcoming");
    });
  });

  it("bulk unqueue invalidates dashboard upcoming", async () => {
    const queryClient = createTestQueryClient();
    const spy = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useBulkUnqueueIssues(), {
      wrapper: wrapperFor(queryClient),
    });
    await result.current.mutateAsync(["iss-1"]);
    await waitFor(() => {
      expect(invalidatedKeys(spy)).toContain("dashboard/upcoming");
    });
  });
});

describe("a series that is gone, paused or active again", () => {
  it.each([
    ["delete", () => useDeleteSeries(), "1"],
    ["bulk delete", () => useBulkDeleteSeries(), ["1"]],
    ["pause", () => usePauseSeries(), "1"],
    ["bulk pause", () => useBulkPauseSeries(), ["1"]],
    ["resume", () => useResumeSeries(), "1"],
  ])("%s stales Wanted, My releases and Home", async (_, useAction, input) => {
    server.use(
      http.all("/api/series/*", () =>
        HttpResponse.json({ success: true, results: [] }),
      ),
    );
    const queryClient = createTestQueryClient();
    const spy = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(useAction, {
      wrapper: wrapperFor(queryClient),
    });
    await (result.current.mutateAsync as (input: unknown) => Promise<unknown>)(
      input,
    );
    expect(invalidatedKeys(spy)).toEqual(
      expect.arrayContaining(["series", "wanted", "upcoming", "dashboard"]),
    );
  });
});

describe("a status save that got no answer", () => {
  /** The page of series 1, and a save that ends in `answer`. */
  async function save(answer: () => Response) {
    let reads = 0;
    server.use(
      http.put("/api/series/issues/:id/*", answer),
      http.get("/api/series/1", () => {
        reads += 1;
        return HttpResponse.json({ comic: {}, issues: [] });
      }),
    );
    const queryClient = createTestQueryClient();
    const { result } = renderHook(
      () => ({
        page: useSeriesDetail("1"),
        status: useSetIssueStatus(),
        queue: useQueueIssue(),
        skip: useUnqueueIssue(),
      }),
      { wrapper: wrapperFor(queryClient) },
    );
    await waitFor(() => expect(result.current.page.isSuccess).toBe(true));
    const { status, queue, skip } = result.current;
    return {
      reads: () => reads,
      page: () => queryClient.getQueryState(["series", "1"]),
      fail: async (which: "status" | "queue" | "skip") => {
        const run =
          which === "status"
            ? status.mutateAsync({ issueId: "i", status: "Skipped" })
            : { queue, skip }[which].mutateAsync("i");
        await expect(run).rejects.toThrow();
      },
    };
  }

  it.each(["status", "queue", "skip"] as const)(
    "reads the page again (%s)",
    async (which) => {
      const { fail, reads } = await save(() => HttpResponse.error());
      await fail(which);
      await waitFor(() => expect(reads()).toBe(2));
    },
  );

  it("leaves the open page alone while Comicarr is away", async () => {
    const { fail, reads, page } = await save(() => HttpResponse.error());
    server.use(http.get("/api/health", () => HttpResponse.error()));
    await fail("status");
    await waitFor(() => expect(page()?.isInvalidated).toBe(true));
    expect(reads()).toBe(1);
  });

  it("does not read again when Comicarr refused the change", async () => {
    const { fail, reads, page } = await save(() =>
      HttpResponse.json({ detail: "No room" }, { status: 409 }),
    );
    await fail("status");
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(reads()).toBe(1);
    expect(page()?.isInvalidated).toBe(false);
  });
});
