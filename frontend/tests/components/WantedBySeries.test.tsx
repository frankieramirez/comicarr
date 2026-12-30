/**
 * Wanted by series (v2 Wanted design): one row per series with how many
 * issues are missing, which ones and why; tabs filter by reason and keep
 * their counts; a row opens to its issues.
 */

import { describe, expect, it } from "vitest";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { server } from "../mocks/server";
import { render, screen, waitFor, within } from "../test-utils";
import WantedPage from "@/pages/WantedPage";
import { wantedSeriesWhy } from "@/lib/wantedAnnotation";
import { UNCONFIGURED_SEARCH_HEALTH } from "../mocks/searchHealth";

const counts = { all: 251, not_found: 2, searching: 0, queued: 249 };

function series(overrides: Record<string, unknown> = {}) {
  return {
    comicid: "4050-1",
    comic_name: "Absolute Superman",
    comic_year: "2024",
    publisher: "DC Comics",
    kind: "comic",
    missing: 2,
    which: "#23-24",
    why: "not_found",
    buckets: { not_found: 2, searching: 0, queued: 0 },
    max_attempts: 3,
    last_searched_at: null,
    ...overrides,
  };
}

describe("Wanted by series", () => {
  it("labels why a series is missing", () => {
    expect(wantedSeriesWhy({ why: "not_found", max_attempts: 3 })).toBe(
      "Not found 3×",
    );
    expect(wantedSeriesWhy({ why: "not_found", max_attempts: 1 })).toBe(
      "Not found",
    );
    expect(wantedSeriesWhy({ why: "queued", max_attempts: 0 })).toBe("Queued");
  });

  it("says search is paused, not queued, when there is no indexer", async () => {
    server.use(
      http.get("/api/search/health", () =>
        HttpResponse.json(UNCONFIGURED_SEARCH_HEALTH),
      ),
      http.get("/api/wanted/series", () =>
        HttpResponse.json({
          series: [
            series({
              why: "queued",
              max_attempts: 0,
              eta_hours: 50,
            }),
          ],
          counts,
          pagination: { total: 1, limit: 50, offset: 0, has_more: false },
          pacing: {
            state: "checking",
            per_hour: 612,
            per_pass: 50,
            checked: 0,
            total: 251,
            indexers: 0,
            new_issue_days: 30,
            older_search_days: 7,
            search_interval_minutes: 1440,
            next_pass_at: null,
          },
        }),
      ),
    );

    render(<WantedPage />);

    expect((await screen.findByTestId("search-blocked")).textContent).toContain(
      "Nothing can be searched until you add an indexer",
    );
    const row = await screen.findByTestId("wanted-series-row");
    expect(row.textContent).toContain("Search paused");
    expect(row.textContent).not.toContain("Queued");
    expect(screen.queryByTestId("wanted-pacing")).toBeNull();
  });

  it("is the default view, with reason tabs and series totals", async () => {
    const seen: string[] = [];
    server.use(
      http.get("/api/wanted/series", ({ request }) => {
        const state = new URL(request.url).searchParams.get("state") ?? "";
        seen.push(state);
        return HttpResponse.json({
          series:
            state === "not_found"
              ? [series()]
              : [
                  series(),
                  series({
                    comicid: "md-1",
                    comic_name: "20th Century Boys",
                    kind: "manga",
                    missing: 249,
                    which: "#1-249",
                    why: "queued",
                    max_attempts: 0,
                    eta_hours: 50,
                  }),
                ],
          counts,
          pagination: {
            total: state === "not_found" ? 1 : 2,
            limit: 50,
            offset: 0,
            has_more: false,
          },
        });
      }),
    );

    const user = userEvent.setup();
    render(<WantedPage />);

    expect(await screen.findByText("251 missing in 2 series")).toBeTruthy();
    const rows = screen.getAllByTestId("wanted-series-row");
    expect(rows).toHaveLength(2);
    expect(within(rows[0]).getByText("#23-24")).toBeTruthy();
    expect(within(rows[0]).getByText("Not found 3×")).toBeTruthy();
    expect(within(rows[1]).getByText("249")).toBeTruthy();
    // Queued series say roughly when auto-search reaches them.
    expect(rows[1].textContent).toContain("Queued · ~2 days");

    await user.click(screen.getByRole("button", { name: /^Not found/ }));
    await waitFor(() => {
      expect(screen.getAllByTestId("wanted-series-row")).toHaveLength(1);
    });
    expect(seen).toContain("not_found");
    // Tab counts stay put while a tab is selected.
    expect(
      screen.getByRole("button", { name: /^Queued/ }).textContent,
    ).toContain("249");
  });

  it("returns to the first page when the search changes, and Refresh reads the list again", async () => {
    const asked: string[] = [];
    server.use(
      http.get("/api/wanted/series", ({ request }) => {
        const params = new URL(request.url).searchParams;
        asked.push(`${params.get("q") ?? ""}@${params.get("offset")}`);
        const total = params.get("q") ? 1 : 80;
        return HttpResponse.json({
          series: [series()],
          counts,
          pagination: {
            total,
            limit: 50,
            offset: Number(params.get("offset")),
            has_more: total > 50,
          },
        });
      }),
    );
    const user = userEvent.setup();
    render(<WantedPage />);

    await user.click(await screen.findByRole("button", { name: /^Next/ }));
    await waitFor(() => expect(asked).toContain("@50"));
    await user.type(
      screen.getByRole("textbox", { name: "Filter wanted issues" }),
      "superman",
    );
    await waitFor(() => expect(asked).toContain("superman@0"));
    expect(asked).not.toContain("superman@50");

    const before = asked.length;
    await user.click(screen.getByRole("button", { name: /^Refresh/ }));
    await waitFor(() => expect(asked.length).toBeGreaterThan(before));
  });

  it("shows the page before when the last page has no series any more", async () => {
    let total = 51;
    server.use(
      http.get("/api/wanted/series", ({ request }) => {
        const offset = Number(new URL(request.url).searchParams.get("offset"));
        return HttpResponse.json({
          series: offset < total ? [series()] : [],
          counts,
          pagination: {
            total,
            limit: 50,
            offset,
            has_more: offset + 50 < total,
          },
        });
      }),
    );
    const user = userEvent.setup();
    render(<WantedPage />);
    await user.click(await screen.findByRole("button", { name: /^Next/ }));
    await screen.findByText("51–51 of 51 series");

    total = 50;
    await user.click(screen.getByRole("button", { name: /^Refresh/ }));
    await waitFor(() => expect(screen.queryByText(/^51–/)).toBeNull());
    expect(await screen.findByText("Absolute Superman")).toBeTruthy();
    expect(screen.queryByText("Nothing is wanted.")).toBeNull();
  });

  it("opens a series to its issues", async () => {
    const asked: string[] = [];
    server.use(
      http.get("/api/wanted/series", () =>
        HttpResponse.json({
          series: [series()],
          counts,
          pagination: { total: 1, limit: 50, offset: 0, has_more: false },
        }),
      ),
      http.get("/api/wanted", ({ request }) => {
        asked.push(new URL(request.url).searchParams.get("comic_id") ?? "");
        return HttpResponse.json({
          issues: [
            {
              IssueID: "i-23",
              ComicID: "4050-1",
              ComicName: "Absolute Superman",
              Issue_Number: "23",
              IssueName: "Dawn",
              ReleaseDate: "2026-10-29",
              Status: "Wanted",
              acquisition: null,
            },
          ],
          pagination: { total: 1, limit: 200, offset: 0, has_more: false },
        });
      }),
    );

    const user = userEvent.setup();
    render(<WantedPage />);

    await user.click(
      await screen.findByRole("button", {
        name: "Show issues for Absolute Superman",
      }),
    );

    const issues = await screen.findByTestId("wanted-series-issues");
    expect(within(issues).getByText("Dawn")).toBeTruthy();
    expect(asked).toEqual(["4050-1"]);
  });
});
