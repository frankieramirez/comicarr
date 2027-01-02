import { afterEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { server } from "../mocks/server";
import {
  createAllProviders,
  createTestQueryClient,
  render,
} from "../test-utils";
import ReleasesPage from "@/pages/ReleasesPage";
import { useUpcomingColumns } from "@/components/queue/upcomingColumns";
import { releaseNumber } from "@/lib/releaseState";
import type { UpcomingIssue } from "@/types";

// Every row asks for its number when it renders, so the calls name the rows.
vi.mock("@/lib/releaseState", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/releaseState")>();
  return { ...actual, releaseNumber: vi.fn(actual.releaseNumber) };
});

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

const THIS_WEEK = [
  issue("bat", "Batman", "Harbor"),
  issue("sup", "Superman", "Harbor"),
  issue("zor", "Zorro", "Orbit"),
];
const NEXT_WEEK = [
  issue("bat-2", "Batman", "Harbor"),
  issue("zor-2", "Zorro", "Orbit"),
];

const weekInfo = (week: string) => ({
  week,
  year: "2026",
  start: "2026-10-11",
  end: "2026-10-17",
  offset: week === "41" ? 0 : 1,
  prev: { week: String(Number(week) - 1), year: "2026" },
  next: { week: String(Number(week) + 1), year: "2026" },
  source: "stored",
  rows: [],
});

afterEach(() => vi.useRealTimers());

async function openReleases(rows = THIS_WEEK) {
  // The rows render again when a new minute starts, for "12m ago".
  vi.useFakeTimers({ toFake: ["Date"] });
  const sent: string[] = [];
  const weekOf = (request: Request) =>
    new URL(request.url).searchParams.get("week") ?? "41";
  const requests: unknown[] = [];
  server.use(
    http.get("/api/weekly", ({ request }) =>
      HttpResponse.json(weekInfo(weekOf(request))),
    ),
    http.get("/api/upcoming", ({ request }) =>
      HttpResponse.json(weekOf(request) === "41" ? rows : NEXT_WEEK),
    ),
    http.put("/api/series/issues/:id/:action", ({ params }) => {
      sent.push(`${String(params.action)} ${String(params.id)}`);
      return HttpResponse.json({ success: true });
    }),
    http.post("/api/series/issues/bulk-status", async ({ request }) => {
      const { ids, ...rest } = (await request.json()) as { ids: string[] };
      requests.push({ ids, ...rest });
      sent.push(...ids.map((id) => `skip ${id}`));
      return HttpResponse.json({
        results: ids.map((id) => ({ id, success: id !== "gone" })),
      });
    }),
  );
  const queryClient = createTestQueryClient();
  render(<ReleasesPage />, {
    useMemoryRouter: true,
    route: "/releases?view=mine",
    queryClient,
  });
  await screen.findByText(rows[0].ComicName ?? "");
  // An answer that comes later renders the rows again, whatever is typed.
  await waitFor(() => expect(queryClient.isFetching()).toBe(0));
  await settled();
  const box = screen.getByLabelText<HTMLInputElement>("Filter releases");
  return { box, sent, requests };
}

const names = () =>
  screen
    .queryAllByRole("checkbox", { name: /^Select (?!all)/ })
    .map((tick) => tick.getAttribute("aria-label")?.replace("Select ", ""));
const type = (box: HTMLInputElement, value: string) =>
  fireEvent.change(box, { target: { value } });
const press = (name: string) =>
  fireEvent.click(screen.getByRole("button", { name }));
const selectAll = () =>
  fireEvent.click(screen.getByLabelText("Select all rows"));
const settled = () => act(() => new Promise((done) => setTimeout(done, 50)));

describe("typing in the Releases filter", () => {
  it("shows the letter first and renders no row for it", async () => {
    const { box } = await openReleases();
    vi.mocked(releaseNumber).mockClear();

    act(() => {
      type(box, "zorro");
      expect(box.value).toBe("zorro");
      expect(names()).toEqual(["Batman", "Superman", "Zorro"]);
      expect(releaseNumber).not.toHaveBeenCalled();
    });

    expect(names()).toEqual(["Zorro"]);
    // The row that stays is already right.
    expect(releaseNumber).not.toHaveBeenCalled();
  });

  it("finds a series or publisher typed without its marks", async () => {
    const { box } = await openReleases([
      issue("spi", "Amazing Spider-Man", "Harbor"),
      issue("zor", "Zorro", "Dog-Ear"),
      issue("bat", "Batman", "Harbor"),
    ]);

    act(() => type(box, "spiderman"));
    expect(names()).toEqual(["Amazing Spider-Man"]);
    act(() => type(box, "dog ear"));
    expect(names()).toEqual(["Zorro"]);
  });

  it("renders only the row that was ticked", async () => {
    await openReleases();
    vi.mocked(releaseNumber).mockClear();

    fireEvent.click(screen.getByLabelText("Select Zorro"));

    expect(
      new Set(
        vi.mocked(releaseNumber).mock.calls.map(([row]) => row.ComicName),
      ),
    ).toEqual(new Set(["Zorro"]));
    expect(screen.getByText("1 issue selected")).toBeTruthy();
  });

  it("never flashes the empty state before the rows are gone", async () => {
    const { box } = await openReleases();

    act(() => {
      type(box, "no such book");
      expect(names()).toHaveLength(3);
      expect(screen.queryByText("Nothing matches that filter")).toBeNull();
    });
    expect(screen.getByText("Nothing matches that filter")).toBeTruthy();
  });
});

describe.each([
  { button: "Mark Wanted", verb: "queue" },
  { button: "Skip", verb: "skip" },
])("$button in the same tick as a key press", ({ button, verb }) => {
  // Every row has a Skip of its own; the bar's is the last one.
  const pressBar = () =>
    fireEvent.click(screen.getAllByRole("button", { name: button }).at(-1)!);

  it("acts on the ticked rows the box still matches, and only those", async () => {
    const { box, sent } = await openReleases();
    selectAll();

    act(() => {
      type(box, "harbor");
      pressBar();
    });

    await waitFor(() => expect(sent).toHaveLength(2));
    await settled();
    expect(sent).toEqual([`${verb} bat`, `${verb} sup`]);
  });

  it("acts on every ticked row when the box was just cleared", async () => {
    const { box, sent } = await openReleases();
    type(box, "harbor");
    selectAll();

    act(() => {
      type(box, "");
      pressBar();
    });

    await waitFor(() => expect(sent).toHaveLength(2));
    await settled();
    expect(sent).toEqual([`${verb} bat`, `${verb} sup`]);
  });

  it("follows the last of several key presses", async () => {
    const { box, sent } = await openReleases();
    selectAll();

    act(() => {
      type(box, "harbor");
      type(box, "");
      type(box, "o");
      type(box, "orbit");
      pressBar();
    });

    await waitFor(() => expect(sent).toHaveLength(1));
    await settled();
    expect(sent).toEqual([`${verb} zor`]);
  });

  it("does nothing when the box matches no ticked row", async () => {
    const { box, sent } = await openReleases();
    fireEvent.click(screen.getByLabelText("Select Zorro"));

    act(() => {
      type(box, "harbor");
      pressBar();
    });
    await settled();

    expect(sent).toEqual([]);
    expect(screen.queryByText(/0 issues/)).toBeNull();
    expect(screen.queryByText(/issues? selected/)).toBeNull();
  });

  it("never reaches back to the week before", async () => {
    const { box, sent } = await openReleases();
    selectAll();

    act(() => {
      type(box, "zorro");
      press("Next week");
    });
    await waitFor(() => expect(names()).toEqual(["Zorro"]));
    await settled();
    expect(box.value).toBe("zorro");
    expect(screen.queryByText(/issues? selected/)).toBeNull();

    selectAll();
    pressBar();

    await waitFor(() => expect(sent).toHaveLength(1));
    await settled();
    expect(sent).toEqual([`${verb} zor-2`]);
  });
});

describe("Mark Wanted next to issues you have", () => {
  const owned = (id: string, name: string, Status: string) => ({
    ...issue(id, name, "Harbor"),
    Status,
  });

  it("leaves them alone and says so", async () => {
    const { sent } = await openReleases([
      ...THIS_WEEK,
      owned("have", "Aquaman", "Downloaded"),
      owned("kept", "Flash", "Archived"),
    ]);
    selectAll();
    press("Mark Wanted");

    await screen.findByText("3 issues queued");
    expect(
      screen.getByText("2 issues you already have were left as they are"),
    ).toBeTruthy();
    expect(sent).toEqual(["queue bat", "queue sup", "queue zor"]);
    expect(screen.queryByText(/issues? selected/)).toBeNull();
  });

  it("still gets a new copy when nothing else is ticked", async () => {
    const { sent } = await openReleases([
      ...THIS_WEEK,
      owned("have", "Aquaman", "Downloaded"),
    ]);
    fireEvent.click(screen.getByLabelText("Select Aquaman"));
    press("Mark Wanted");

    await screen.findByText("1 issue queued");
    expect(sent).toEqual(["queue have"]);
    expect(screen.queryByText(/already have/)).toBeNull();
  });
});

describe("Skip on the ticked rows", () => {
  const skipAll = () => {
    selectAll();
    fireEvent.click(screen.getAllByRole("button", { name: "Skip" }).at(-1)!);
  };

  it("asks once for all of them", async () => {
    const { requests } = await openReleases();
    skipAll();

    await screen.findByText("3 issues skipped");
    expect(requests).toEqual([
      { ids: ["bat", "sup", "zor"], status: "Skipped" },
    ]);
    expect(screen.queryByText(/issues? selected/)).toBeNull();
  });

  it("keeps a row that failed ticked", async () => {
    await openReleases([...THIS_WEEK, issue("gone", "Ghost", "Orbit")]);
    skipAll();

    await screen.findByText("1 issue selected");
    expect(
      screen.getByLabelText("Select Ghost").getAttribute("aria-checked"),
    ).toBe("true");
  });

  it.each([null, ""])("still skips the others when an id is %j", async (id) => {
    const { requests } = await openReleases([
      { ...issue("x", "Unlisted", "Harbor"), IssueID: id as never },
      ...THIS_WEEK,
    ]);
    skipAll();

    await waitFor(() => expect(requests).toHaveLength(1));
    // The server turns the whole request away for an id without text.
    expect(requests[0]).toMatchObject({
      ids: expect.arrayContaining(["bat", "sup", "zor"]),
    });
    expect(
      (requests[0] as { ids: unknown[] }).ids.every(
        (id) => typeof id === "string" && id.trim() !== "",
      ),
    ).toBe(true);
  });
});

it("drops the selection when Clear Selection follows a key press", async () => {
  const { box, sent } = await openReleases();
  selectAll();

  act(() => {
    type(box, "harbor");
    press("Clear Selection");
  });

  expect(names()).toEqual(["Batman", "Superman"]);
  expect(screen.queryByText(/issues? selected/)).toBeNull();
  expect(sent).toEqual([]);
});

it("adds every row of a long week, ready to be selected", async () => {
  const many = Array.from({ length: 205 }, (_, n) =>
    issue(`i-${n}`, `Series ${String(n).padStart(3, "0")}`, "Harbor"),
  );
  await openReleases(many);
  // Rows arrive in steps, and each can take over a second on a busy machine.
  await waitFor(() => expect(names()).toHaveLength(205), { timeout: 20_000 });

  expect(names()).toEqual(many.map((row) => row.ComicName));
  selectAll();
  expect(screen.getByText("205 issues selected")).toBeTruthy();
}, 30_000);

describe("the columns", () => {
  it("stay the same between renders, and move on with the clock", () => {
    vi.useFakeTimers({
      toFake: ["Date"],
      now: new Date("2026-10-14T12:00:05"),
    });
    const { result, rerender } = renderHook(
      () => useUpcomingColumns(undefined, "2026-10-14"),
      { wrapper: createAllProviders() },
    );
    const first = result.current;

    rerender();
    expect(result.current).toBe(first);

    // "1m ago" is read in its own cell, so a new minute makes no new columns.
    vi.setSystemTime(new Date("2026-10-14T12:01:05"));
    rerender();
    expect(result.current).toBe(first);
  });
});

describe("a row somebody is using", () => {
  const link = (name: string) => screen.getByRole("link", { name });

  it("stays while another row is being skipped", async () => {
    await openReleases();
    let answer = () => {};
    server.use(
      http.put("/api/series/issues/:id/:action", async () => {
        await new Promise<void>((done) => (answer = done));
        return HttpResponse.json({ success: true });
      }),
    );
    const zorro = link("Zorro");
    zorro.focus();
    const skip = () =>
      screen.getAllByRole<HTMLButtonElement>("button", { name: "Skip" })[0];

    fireEvent.click(skip());
    await waitFor(() => expect(skip().disabled).toBe(true));
    expect(document.activeElement).toBe(zorro);

    answer();
    await waitFor(() => expect(skip().disabled).toBe(false));
    expect(document.activeElement).toBe(zorro);
  });
});
