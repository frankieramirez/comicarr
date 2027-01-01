import { act, fireEvent, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import {
  Route,
  Routes,
  useNavigate,
  type NavigateFunction,
} from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import ActivityPage from "@/pages/ActivityPage";
import SeriesDetailPage from "@/pages/SeriesDetailPage";
import WantedPage from "@/pages/WantedPage";
import { server } from "../mocks/server";
import { render, screen } from "../test-utils";

/**
 * Opens a page, and returns the browser's own moves between pages. The client
 * of the tests forgets each answer at once; pass one that keeps them, as the
 * app does, for a page of a list that is opened a second time.
 */
function open(route: string, client?: QueryClient) {
  let navigate: NavigateFunction = () => {};
  function Navigator() {
    navigate = useNavigate();
    return null;
  }
  const pages = (
    <>
      <Navigator />
      <Routes>
        <Route path="/activity" element={<ActivityPage />} />
        <Route path="/wanted" element={<WantedPage />} />
        <Route path="/library/:comicId" element={<SeriesDetailPage />} />
        <Route path="/elsewhere" element={<h1>Elsewhere</h1>} />
      </Routes>
    </>
  );
  render(
    client ? (
      <QueryClientProvider client={client}>{pages}</QueryClientProvider>
    ) : (
      pages
    ),
    { route, useMemoryRouter: true },
  );
  const leave = async () => {
    act(() => void navigate("/elsewhere"));
    await screen.findByRole("heading", { name: "Elsewhere" });
  };
  return {
    async leaveAndGoBack() {
      await leave();
      act(() => void navigate(-1));
    },
    async leaveAndVisitAgain() {
      await leave();
      act(() => void navigate(route));
    },
  };
}

function pageOf(request: Request, total: number) {
  const { searchParams } = new URL(request.url);
  const offset = Number(searchParams.get("offset") ?? 0);
  const limit = Number(searchParams.get("limit") ?? 50);
  return {
    searchParams,
    offset,
    pagination: { total, limit, offset, has_more: offset + limit < total },
  };
}

describe("Back", { timeout: 20_000 }, () => {
  it("returns to the same page of the history, and a new visit to the first", async () => {
    server.use(
      http.get("/api/downloads/history", ({ request }) => {
        const { offset, pagination } = pageOf(request, 300);
        return HttpResponse.json({
          history: [
            {
              IssueID: `issue-${offset}`,
              ComicID: "1",
              ComicName: `Series at ${offset}`,
              Issue_Number: "1",
              Status: "Downloaded",
              Provider: "nzb",
              DateAdded: "2026-01-01 00:00:00",
            },
          ],
          pagination,
        });
      }),
    );
    const { leaveAndGoBack, leaveAndVisitAgain } = open(
      "/activity?view=history",
    );
    const user = userEvent.setup();
    await screen.findByText("Series at 0");
    await user.click(screen.getByRole("button", { name: "Next page" }));
    await waitFor(() => expect(screen.queryByText("Series at 0")).toBeNull());
    const second = (await screen.findByText(/^Series at [1-9]/)).textContent;

    await leaveAndGoBack();
    await screen.findByText(second!);

    await leaveAndVisitAgain();
    await screen.findByText("Series at 0");
  });

  it("returns to the same filters of Wanted", async () => {
    const requests: string[] = [];
    server.use(
      http.get("/api/wanted/series", ({ request }) => {
        const { searchParams, pagination } = pageOf(request, 300);
        requests.push(
          ["state", "q", "offset"].map((key) => searchParams.get(key)).join(),
        );
        return HttpResponse.json({
          series: [],
          counts: { all: 300, not_found: 120, searching: 0, queued: 180 },
          pacing: null,
          pagination,
        });
      }),
    );
    const { leaveAndGoBack } = open("/wanted");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: /^Queued/ }));
    await user.type(
      screen.getByRole("textbox", { name: "Filter wanted issues" }),
      "saga",
    );
    await waitFor(() => expect(requests.at(-1)).toMatch(/^queued,saga,/));
    await user.click(await screen.findByRole("button", { name: "Next" }));
    await waitFor(() => expect(requests.at(-1)).toBe("queued,saga,50"));

    requests.length = 0;
    await leaveAndGoBack();
    await waitFor(() => expect(requests).toEqual(["queued,saga,50"]));
    expect(screen.queryByText("loading…")).toBeNull();
  });

  it.each([
    ["Wanted by issue", "/wanted?view=issue", "Next page", "Previous page"],
    ["Wanted by series", "/wanted", "Next", "Previous"],
    ["the history", "/activity?view=history", "Next page", "Previous page"],
  ])(
    "opens another page of %s at its top, and keeps the place otherwise",
    async (_, route, next, previous) => {
      let asked = 0;
      server.use(
        http.get("/api/downloads/history", ({ request }) => {
          asked += 1;
          const { offset, pagination } = pageOf(request, 300);
          return HttpResponse.json({
            history: [
              {
                IssueID: `issue-${offset}`,
                ComicID: "1",
                ComicName: `Series at ${offset}`,
                Issue_Number: "1",
                Status: "Downloaded",
                Provider: "nzb",
                DateAdded: "2026-01-01 00:00:00",
              },
            ],
            pagination,
          });
        }),
        http.get("/api/wanted", ({ request }) => {
          asked += 1;
          const { offset, pagination } = pageOf(request, 120);
          return HttpResponse.json({
            issues: [
              {
                IssueID: `issue-${offset}`,
                ComicID: "1",
                ComicName: `Series at ${offset}`,
                Issue_Number: "1",
                Status: "Wanted",
                DateAdded: "2026-01-01",
              },
            ],
            pagination,
          });
        }),
        http.get("/api/wanted/series", ({ request }) => {
          asked += 1;
          const { offset, pagination } = pageOf(request, 120);
          return HttpResponse.json({
            series: [
              {
                comicid: `series-${offset}`,
                comic_name: `Series at ${offset}`,
                kind: "comic",
                missing: 1,
                which: "#1",
                why: "queued",
                buckets: { not_found: 0, searching: 0, queued: 1 },
                max_attempts: 0,
                last_searched_at: null,
              },
            ],
            counts: { all: 120, not_found: 0, searching: 0, queued: 120 },
            pacing: null,
            pagination,
          });
        }),
      );
      const { leaveAndGoBack } = open(route, new QueryClient());
      const user = userEvent.setup();
      const list = async (page: "first" | "second") =>
        (
          await screen.findByText(
            page === "first" ? "Series at 0" : /^Series at [1-9]/,
          )
        ).closest<HTMLElement>("[class*='overflow-'][class*='flex-1']")!;
      const scrollTo = async (page: "first" | "second", top: number) => {
        const area = await list(page);
        area.scrollTop = top;
        fireEvent.scroll(area);
      };
      const press = (name: string) =>
        user.click(screen.getByRole("button", { name }));

      await scrollTo("first", 900);
      await press(next);
      expect((await list("second")).scrollTop).toBe(0);
      // The first page is still in memory, so its rows stay on the screen.
      await scrollTo("second", 800);
      await press(previous);
      expect((await list("first")).scrollTop).toBe(0);

      await scrollTo("first", 300);
      const before = asked;
      await press("Refresh");
      await waitFor(() => expect(asked).toBeGreaterThan(before));
      await waitFor(() =>
        expect(
          screen.getByRole<HTMLButtonElement>("button", { name: "Refresh" })
            .disabled,
        ).toBe(false),
      );
      expect((await list("first")).scrollTop).toBe(300);

      await leaveAndGoBack();
      expect((await list("first")).scrollTop).toBe(300);
    },
  );

  it("returns to the same filter and rows of a long series", async () => {
    server.use(
      http.get("/api/series/1", () =>
        HttpResponse.json({
          comic: { ComicID: "1", ComicName: "Long Runner", Status: "Active" },
          issues: Array.from({ length: 600 }, (_, index) => ({
            id: `Story-${index + 1}`,
            number: String(index + 1),
            name: `Story ${index + 1}`,
            status: "Wanted",
            displayState: "Wanted",
            missing: true,
            monitored: index % 2 === 0,
          })),
          annuals: [],
        }),
      ),
    );
    const body = () => screen.getByTestId("series-body-scroll");
    // The test DOM has no layout: every issue row is 40 px tall here.
    const rects = vi
      .spyOn(Element.prototype, "getBoundingClientRect")
      .mockImplementation(function (this: Element) {
        const story = /Story (\d+)/.exec(this.textContent ?? "")?.[1];
        const above =
          this.getAttribute("role") === "row" && story
            ? ((Number(story) - 1) / 2) * 40
            : 0;
        return new DOMRect(0, above - body().scrollTop, 100, 40);
      });
    const { leaveAndGoBack } = open("/library/1");
    const user = userEvent.setup();
    const filter = () => screen.getByRole("button", { name: /^Wanted \d/ });
    const stories = () =>
      Array.from(
        document.querySelectorAll("[role=row] a"),
        (link) => link.textContent,
      );
    await screen.findByRole("table", { name: "Issues" });
    await user.click(filter());
    await waitFor(() => expect(stories()).toHaveLength(300), {
      timeout: 15_000,
    });
    const everyStory = stories();
    // Row 180 of 300 is the first on screen.
    body().scrollTop = 7_200;
    fireEvent.scroll(body());

    const seen: (string | null)[][] = [];
    const watcher = new MutationObserver(() => seen.push(stories()));
    watcher.observe(document.body, { childList: true, subtree: true });
    await leaveAndGoBack();
    await waitFor(() => expect(stories()).toEqual(everyStory), {
      timeout: 15_000,
    });
    watcher.disconnect();
    rects.mockRestore();

    expect(body().scrollTop).toBe(7_200);
    expect(filter().getAttribute("aria-pressed")).toBe("true");
    // The first look at the list has the rows of that place, not the first ones.
    const first = seen.find((rows) => rows.length)!;
    expect(first).toEqual(everyStory.slice(150, 250));
    expect(
      document.querySelector("[role=rowgroup] > [aria-hidden]"),
    ).toBeNull();
  });

  it("starts at the first rows when the issues are shown again without leaving", async () => {
    server.use(
      http.get("/api/series/1", () =>
        HttpResponse.json({
          comic: { ComicID: "1", ComicName: "Long Runner", Status: "Active" },
          issues: Array.from({ length: 240 }, (_, index) => ({
            id: `Story-${index + 1}`,
            number: String(index + 1),
            name: `Story ${index + 1}`,
            status: "Wanted",
          })),
          annuals: [],
        }),
      ),
    );
    open("/library/1");
    const user = userEvent.setup();
    await screen.findByRole("link", { name: "Story 240" }, { timeout: 15_000 });
    await user.click(screen.getByRole("button", { name: "Settings" }));
    await user.click(screen.getByRole("button", { name: /^Issues/ }));
    expect(screen.getByRole("link", { name: "Story 1" })).toBeTruthy();
  });
});
