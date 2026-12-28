import { Profiler, type ComponentProps } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { waitFor, within } from "@testing-library/react";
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

const checkboxRenders = vi.hoisted(() => vi.fn());
vi.mock("@/components/ui/checkbox", async (importOriginal) => {
  const { Checkbox } =
    await importOriginal<typeof import("@/components/ui/checkbox")>();
  return {
    Checkbox: (props: ComponentProps<typeof Checkbox>) => {
      checkboxRenders(props["aria-label"]);
      return <Checkbox {...props} />;
    },
  };
});

// The issues in the page after each commit, in order.
const commits: string[][] = [];

function makeIssues(count: number) {
  return Array.from({ length: count }, (_, index) => ({
    id: `Story-${index + 1}`,
    number: String(index + 1),
    name: `Story ${index + 1}`,
    issueDate: "2025-01-01",
    status: "Wanted",
    displayState: "Wanted",
    missing: true,
    monitored: index % 4 === 0,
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
    <Profiler
      id="page"
      onRender={() => {
        commits.push(
          Array.from(
            document.querySelectorAll("[role=row] a"),
            (link) => link.textContent ?? "",
          ),
        );
      }}
    >
      <Routes>
        <Route path="/library/:comicId" element={<SeriesDetailPage />} />
      </Routes>
    </Profiler>,
    { route: "/library/1", useMemoryRouter: true },
  );
  return screen.findByRole("table", { name: "Issues" });
}

const bodyRows = (table: HTMLElement) =>
  within(table).getAllByRole("row").slice(1);

const names = (issues: ReturnType<typeof makeIssues>) =>
  issues.map((issue) => issue.name);

const rowsInPage = (count: number) =>
  waitFor(() => expect(commits.at(-1)).toHaveLength(count), {
    timeout: 15_000,
  });

// Hundreds of rows render here, which takes over five seconds on a busy runner.
describe("series issue rows", { timeout: 20_000 }, () => {
  beforeEach(() => {
    commits.length = 0;
  });

  it("renders one checkbox again, and no other cell, when a row is ticked", async () => {
    serveSeries(makeIssues(60));
    const table = await openSeries();
    expect(bodyRows(table)).toHaveLength(60);

    rowRenders.mockClear();
    checkboxRenders.mockClear();
    await userEvent
      .setup()
      .click(screen.getByRole("checkbox", { name: "Select Story 7" }));

    expect(screen.getByTestId("issue-selection-count").textContent).toBe(
      "1 selected",
    );
    expect(
      screen
        .getByRole("checkbox", { name: "Select Story 7" })
        .getAttribute("aria-checked"),
    ).toBe("true");
    expect(
      checkboxRenders.mock.calls.flat().filter((label) => /Story/.test(label)),
    ).toEqual(["Select Story 7"]);
    expect(rowRenders).not.toHaveBeenCalled();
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
        issue.id === "Story-7" ? { ...issue, name: "Renamed" } : issue,
      ),
    );

    rowRenders.mockClear();
    await userEvent
      .setup()
      .click(screen.getByRole("button", { name: "Refresh" }));

    await screen.findByRole("link", { name: "Renamed" });
    expect(rowRenders).toHaveBeenCalledTimes(1);
  });

  it("shows the first rows of a long series at once and adds every other row", async () => {
    const issues = makeIssues(240);
    serveSeries(issues);
    await openSeries();
    await rowsInPage(240);

    expect(commits.at(-1)).toEqual(names(issues));
    expect(commits.find((rows) => rows.length)).toHaveLength(100);
    // Added in small steps, each rendered once.
    commits.reduce((before, rows) => {
      expect(rows.length - before.length).toBeLessThanOrEqual(100);
      return rows;
    });
    expect(rowRenders).toHaveBeenCalledTimes(240);
  });

  it("selects every filtered issue, and every row shows it", async () => {
    serveSeries(makeIssues(240));
    const table = await openSeries();
    await rowsInPage(240);
    const user = userEvent.setup();

    await user.click(screen.getByRole("button", { name: /^Not wanted/ }));
    await user.click(
      screen.getByRole("checkbox", { name: "Select all visible issues" }),
    );

    expect(screen.getByTestId("issue-selection-count").textContent).toBe(
      "180 selected",
    );
    await waitFor(() =>
      expect(table.querySelectorAll('[aria-checked="true"]')).toHaveLength(181),
    );
  });

  it("adds rows in steps again when a filter widens, in the same order", async () => {
    const issues = makeIssues(320);
    serveSeries(issues);
    await openSeries();
    await rowsInPage(320);
    const user = userEvent.setup();

    await user.click(screen.getByRole("button", { name: /^Wanted \d/ }));
    await rowsInPage(80);
    expect(commits.at(-1)).toEqual(
      names(issues.filter((issue) => issue.monitored)),
    );
    commits.length = 0;
    await user.click(screen.getByRole("button", { name: /^All \d/ }));
    await rowsInPage(320);

    expect(commits.at(-1)).toEqual(names(issues));
    expect(new Set(commits.map((rows) => rows.length))).toContain(280);
  });
});
