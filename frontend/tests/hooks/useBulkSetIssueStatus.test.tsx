import { describe, expect, it } from "vitest";
import { http, HttpResponse } from "msw";
import { server } from "../mocks/server";
import { createAllProviders, renderHook } from "../test-utils";
import { useBulkSetIssueStatus } from "@/hooks/useSeries";

interface BulkBody {
  ids: string[];
  status: string;
  entity_type?: string;
}

function captureRequests(respond?: (body: BulkBody) => Response | undefined) {
  const bodies: BulkBody[] = [];
  server.use(
    http.post("/api/series/issues/bulk-status", async ({ request }) => {
      const body = (await request.json()) as BulkBody;
      bodies.push(body);
      return (
        respond?.(body) ??
        HttpResponse.json({
          results: body.ids.map((id) => ({ id, success: true })),
        })
      );
    }),
  );
  return bodies;
}

const renderBulk = () =>
  renderHook(() => useBulkSetIssueStatus(), { wrapper: createAllProviders() });

const issues = (n: number) =>
  Array.from({ length: n }, (_, i) => ({ issueId: `i${i}`, annual: false }));

describe("useBulkSetIssueStatus", () => {
  it("sends 250 issues in three requests of at most 100", async () => {
    const bodies = captureRequests();
    const { result } = renderBulk();

    const outcome = await result.current.mutateAsync({
      targets: issues(250),
      status: "Skipped",
    });

    expect(bodies.map((body) => body.ids.length)).toEqual([100, 100, 50]);
    expect(bodies[0]).toMatchObject({
      status: "Skipped",
      entity_type: "issue",
    });
    expect(outcome.succeeded).toHaveLength(250);
    expect(outcome.failed).toEqual([]);
  });

  it("asks for issues and annuals apart, even when they share an id", async () => {
    const bodies = captureRequests();
    const { result } = renderBulk();

    const outcome = await result.current.mutateAsync({
      targets: [
        { issueId: "7", annual: true },
        { issueId: "7", annual: false },
        { issueId: "7", annual: false },
        { issueId: "8" },
      ],
      status: "Wanted",
    });

    expect(bodies).toEqual([
      { ids: ["7"], status: "Wanted", entity_type: "issue" },
      { ids: ["7"], status: "Wanted", entity_type: "annual" },
      { ids: ["8"], status: "Wanted" },
    ]);
    expect(outcome.succeeded).toEqual(["issue:7", "annual:7", "issue:8"]);
  });

  it("reports the ids of a request that failed and applies the rest", async () => {
    captureRequests(({ ids }) =>
      ids.includes("i100") ? HttpResponse.error() : undefined,
    );
    const { result } = renderBulk();

    const outcome = await result.current.mutateAsync({
      targets: issues(250),
      status: "Skipped",
    });

    expect(outcome.succeeded).toHaveLength(150);
    expect(outcome.failed.map(({ id }) => id)).toEqual(
      Array.from({ length: 100 }, (_, i) => `issue:i${i + 100}`),
    );
    expect(outcome.failed[0].error).toBe("Failed to fetch");
  });

  it("reports one unknown id without failing its neighbours", async () => {
    captureRequests(({ ids }) =>
      HttpResponse.json({
        results: ids.map((id) =>
          id === "i1"
            ? { id, success: false, error: "Issue not found: i1" }
            : { id, success: true },
        ),
      }),
    );
    const { result } = renderBulk();

    const outcome = await result.current.mutateAsync({
      targets: issues(3),
      status: "Skipped",
    });

    expect(outcome).toEqual({
      succeeded: ["issue:i0", "issue:i2"],
      failed: [{ id: "issue:i1", error: "Issue not found: i1" }],
    });
  });
});
