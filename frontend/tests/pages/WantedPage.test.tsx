import { describe, expect, it } from "vitest";
import userEvent from "@testing-library/user-event";
import { waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { Link, useNavigate } from "react-router-dom";
import { server } from "../mocks/server";
import { render, screen } from "../test-utils";
import WantedPage from "@/pages/WantedPage";

function renderWantedWithForceResult(result: Record<string, unknown>) {
  server.use(
    // By series (the default view), "Search now" sits in the pacing banner.
    http.get("/api/wanted/series", () =>
      HttpResponse.json({
        series: [],
        counts: { all: 1, not_found: 0, searching: 0, queued: 1 },
        pacing: {
          state: "checking",
          total: 1,
          checked: 0,
          waiting: 1,
          per_hour: 750,
          measured: false,
          per_pass: 250,
          interval_minutes: 20,
          finishes_in_hours: 0.1,
          next_pass_at: null,
          new_issue_days: 14,
          older_search_days: 7,
          search_interval_minutes: 1440,
          next_search_at: null,
          indexers: 2,
        },
        pagination: { total: 0, limit: 50, offset: 0, has_more: false },
      }),
    ),
    http.post("/api/search/force", () => HttpResponse.json(result)),
  );
  return render(<WantedPage />);
}

/** Click "Search now", then the same verb in the confirmation dialog. */
async function forceSearch(user: ReturnType<typeof userEvent.setup>) {
  await user.click(await screen.findByRole("button", { name: /search now/i }));
  const dialog = await screen.findByRole("alertdialog");
  await user.click(within(dialog).getByRole("button", { name: "Search now" }));
}

function sagaIssue(
  id: string,
  number: string,
  acquisition?: {
    state: string | null;
    attempt_count: number;
    reason?: string | null;
    run_id?: string | null;
  } | null,
) {
  return {
    IssueID: id,
    ComicID: "comic-saga",
    ComicName: "Saga",
    Issue_Number: number,
    IssueDate: "2020-01-01",
    Status: "Wanted",
    DateAdded: "2026-01-01",
    acquisition: acquisition === undefined ? null : acquisition,
  };
}

describe("WantedPage", () => {
  it("reports an accepted force search with its accepted issue count", async () => {
    const user = userEvent.setup();
    renderWantedWithForceResult({
      success: true,
      status: "accepted",
      run_id: "run-123",
      accepted: 3,
      message: "Search initiated for wanted issues",
    });

    await forceSearch(user);

    expect(
      await screen.findByText(
        "Search accepted — 3 wanted issues queued. Run run-123.",
      ),
    ).toBeTruthy();
  });

  it("reports a completed no-match search without presenting it as a failure", async () => {
    const user = userEvent.setup();
    renderWantedWithForceResult({
      success: true,
      status: "no_match",
      run_id: "run-no-match",
      accepted: 0,
      message: "No eligible wanted issues found",
    });

    await forceSearch(user);

    expect(
      await screen.findByText(
        "No eligible wanted issues found. Run run-no-match.",
      ),
    ).toBeTruthy();
    expect(screen.getByText("Nothing to search")).toBeTruthy();
    expect(
      screen.queryByText(
        "Search accepted — 0 wanted issues queued. Run run-no-match.",
      ),
    ).toBeNull();
  });

  it("reports a blocked force search without a success toast", async () => {
    const user = userEvent.setup();
    renderWantedWithForceResult({
      success: false,
      status: "blocked",
      message: "Search blocked: no complete acquisition route is ready",
    });

    await forceSearch(user);

    expect(
      await screen.findByText(
        "Search blocked: no complete acquisition route is ready",
      ),
    ).toBeTruthy();
    expect(
      screen.queryByText(
        "Search accepted — 3 wanted issues queued. Run run-123.",
      ),
    ).toBeNull();
  });

  it("reports a partially accepted force search without claiming full success", async () => {
    const user = userEvent.setup();
    renderWantedWithForceResult({
      success: true,
      status: "partial",
      run_id: "run-partial",
      accepted: 2,
      message: "Search queued 2 Wanted issues; 1 could not be queued",
    });

    await forceSearch(user);

    expect(await screen.findByText("Search partially accepted")).toBeTruthy();
    expect(
      screen.getByText(
        "Search queued 2 Wanted issues; 1 could not be queued. Run run-partial.",
      ),
    ).toBeTruthy();
  });

  it("reports a failed force search distinctly", async () => {
    const user = userEvent.setup();
    renderWantedWithForceResult({
      success: false,
      status: "failed",
      message: "Search failed to start",
    });

    await forceSearch(user);

    expect(await screen.findByText("Search failed to start")).toBeTruthy();
    expect(
      screen.queryByText(
        "Search accepted — 3 wanted issues queued. Run run-123.",
      ),
    ).toBeNull();
  });

  /**
   * #490: Wanted rows show live-sticky acquisition copy from the latest run
   * item — never searched / searching… / no match · N tries — without a
   * countdown or progress percent.
   */
  it("renders live-sticky acquisition annotations from the API payload", async () => {
    server.use(
      http.get("/api/wanted", () =>
        HttpResponse.json({
          issues: [
            sagaIssue("saga-never", "1", null),
            sagaIssue("saga-live", "2", {
              state: "running",
              attempt_count: 1,
              run_id: "run-live",
            }),
            sagaIssue("saga-sticky", "3", {
              state: "no_match",
              attempt_count: 3,
              run_id: "run-old",
              reason: "providers empty",
            }),
          ],
          pagination: {
            total: 3,
            limit: 50,
            offset: 0,
            has_more: false,
          },
        }),
      ),
    );

    render(<WantedPage />, {
      useMemoryRouter: true,
      route: "/wanted?view=issue",
    });

    expect(await screen.findByText("never searched")).toBeTruthy();
    expect(screen.getByText("searching…")).toBeTruthy();
    expect(screen.getByText("no match · 3 tries")).toBeTruthy();
    expect(screen.queryByText(/retry/i)).toBeNull();
    expect(screen.queryByText(/%/)).toBeNull();
  });

  /**
   * #408: filtering was applied only to the currently loaded page while the
   * footer still described the unfiltered queue. The filter term must ride
   * the server query, and match count / pagination total must agree on the
   * filtered set — including matches that would have lived past offset 50.
   */
  it("filters the full Wanted queue through the API and reports matching totals", async () => {
    const requests: URL[] = [];
    server.use(
      http.get("/api/wanted", ({ request }) => {
        const url = new URL(request.url);
        requests.push(url);
        const q = (url.searchParams.get("q") || "").toLowerCase();
        const offset = Number(url.searchParams.get("offset") || 0);
        if (q === "saga") {
          return HttpResponse.json({
            issues: [
              sagaIssue("saga-1", "1"),
              sagaIssue("saga-2", "2"),
              sagaIssue("saga-10", "10"),
              sagaIssue("saga-11", "11"),
              sagaIssue("saga-12", "12"),
            ],
            pagination: {
              total: 12,
              limit: 50,
              offset: 0,
              has_more: false,
            },
          });
        }
        return HttpResponse.json({
          issues:
            offset === 0
              ? [sagaIssue("saga-page1", "1")]
              : [sagaIssue("saga-page2", "10")],
          pagination: {
            total: 53,
            limit: 50,
            offset,
            has_more: offset === 0,
          },
        });
      }),
    );

    const user = userEvent.setup();
    render(<WantedPage />, {
      useMemoryRouter: true,
      route: "/wanted?view=issue",
    });

    expect(await screen.findByText("53 missing issues")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Next page" }));
    await waitFor(() => {
      expect(requests.at(-1)?.searchParams.get("offset")).toBe("50");
    });

    await user.type(
      screen.getByRole("textbox", { name: "Filter wanted issues" }),
      "saga",
    );

    await waitFor(() => {
      const last = requests.at(-1);
      expect(last?.searchParams.get("q")).toBe("saga");
      expect(last?.searchParams.get("offset")).toBe("0");
    });

    expect(await screen.findByText("12 matches")).toBeTruthy();
    expect(screen.getByText("12 missing issues")).toBeTruthy();
    expect(await screen.findByText("1–12 of 12")).toBeTruthy();
    // One page of matches: the footer keeps the range and drops the pager
    // rather than showing two dead buttons.
    expect(screen.queryByRole("navigation", { name: "Pagination" })).toBeNull();
    // Matches that lived past the first unfiltered page are still listed.
    expect(screen.getByText("10")).toBeTruthy();
    expect(screen.getByText("12")).toBeTruthy();
  });

  it("returns to the first page when the filter changes", async () => {
    const requests: URL[] = [];
    server.use(
      http.get("/api/wanted", ({ request }) => {
        const url = new URL(request.url);
        requests.push(url);
        const offset = Number(url.searchParams.get("offset") || 0);
        return HttpResponse.json({
          issues: [sagaIssue(`row-${offset}`, "1")],
          pagination: {
            total: 90,
            limit: 50,
            offset,
            has_more: true,
          },
        });
      }),
    );

    const user = userEvent.setup();
    render(<WantedPage />, {
      useMemoryRouter: true,
      route: "/wanted?view=issue",
    });
    await screen.findByText("90 missing issues");

    await user.click(screen.getByRole("button", { name: "Next page" }));
    await waitFor(() => {
      expect(requests.at(-1)?.searchParams.get("offset")).toBe("50");
    });

    await user.type(
      screen.getByRole("textbox", { name: "Filter wanted issues" }),
      "flash",
    );
    await waitFor(() => {
      const last = requests.at(-1);
      expect(last?.searchParams.get("q")).toBe("flash");
      expect(last?.searchParams.get("offset")).toBe("0");
    });
  });

  it("toasts when Skip fails", async () => {
    server.use(
      http.get("/api/wanted", () =>
        HttpResponse.json({
          issues: [sagaIssue("saga-1", "1")],
          pagination: { total: 1, limit: 50, offset: 0, has_more: false },
        }),
      ),
      http.put("/api/series/issues/:issueId/unqueue", () =>
        HttpResponse.json({ error: "boom" }, { status: 500 }),
      ),
    );
    const user = userEvent.setup();
    render(<WantedPage />, {
      useMemoryRouter: true,
      route: "/wanted?view=issue",
    });
    await user.click(await screen.findByRole("button", { name: "Skip" }));
    expect(await screen.findByRole("alert")).toBeTruthy();
  });

  /** A Wanted list of `count` issues; `skip` answers each bulk request. */
  function serveWanted(
    count: number,
    skip: (ids: string[]) => string[] | null,
  ) {
    let ids = Array.from({ length: count }, (_, i) => `saga-${i}`);
    const requests: { method: string; body: unknown }[] = [];
    server.use(
      http.get("/api/wanted", () =>
        HttpResponse.json({
          issues: ids.map((id, i) => sagaIssue(id, String(i))),
          pagination: {
            total: ids.length,
            limit: 50,
            offset: 0,
            has_more: false,
          },
        }),
      ),
      http.put("/api/series/issues/:issueId/unqueue", ({ params }) => {
        requests.push({ method: "PUT", body: params.issueId });
        return HttpResponse.json({ success: true });
      }),
      http.post("/api/series/issues/bulk-status", async ({ request }) => {
        const body = (await request.json()) as { ids: string[] };
        requests.push({ method: "POST", body });
        const failed = skip(body.ids);
        if (failed === null) return HttpResponse.error();
        ids = ids.filter((id) => !body.ids.includes(id) || failed.includes(id));
        return HttpResponse.json({
          results: body.ids.map((id) =>
            failed.includes(id)
              ? { id, success: false, error: `Issue not found: ${id}` }
              : { id, success: true },
          ),
        });
      }),
    );
    return requests;
  }

  async function skipAll(user: ReturnType<typeof userEvent.setup>) {
    render(<WantedPage />, {
      useMemoryRouter: true,
      route: "/wanted?view=issue",
    });
    await user.click(
      await screen.findByRole("checkbox", { name: "Select all rows" }),
    );
    await clickBulkSkip(user);
  }

  async function clickBulkSkip(user: ReturnType<typeof userEvent.setup>) {
    const clear = await screen.findByRole("button", {
      name: "Clear Selection",
    });
    await user.click(
      within(clear.parentElement!).getByRole("button", { name: "Skip" }),
    );
  }

  it("skips every selected issue in one request that names issues only", async () => {
    const requests = serveWanted(12, () => []);
    await skipAll(userEvent.setup());

    expect(await screen.findByText("12 issues skipped")).toBeTruthy();
    expect(requests).toHaveLength(1);
    expect(requests[0]).toMatchObject({
      method: "POST",
      body: { status: "Skipped", entity_type: "issue" },
    });
    await waitFor(() =>
      expect(screen.queryByText(/issues? selected/)).toBeNull(),
    );
    expect(await screen.findByText("0 missing issues")).toBeTruthy();
  });

  it("keeps the issues that could not be skipped selected", async () => {
    serveWanted(3, () => ["saga-1"]);
    await skipAll(userEvent.setup());

    expect(
      await screen.findByText(
        "2 of 3 issues skipped — 1 failed: Issue not found: saga-1",
      ),
    ).toBeTruthy();
    expect(await screen.findByText("1 issue selected")).toBeTruthy();
  });

  it("keeps the selection when the connection drops, so Skip can be retried", async () => {
    let online = false;
    const requests = serveWanted(3, () => (online ? [] : null));
    const user = userEvent.setup();
    await skipAll(user);

    expect(
      await screen.findByText("Failed to skip issues: Failed to fetch"),
    ).toBeTruthy();
    expect(screen.getByText("3 issues selected")).toBeTruthy();

    online = true;
    await clickBulkSkip(user);
    expect(await screen.findByText("3 issues skipped")).toBeTruthy();
    expect(requests).toHaveLength(2);
  });

  /** `count()` issues, one shown per page; the filter "saga" finds one. */
  function serveIssues(count: () => number) {
    server.use(
      http.get("/api/wanted", ({ request }) => {
        const params = new URL(request.url).searchParams;
        const offset = Number(params.get("offset"));
        const total = params.get("q") ? 1 : count();
        return HttpResponse.json({
          issues: offset < total ? [sagaIssue(`row-${offset}`, "1")] : [],
          pagination: { total, limit: 50, offset, has_more: false },
        });
      }),
    );
  }

  it("shows the page before when the last page has no issues any more", async () => {
    let total = 51;
    serveIssues(() => total);
    server.use(
      http.post("/api/series/issues/bulk-status", () => {
        total = 50;
        return HttpResponse.json({
          results: [{ id: "row-50", success: true }],
        });
      }),
    );
    const user = userEvent.setup();
    render(<WantedPage />, {
      useMemoryRouter: true,
      route: "/wanted?view=issue",
    });
    await user.click(await screen.findByRole("button", { name: /next/i }));
    await screen.findByText("51–51 of 51");
    await user.click(
      (await screen.findAllByRole("checkbox", { name: /select/i }))[1],
    );
    await clickBulkSkip(user);

    await screen.findByText("50 missing issues");
    await waitFor(() => expect(screen.getAllByRole("row")).toHaveLength(2));
    expect(screen.queryByText(/no wanted issues/i)).toBeNull();
  });

  it("keeps the page that Back returns to while the filter is still the other one's", async () => {
    serveIssues(() => 90);
    function Nav() {
      const navigate = useNavigate();
      return (
        <>
          <Link to="/wanted?view=issue&again=1">Wanted again</Link>
          <button onClick={() => navigate(-1)}>Back</button>
        </>
      );
    }
    const user = userEvent.setup();
    render(
      <>
        <Nav />
        <WantedPage />
      </>,
      { useMemoryRouter: true, route: "/wanted?view=issue" },
    );
    await user.click(await screen.findByRole("button", { name: "Next page" }));
    await screen.findByText("51–90 of 90");
    await user.click(screen.getByText("Wanted again"));
    await user.type(
      screen.getByRole("textbox", { name: "Filter wanted issues" }),
      "saga",
    );
    await screen.findByText("1 match");

    await user.click(screen.getByText("Back"));
    expect(await screen.findByText("51–90 of 90")).toBeTruthy();
  });
});
