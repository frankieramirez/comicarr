import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Route, Routes } from "react-router-dom";
import { http, HttpResponse } from "msw";
import { server } from "../mocks/server";
import { render, screen } from "../test-utils";
import SeriesDetailPage from "@/pages/SeriesDetailPage";
import { displayComicDate } from "@/lib/format";

// Every row formats one date each time it renders, so calls count row renders.
vi.mock("@/lib/format", async (importOriginal) => {
  const format = await importOriginal<typeof import("@/lib/format")>();
  return { ...format, displayComicDate: vi.fn(format.displayComicDate) };
});
const rowRenders = vi.mocked(displayComicDate);

const BLOCK_PX = 360;
let scrollTop = 0;

function makeIssues(count: number) {
  return Array.from({ length: count }, (_, index) => ({
    id: `issue-${index + 1}`,
    number: String(index + 1),
    name: `Story ${index + 1}`,
    issueDate: "2025-01-01",
    status: "Wanted",
    displayState: "Wanted",
    missing: true,
    monitored: index % 2 === 0,
    annual: false,
  }));
}

function serveSeries(issues: ReturnType<typeof makeIssues>) {
  server.use(
    http.get("/api/series/1", () =>
      HttpResponse.json({
        comic: { ComicID: "1", ComicName: "Long Runner", Status: "Active" },
        issues,
        annuals: [],
      }),
    ),
  );
}

async function openSeries() {
  render(
    <Routes>
      <Route path="/library/:comicId" element={<SeriesDetailPage />} />
    </Routes>,
    { route: "/library/1", useMemoryRouter: true },
  );
  return screen.findByRole("table", { name: "Issues" });
}

const bodyRows = (table: HTMLElement) =>
  within(table).getAllByRole("row").slice(1);

function scrollTo(top: number) {
  scrollTop = top;
  fireEvent.scroll(screen.getByTestId("series-body-scroll"));
}

describe("series issue rows", () => {
  beforeEach(() => {
    scrollTop = 0;
    // happy-dom has no layout: give each block of a long list its place.
    vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(
      function (this: Element) {
        const blocks = this.parentElement;
        const index =
          blocks?.parentElement?.getAttribute("role") === "table" &&
          blocks.getAttribute("role") === null
            ? Array.from(blocks.children).indexOf(this)
            : 0;
        return new DOMRect(0, index * BLOCK_PX - scrollTop, 800, BLOCK_PX);
      },
    );
  });

  const { CSS: realCSS } = globalThis;
  afterEach(() => {
    vi.restoreAllMocks();
    vi.stubGlobal("CSS", realCSS);
  });

  it("renders one row again when one row is ticked", async () => {
    serveSeries(makeIssues(60));
    const table = await openSeries();
    expect(bodyRows(table)).toHaveLength(60);

    rowRenders.mockClear();
    await userEvent
      .setup()
      .click(screen.getByRole("checkbox", { name: "Select Story 7" }));

    expect(screen.getByTestId("issue-selection-count").textContent).toBe(
      "1 selected",
    );
    expect(rowRenders).toHaveBeenCalledTimes(1);
  });

  it("renders only the changed row when the series is fetched again", async () => {
    const issues = makeIssues(60);
    serveSeries(issues);
    await openSeries();
    server.use(
      http.post("/api/series/1/refresh", () =>
        HttpResponse.json({ success: true }),
      ),
    );
    serveSeries(
      issues.map((issue) =>
        issue.id === "issue-7" ? { ...issue, name: "Renamed" } : issue,
      ),
    );

    rowRenders.mockClear();
    await userEvent
      .setup()
      .click(screen.getByRole("button", { name: "Refresh" }));

    await screen.findByRole("link", { name: "Renamed" });
    expect(rowRenders).toHaveBeenCalledTimes(1);
  });

  it("renders a long series near the view and counts every row", async () => {
    serveSeries(makeIssues(1000));
    const table = await openSeries();

    expect(table.getAttribute("aria-rowcount")).toBe("1001");
    expect(bodyRows(table).length).toBeLessThan(100);
    expect(screen.queryByRole("link", { name: "Story 500" })).toBeNull();
    const last = screen.getByRole("link", { name: "Story 1000" });
    expect(last.closest("[role=row]")?.getAttribute("aria-rowindex")).toBe(
      "1001",
    );

    scrollTo(50 * BLOCK_PX);
    const middle = await screen.findByRole("link", { name: "Story 500" });
    expect(middle.closest("[role=row]")?.getAttribute("aria-rowindex")).toBe(
      "501",
    );
    expect(bodyRows(table).length).toBeLessThan(100);
    expect(screen.queryByRole("link", { name: "Story 200" })).toBeNull();
  });

  it("selects every filtered issue, rendered or not", async () => {
    serveSeries(makeIssues(1000));
    await openSeries();
    const user = userEvent.setup();

    await user.click(screen.getByRole("button", { name: /^Not wanted/ }));
    await user.click(
      screen.getByRole("checkbox", { name: "Select all visible issues" }),
    );

    expect(screen.getByTestId("issue-selection-count").textContent).toBe(
      "500 selected",
    );
  });

  it("still renders only the rows in view when a filter leaves few", async () => {
    serveSeries(makeIssues(150));
    await openSeries();
    const user = userEvent.setup();
    const wanted = screen.getByRole("button", { name: /^Wanted \d/ });

    rowRenders.mockClear();
    await user.click(wanted);

    // 75 of the 150 issues match. The filter shows the ones in view.
    await waitFor(() =>
      expect(wanted.getAttribute("aria-pressed")).toBe("true"),
    );
    expect(rowRenders.mock.calls.length).toBeLessThan(60);
  });

  it("keeps the focused row, and the rows Tab reaches next, while scrolled away", async () => {
    serveSeries(makeIssues(1000));
    await openSeries();
    scrollTo(50 * BLOCK_PX);
    const row = await screen.findByRole("link", { name: "Story 510" });
    act(() => row.focus());

    scrollTo(0);
    await waitFor(() =>
      expect(screen.queryByRole("link", { name: "Story 550" })).toBeNull(),
    );
    expect(document.activeElement).toBe(row);
    expect(screen.getByRole("link", { name: "Story 511" })).toBeTruthy();
  });

  it("renders every row where the browser cannot hold their space", async () => {
    vi.stubGlobal("CSS", {
      supports: (property: string) => property !== "content-visibility",
    });
    serveSeries(makeIssues(150));
    const table = await openSeries();

    expect(bodyRows(table)).toHaveLength(150);
    expect(table.getAttribute("aria-rowcount")).toBeNull();
  });
});
