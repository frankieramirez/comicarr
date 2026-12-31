import { afterEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { render } from "../test-utils";
import { server } from "../mocks/server";
import NewRunBanner from "@/components/releases/NewRunBanner";
import ReleasesPage from "@/pages/ReleasesPage";
import { useAddFromWeek } from "@/hooks/useWeekly";
import type { NewRun } from "@/hooks/useNewRuns";

const newRun = (name: string, over: Partial<NewRun> = {}): NewRun => ({
  key: name,
  comic_id: name,
  name,
  year: "2023",
  issue: "1",
  date: "2023-05-17",
  follows: { comic_id: "110496", name, year: "2018" },
  ...over,
});

/** A server that takes a run off its list once it is added or hidden. */
function serve(runs: NewRun[], wants = true) {
  const sent = vi.fn();
  let left = runs;
  server.use(
    http.get("/api/weekly/new-runs", ({ request }) => {
      sent("read", new URL(request.url).searchParams.get("series"));
      return HttpResponse.json({ runs: left, wants });
    }),
    http.post("/api/weekly/new-runs/:answer", async ({ params, request }) => {
      const { key } = (await request.json()) as { key: string };
      sent(params.answer, key);
      left = left.filter((run) => run.key !== key);
      return HttpResponse.json({ success: true, want_queued: wants });
    }),
  );
  return sent;
}

function AddFromRow() {
  const add = useAddFromWeek();
  return (
    <button onClick={() => add.mutate({ rowid: 7, want: true })}>
      row add
    </button>
  );
}

describe("NewRunBanner", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("tells about one run and adds it on a press only", async () => {
    const sent = serve([newRun("Avengers")]);
    render(<NewRunBanner />);

    expect(
      await screen.findByText(
        "Avengers (2023) is a new run of a series you follow",
      ),
    ).toBeTruthy();
    expect(
      screen
        .getByRole("link", { name: "Avengers (2018)" })
        .getAttribute("href"),
    ).toBe("/library/110496");
    expect(sent).not.toHaveBeenCalledWith("add", expect.anything());

    await userEvent.click(
      screen.getByRole("button", { name: "Add Avengers (2023)" }),
    );

    expect(
      await screen.findByText(
        "Its issues will be marked Wanted once the series is added.",
      ),
    ).toBeTruthy();
    expect(sent).toHaveBeenCalledWith("add", "Avengers");
    expect(screen.queryByTestId("new-runs")).toBeNull();
  });

  it("hides a run and keeps the line when that could not be saved", async () => {
    const sent = serve([newRun("Avengers")]);
    server.use(
      http.post(
        "/api/weekly/new-runs/hide",
        () => HttpResponse.json({ detail: "Disk full" }, { status: 500 }),
        { once: true },
      ),
    );
    render(<NewRunBanner />);
    const hide = await screen.findByRole("button", {
      name: "Hide Avengers (2023)",
    });

    await userEvent.click(hide);
    expect(await screen.findByText("Disk full")).toBeTruthy();
    expect(screen.getByTestId("new-runs")).toBeTruthy();

    await userEvent.click(
      screen.getByRole("button", { name: "Hide Avengers (2023)" }),
    );
    await waitFor(() => expect(screen.queryByTestId("new-runs")).toBeNull());
    expect(sent).toHaveBeenCalledWith("hide", "Avengers");
  });

  it("shows two of five at first, and only their number on a phone", async () => {
    const five = ["Avengers", "Batman", "Daredevil", "Hulk", "Nova"];
    serve(five.map((name) => newRun(name)));
    const { unmount } = render(<NewRunBanner />);

    expect(
      await screen.findByText("5 new runs of series you follow"),
    ).toBeTruthy();
    expect(screen.getAllByRole("listitem")).toHaveLength(2);
    await userEvent.click(screen.getByRole("button", { name: "Show all" }));
    expect(screen.getAllByRole("listitem")).toHaveLength(5);
    unmount();

    vi.stubGlobal("innerWidth", 390);
    render(<NewRunBanner />);
    await screen.findByText("5 new runs of series you follow");
    expect(screen.queryAllByRole("listitem")).toHaveLength(0);
    await userEvent.click(screen.getByRole("button", { name: "Show all" }));
    expect(screen.getAllByRole("listitem")).toHaveLength(5);
  });

  it("asks for one series on its page, and does not promise Wanted when nothing is wanted by itself", async () => {
    const sent = serve([newRun("Avengers")], false);
    render(<NewRunBanner seriesId="110496" />);

    expect(
      await screen.findByText(/This series does not get its issues/),
    ).toBeTruthy();
    expect(screen.queryByText(/Add marks them all Wanted/)).toBeNull();
    expect(sent).toHaveBeenCalledWith("read", "110496");
  });

  it("goes away when the release row of the run was used to add it", async () => {
    serve([newRun("Avengers")]);
    render(
      <>
        <NewRunBanner />
        <AddFromRow />
      </>,
    );
    await screen.findByTestId("new-runs");
    server.use(
      http.get("/api/weekly/new-runs", () =>
        HttpResponse.json({ runs: [], wants: true }),
      ),
      http.post("/api/weekly/add", () => HttpResponse.json({ success: true })),
    );

    await userEvent.click(screen.getByRole("button", { name: "row add" }));
    await waitFor(() => expect(screen.queryByTestId("new-runs")).toBeNull());
  });

  it("opens the search when the source gives no ComicVine id", async () => {
    serve([newRun("Avengers", { comic_id: null })]);
    render(<NewRunBanner />);

    const link = await screen.findByRole("link", {
      name: "Add Avengers (2023)",
    });
    expect(link.getAttribute("href")).toBe("/search?q=Avengers&type=comic");
  });

  it("stands on this week's Releases and not above manga alone", async () => {
    serve([newRun("Avengers")]);
    render(<ReleasesPage />);
    expect(await screen.findByTestId("new-runs")).toBeTruthy();

    await userEvent.click(screen.getByRole("button", { name: /^Manga/ }));
    expect(screen.queryByTestId("new-runs")).toBeNull();
  });
});
