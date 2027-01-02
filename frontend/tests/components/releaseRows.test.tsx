import { afterEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { server } from "../mocks/server";
import { UNCONFIGURED_SEARCH_HEALTH } from "../mocks/searchHealth";
import { createTestQueryClient, render } from "../test-utils";
import ReleasesPage from "@/pages/ReleasesPage";
import { releaseNumber } from "@/lib/releaseState";
import type { UpcomingIssue } from "@/types";

// Every row asks for its number when it renders, so the calls name the rows.
vi.mock("@/lib/releaseState", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/releaseState")>();
  return { ...actual, releaseNumber: vi.fn(actual.releaseNumber) };
});

/** The rows that rendered since the last `mockClear`. */
const rendered = () => [
  ...new Set(vi.mocked(releaseNumber).mock.calls.map(([row]) => row.ComicName)),
];

const issue = (id: string, name: string, publisher: string): UpcomingIssue =>
  ({
    IssueID: id,
    ComicID: `series-${id}`,
    ComicName: name,
    IssueNumber: "1",
    IssueDate: "2026-10-14",
    Status: "Wanted",
    Publisher: publisher,
    ContentType: "comic",
    attention: null,
  }) as UpcomingIssue;

const BATMAN = issue("bat", "Batman", "Harbor");
const SUPERMAN = issue("sup", "Superman", "Harbor");
const ZORRO = issue("zor", "Zorro", "Orbit");
const LANDED = {
  ...SUPERMAN,
  Status: "Downloaded",
  downloaded_at: "2026-10-14T12:00:00",
} as UpcomingIssue;

const serve = (rows: UpcomingIssue[]) =>
  server.use(http.get("/api/upcoming", () => HttpResponse.json(rows)));

/** The page with these rows, drawn. What renders later is counted from here. */
async function openReleases(...rows: UpcomingIssue[]) {
  serve(rows);
  const queryClient = createTestQueryClient();
  const { rerender } = render(<ReleasesPage />, {
    useMemoryRouter: true,
    route: "/releases?view=mine",
    queryClient,
  });
  await screen.findByText(rows[0].ComicName ?? "");
  await waitFor(() => expect(queryClient.isFetching()).toBe(0));
  await act(() => new Promise((done) => setTimeout(done, 50)));
  vi.mocked(releaseNumber).mockClear();
  return { queryClient, leave: () => rerender(<p>Another page</p>) };
}

/** The clock and its timer are the test's; both still run on by themselves. */
const startClock = (now: string) =>
  vi.useFakeTimers({
    toFake: ["Date", "setInterval", "clearInterval"],
    shouldAdvanceTime: true,
    now: new Date(now),
  });
const pass = (minutes: number) =>
  act(() => vi.advanceTimersByTime(minutes * 60_000));

afterEach(() => vi.useRealTimers());

describe("the time in a row", () => {
  it("moves on while the row stays as it is", async () => {
    startClock("2026-10-14T12:03:05");
    await openReleases(BATMAN, LANDED);
    expect(screen.getByText("3m ago")).toBeTruthy();
    const superman = screen.getByRole("link", { name: "Superman" });
    const boxes = screen.getAllByRole("checkbox");
    superman.focus();

    pass(1);

    expect(rendered()).toEqual([]);
    expect(screen.getByText("4m ago")).toBeTruthy();
    expect(document.activeElement).toBe(superman);
    expect(superman.isConnected).toBe(true);
    screen
      .getAllByRole("checkbox")
      .forEach((box, n) => expect(box).toBe(boxes[n]));
  });

  it("is right hours and days later, and after a sleep", async () => {
    startClock("2026-10-14T12:03:05");
    const older = { ...LANDED, IssueID: "old", ComicName: "Older" };
    await openReleases(
      { ...older, downloaded_at: "2026-10-14T11:05:00" },
      LANDED,
    );
    const times = () =>
      screen
        .getAllByText(/ago$|yesterday|^\w{3} \d\d:\d\d$|just now/)
        .map((time) => time.textContent);
    expect(times()).toEqual(["58m ago", "3m ago"]);

    pass(3);
    expect(times()).toEqual(["1h ago", "6m ago"]);

    // A sleeping computer runs no timer, and the first tick after it catches up.
    const wake = (now: string) =>
      act(() => {
        vi.setSystemTime(new Date(now));
        vi.advanceTimersByTime(5_000);
      });
    wake("2026-10-15T08:00:00");
    expect(times()).toEqual(["yesterday", "yesterday"]);
    wake("2026-10-16T08:00:00");
    expect(times()).toEqual(["Wed 11:05", "Wed 12:00"]);
  });

  it("says a book is out when its day comes, on a page left open", async () => {
    startClock("2026-10-14T23:58:05");
    await openReleases({ ...BATMAN, IssueDate: "2026-10-15" });
    expect(screen.getByText("Out Thursday")).toBeTruthy();

    pass(2);

    expect(screen.getByText("Searching")).toBeTruthy();
  });
});

describe("a row that did not change", () => {
  it("keeps its button while others are saved, and each result is told", async () => {
    await openReleases(BATMAN, SUPERMAN, ZORRO);
    const answers: Record<string, (ok: boolean) => void> = {};
    server.use(
      http.put("/api/series/issues/:id/:action", async ({ params }) => {
        const ok = await new Promise<boolean>(
          (done) => (answers[String(params.id)] = done),
        );
        return ok
          ? HttpResponse.json({ success: true })
          : HttpResponse.json(
              { detail: "The issue is locked" },
              { status: 409 },
            );
      }),
    );
    const skips = () =>
      screen.getAllByRole<HTMLButtonElement>("button", { name: "Skip" });
    const greyed = () => skips().map((button) => button.disabled);

    fireEvent.click(skips()[0]);
    fireEvent.click(skips()[1]);
    await waitFor(() => expect(Object.keys(answers)).toHaveLength(2));
    expect(greyed()).toEqual([true, true, false]);
    expect(rendered()).toEqual([]);

    // The first one fails while the second is still on its way.
    answers.bat(false);
    expect(await screen.findByText("The issue is locked")).toBeTruthy();
    expect(screen.getByText("Batman #1")).toBeTruthy();
    expect(greyed()).toEqual([false, true, false]);

    answers.sup(true);
    expect(await screen.findByText("1 issue skipped")).toBeTruthy();
    await waitFor(() => expect(greyed()).toEqual([false, false, false]));
  });

  it("says which Skip failed, also on another page", async () => {
    const { leave } = await openReleases(BATMAN, SUPERMAN, ZORRO);
    const fail: (() => void)[] = [];
    server.use(
      http.put("/api/series/issues/:id/unqueue", async () => {
        await new Promise<void>((done) => fail.push(done));
        return HttpResponse.json(
          { detail: "The issue is locked" },
          { status: 409 },
        );
      }),
    );
    const skips = screen.getAllByRole("button", { name: "Skip" });
    fireEvent.click(skips[0]);
    fireEvent.click(skips[2]);
    await waitFor(() => expect(fail).toHaveLength(2));

    leave();
    expect(screen.queryByText("Batman")).toBeNull();
    fail.forEach((answer) => answer());

    expect(await screen.findAllByText("The issue is locked")).toHaveLength(2);
    expect(screen.getByText("Batman #1")).toBeTruthy();
    expect(screen.getByText("Zorro #1")).toBeTruthy();
  });

  it("stays when a row above it leaves the list", async () => {
    const { queryClient } = await openReleases(BATMAN, SUPERMAN, ZORRO);
    serve([SUPERMAN, { ...ZORRO, Publisher: "Meridian" }]);

    await act(() => queryClient.invalidateQueries());

    expect(await screen.findByText("Meridian")).toBeTruthy();
    expect(screen.queryByText("Batman")).toBeNull();
    expect(rendered()).toEqual(["Zorro"]);
  });

  it("follows what the page knows: no indexer, and where to fix it", async () => {
    const { queryClient } = await openReleases(BATMAN, {
      ...SUPERMAN,
      attention: "No disk space",
      attention_reason: "disk",
    } as UpcomingIssue);
    expect(screen.getByText("Searching")).toBeTruthy();
    const fix = () => screen.queryByRole("link", { name: "Free some space" });
    expect(fix()).toBeNull();

    const link = { label: "Free some space", href: "/settings" };
    server.use(
      http.get("/api/search/health", () =>
        HttpResponse.json(UNCONFIGURED_SEARCH_HEALTH),
      ),
      http.get("/api/attention", () =>
        HttpResponse.json({
          causes: [{ base_reason: "disk", fix: link }],
          results: [],
          total: 1,
        }),
      ),
    );
    await act(() => queryClient.invalidateQueries());

    expect(await screen.findByText("Can't search")).toBeTruthy();
    await waitFor(() => expect(fix()?.getAttribute("href")).toBe("/settings"));
  });
});
