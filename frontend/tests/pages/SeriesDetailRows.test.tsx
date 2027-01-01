import { Profiler, type ComponentProps } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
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

  /** Story issues whose status saves wait until `answer` settles them. */
  function serveHeldSaves(count: number) {
    let issues = makeIssues(count);
    serveSeries(issues);
    const answers = new Map<string, (saved: boolean) => void>();
    server.use(
      http.put("/api/series/issues/:id/status", async ({ params }) => {
        const id = String(params.id);
        const saved = await new Promise<boolean>((resolve) =>
          answers.set(id, resolve),
        );
        if (!saved) {
          return HttpResponse.json({ detail: "No room" }, { status: 500 });
        }
        issues = issues.map((issue) =>
          issue.id === id ? { ...issue, monitored: true } : issue,
        );
        serveSeries(issues);
        return HttpResponse.json({ success: true });
      }),
    );
    return async (id: string, saved = true) => {
      await waitFor(() => expect(answers.has(id)).toBe(true));
      answers.get(id)?.(saved);
    };
  }

  const want = (name: string) =>
    screen.queryByRole("button", { name: `Want ${name}` });
  const statusOf = (name: string) =>
    screen.getByRole("button", {
      name: new RegExp(`, Change status for ${name}$`),
    });

  it("shows one new status at once, in one row, and leaves the others usable", async () => {
    const answer = serveHeldSaves(60);
    await openSeries();
    const user = userEvent.setup();

    rowRenders.mockClear();
    await user.click(want("Story 2")!);

    expect(statusOf("Story 2").getAttribute("aria-label")).toMatch(/^Wanted,/);
    expect(statusOf("Story 2").getAttribute("aria-disabled")).toBe("true");
    expect(document.activeElement).toBe(statusOf("Story 2"));
    expect(statusOf("Story 3").getAttribute("aria-disabled")).toBeNull();
    expect(want("Story 3")!.hasAttribute("disabled")).toBe(false);
    expect(rowRenders).toHaveBeenCalledTimes(1);

    // A row that is being saved takes no second change.
    await user.click(statusOf("Story 2"));
    expect(screen.queryByRole("menu")).toBeNull();

    await answer("Story-2");
    await screen.findByRole("button", { name: /^Not wanted 44/ });
    await waitFor(() =>
      expect(statusOf("Story 2").getAttribute("aria-disabled")).toBeNull(),
    );
    expect(document.activeElement).toBe(statusOf("Story 2"));
    expect(rowRenders.mock.calls.length).toBeLessThanOrEqual(3);
  });

  it("keeps an unsaved status through a refetch and takes it back when the save fails", async () => {
    const answer = serveHeldSaves(60);
    await openSeries();
    const user = userEvent.setup();
    await user.click(want("Story 2")!);
    await user.click(want("Story 3")!);

    // The later save ends first, and its refetch still has the old Story 2.
    await answer("Story-3");
    await screen.findByRole("button", { name: /^Not wanted 44/ });
    await waitFor(() =>
      expect(statusOf("Story 3").getAttribute("aria-disabled")).toBeNull(),
    );
    expect(statusOf("Story 2").getAttribute("aria-label")).toMatch(/^Wanted,/);
    expect(statusOf("Story 2").getAttribute("aria-disabled")).toBe("true");

    await answer("Story-2", false);
    await waitFor(() => expect(want("Story 2")).not.toBeNull());
    expect(want("Story 3")).toBeNull();
    expect(
      await screen.findByText("Failed to update status: No room"),
    ).toBeTruthy();
  });

  it("reports every failed save, not only the last one", async () => {
    const answer = serveHeldSaves(60);
    await openSeries();
    const user = userEvent.setup();
    await user.click(want("Story 2")!);
    await user.click(want("Story 3")!);

    await answer("Story-2", false);
    expect(
      await screen.findByText("Failed to update status: No room"),
    ).toBeTruthy();
    await answer("Story-3");
    await screen.findByRole("button", { name: /^Not wanted 44/ });
  });

  it("keeps a filtered row until its change is saved, with bulk changes waiting", async () => {
    const answer = serveHeldSaves(60);
    await openSeries();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /^Not wanted 45/ }));
    await user.click(screen.getByRole("checkbox", { name: "Select Story 3" }));
    await user.click(want("Story 2")!);

    expect(screen.getByRole("link", { name: "Story 2" })).toBeTruthy();
    const bulk = screen.getByRole("button", {
      name: "Set status on selected issues",
    });
    expect(bulk.hasAttribute("disabled")).toBe(true);

    await answer("Story-2");
    await waitFor(() =>
      expect(screen.queryByRole("link", { name: "Story 2" })).toBeNull(),
    );
    await waitFor(() => expect(bulk.hasAttribute("disabled")).toBe(false));
  });

  describe("a bulk change on many rows", () => {
    /** Ticks every row, with a bulk save that waits for `finish`. */
    async function tickAll() {
      serveSeries(makeIssues(60));
      let finish = () => {};
      const held = new Promise<void>((done) => (finish = done));
      const saves: string[] = [];
      const requests: number[] = [];
      server.use(
        http.post("/api/series/issues/bulk-status", async ({ request }) => {
          const { ids } = (await request.json()) as { ids: string[] };
          requests.push(ids.length);
          await held;
          return HttpResponse.json({
            results: ids.map((id) => ({ id, success: true })),
          });
        }),
        http.put("/api/series/issues/:id/status", ({ params }) => {
          saves.push(String(params.id));
          return HttpResponse.json({ success: true });
        }),
      );
      const table = await openSeries();
      const user = userEvent.setup();
      await user.click(
        screen.getByRole("checkbox", { name: "Select all visible issues" }),
      );
      await user.click(bulkButton());
      const skip = await screen.findByRole("menuitem", { name: "Skipped" });
      return { table, skip, finish, saves, requests };
    }
    const bulkButton = () =>
      screen.getByRole("button", {
        name: "Set status on selected issues",
        hidden: true,
      });
    const lockedRows = (table: HTMLElement) =>
      bodyRows(table).filter((row) =>
        within(row).getByRole("checkbox").hasAttribute("data-disabled"),
      ).length;
    // Drawing 60 rows can take more than waitFor's second on a busy machine.
    const lockedRowsAre = (table: HTMLElement, count: number) =>
      waitFor(() => expect(lockedRows(table)).toBe(count), { timeout: 5000 });

    it("answers the press before it renders a row, then locks every row", async () => {
      const { table, skip, finish } = await tickAll();
      rowRenders.mockClear();
      let rendersAtAnswer = -1;
      const watch = new MutationObserver(() => {
        if (rendersAtAnswer < 0 && bulkButton().hasAttribute("disabled"))
          rendersAtAnswer = rowRenders.mock.calls.length;
      });
      watch.observe(bulkButton(), { attributes: true });

      await userEvent.click(skip);
      await lockedRowsAre(table, 60);
      watch.disconnect();
      expect(rendersAtAnswer).toBe(0);
      expect(rowRenders).toHaveBeenCalledTimes(60);

      finish();
      await screen.findByText("60 issues marked skipped");
      await lockedRowsAre(table, 0);
    });

    it("is sent once for two presses in the same moment", async () => {
      const { table, skip, finish, requests } = await tickAll();

      act(() => {
        fireEvent.click(skip);
        fireEvent.click(skip);
      });
      await lockedRowsAre(table, 60);
      finish();

      await screen.findByText("60 issues marked skipped");
      await lockedRowsAre(table, 0);
      expect(requests).toEqual([60]);
    });

    it("takes no change on a row that is not drawn as locked yet", async () => {
      const { table, skip, finish, saves } = await tickAll();

      act(() => {
        fireEvent.click(skip);
        expect(lockedRows(table)).toBe(0);
        fireEvent.click(
          screen.getByRole("checkbox", {
            name: "Select Story 7",
            hidden: true,
          }),
        );
        fireEvent.click(
          screen.getByRole("button", { name: "Want Story 2", hidden: true }),
        );
      });
      await lockedRowsAre(table, 60);
      expect(screen.getByTestId("issue-selection-count").textContent).toBe(
        "60 selected",
      );

      finish();
      await lockedRowsAre(table, 0);
      expect(saves).toEqual([]);

      // And the rows work again.
      await userEvent.click(
        screen.getByRole("checkbox", { name: "Select Story 7" }),
      );
      expect(screen.getByTestId("issue-selection-count").textContent).toBe(
        "1 selected",
      );
    });
  });

  it("shows the first rows of a long series at once and adds every other row", async () => {
    const issues = makeIssues(240);
    serveSeries(issues);
    // An answer that comes while a step renders starts that step again, so the
    // line about a new run waits until the rows are in.
    let answerNewRuns = () => {};
    const rowsAreIn = new Promise<void>((done) => (answerNewRuns = done));
    server.use(
      http.get("/api/weekly/new-runs", async () => {
        await rowsAreIn;
        return HttpResponse.json({
          runs: [
            {
              key: "run",
              comic_id: "2",
              name: "Long Runner",
              year: "2026",
              issue: "1",
              date: "2026-01-07",
              follows: { comic_id: "1", name: "Long Runner", year: "2020" },
            },
          ],
          wants: true,
        });
      }),
    );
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

    answerNewRuns();
    await screen.findByRole("button", { name: /^Hide/ }, { timeout: 5000 });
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
