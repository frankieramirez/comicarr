import { afterEach, describe, expect, it } from "vitest";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { server } from "../mocks/server";
import {
  createTestQueryClient,
  render,
  screen,
  waitFor,
  within,
} from "../test-utils";
import AttentionPage from "@/pages/AttentionPage";
import { AttentionBand } from "@/components/activity/timeline/AttentionBand";
import { activateLocale } from "@/lib/i18n";

interface BatchRequest {
  action: string;
  release_keys: string[];
}

function group(overrides = {}) {
  return {
    group_key: "42|postprocess_error",
    comicid: "42",
    series_label: "Saga",
    base_reason: "postprocess_error",
    reason_phrase: "post-processing failed",
    member_count: 2,
    newest_updated_at: "2026-08-03 12:00:00",
    oldest_updated_at: "2026-08-03 11:00:00",
    stage: "manual_review",
    available_actions: ["import", "search_again", "stop_wanting"],
    members: [
      {
        release_key: "rk-1",
        issue_label: "Saga #1",
        issueid: "iss-1",
        stage: "manual_review",
        available_actions: ["import", "search_again", "stop_wanting"],
        updated_date: "2026-08-03 12:00:00",
      },
      {
        release_key: "rk-2",
        issue_label: "Saga #2",
        issueid: "iss-2",
        stage: "manual_review",
        available_actions: ["import", "search_again", "stop_wanting"],
        updated_date: "2026-08-03 11:00:00",
      },
    ],
    ...overrides,
  };
}

function bigGroup(count: number, gone: Set<string> = new Set()) {
  const members = Array.from({ length: count }, (_, i) => ({
    release_key: `lt-${i}`,
    issue_label: `Looney Tunes #${i + 1}`,
    issueid: `lt-iss-${i}`,
    stage: "manual_review",
    available_actions: ["import", "search_again", "stop_wanting"],
    updated_date: "2026-08-03 12:00:00",
  })).filter((member) => !gone.has(member.release_key));
  return group({
    group_key: "big|r",
    series_label: "Looney Tunes",
    member_count: members.length,
    members,
  });
}

/**
 * A list the resolve requests really shrink. `hold` runs before each answer,
 * so a test can keep a request open or break it.
 */
function liveList(
  count: number,
  hold: (request: number) => Promise<void> | void = () => {},
) {
  const gone = new Set<string>();
  const requests: BatchRequest[] = [];
  server.use(
    http.get("/api/attention", () => {
      const left = count - gone.size;
      return HttpResponse.json({
        results: left ? [bigGroup(count, gone)] : [],
        total: left ? 1 : 0,
        member_total: left,
        preview_cap: 5,
      });
    }),
    http.post("/api/attention/resolve", async ({ request }) => {
      const body = (await request.json()) as BatchRequest;
      requests.push(body);
      try {
        await hold(requests.length);
      } catch {
        return HttpResponse.error();
      }
      body.release_keys.forEach((key) => gone.add(key));
      return HttpResponse.json({
        success: true,
        partial: false,
        action: body.action,
        requested: body.release_keys.length,
        processed: body.release_keys.length,
        succeeded: body.release_keys.length,
        failed: 0,
        capped: false,
        skipped_for_cap: 0,
        cap: 25,
        results: body.release_keys.map((release_key) => ({
          release_key,
          ok: true,
          status: "ignored",
        })),
      });
    }),
  );
  return { requests };
}

const openPage = (queryClient = createTestQueryClient()) =>
  render(<AttentionPage />, {
    route: "/activity/attention",
    useMemoryRouter: true,
    queryClient,
  });

/** Selects all rows and confirms “Stop wanting” in the dialog. */
async function stopWantingAll(count: number) {
  const user = userEvent.setup();
  await user.click(
    await screen.findByRole("checkbox", { name: `Select all ${count} issues` }),
  );
  const bar = screen.getByRole("group", { name: "Selected issues" });
  await user.click(within(bar).getByRole("button", { name: "Stop wanting…" }));
  const dialog = await screen.findByRole("dialog");
  return { user, dialog };
}

/**
 * A group whose members really are at different stages — the shape an older
 * Comicarr could have left in `pipeline_journal`, since unresolved band rows
 * are never pruned.
 */
function mixedGroup() {
  return group({
    group_key: "mixed|r",
    series_label: "Mixed Series",
    stage: "mixed",
    available_actions: [],
    members: [
      {
        release_key: "rk-review",
        issue_label: "Mixed Series #1",
        issueid: "iss-1",
        stage: "manual_review",
        available_actions: ["import", "search_again", "stop_wanting"],
        updated_date: "2026-08-03 12:00:00",
      },
      {
        release_key: "rk-failed",
        issue_label: "Mixed Series #2",
        issueid: "iss-2",
        stage: "failed",
        available_actions: ["retry", "stop_wanting"],
        updated_date: "2026-08-03 11:00:00",
      },
    ],
  });
}

function bandHandler(groups: ReturnType<typeof group>[]) {
  return http.get("/api/attention", () =>
    HttpResponse.json({
      results: groups,
      total: groups.length,
      member_total: groups.reduce((n, g) => n + g.member_count, 0),
      preview_cap: 5,
    }),
  );
}

describe("AttentionPage", () => {
  it("shows every group — this surface is not bounded like the band", async () => {
    server.use(
      bandHandler(
        Array.from({ length: 9 }, (_, i) =>
          group({
            group_key: `${i}|r`,
            comicid: String(i),
            series_label: `S${i}`,
          }),
        ),
      ),
    );

    render(<AttentionPage />, {
      route: "/activity/attention",
      useMemoryRouter: true,
    });

    expect(await screen.findByText("S0")).toBeTruthy();
    expect(screen.getByText("S8")).toBeTruthy();
  });

  it("asks which file it is when one issue is selected for import", async () => {
    const asked: (string | null)[] = [];
    const [first, second] = ["#1", "#2"].map((number, i) => ({
      release_key: `rk-${i + 1}`,
      issue_label: `Saga ${number}`,
      issueid: `iss-${i + 1}`,
      stage: "manual_review",
      available_actions: ["import", "search_again", "stop_wanting"],
      updated_date: "2026-08-03 12:00:00",
    }));
    server.use(
      bandHandler([group({ member_count: 2, members: [first, second] })]),
      http.get("/api/attention/import-source", ({ request }) => {
        asked.push(new URL(request.url).searchParams.get("release_key"));
        return HttpResponse.json({ nzb_name: "x.cbz", nzb_folder: "/done" });
      }),
    );
    openPage();
    const user = userEvent.setup();
    await user.click(
      await screen.findByRole("button", { name: "show 2 issues" }),
    );
    await user.click(screen.getByRole("checkbox", { name: "Select Saga #2" }));
    const bar = screen.getByRole("group", { name: "Selected issues" });
    await user.click(within(bar).getByRole("button", { name: "Import" }));

    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Import Saga #2")).toBeTruthy();
    await waitFor(() => expect(asked).toEqual(["rk-2"]));
  });

  it("fans a group action out over every member and reports partials", async () => {
    const requests: BatchRequest[] = [];
    server.use(
      bandHandler([group()]),
      http.post("/api/attention/resolve", async ({ request }) => {
        const body = (await request.json()) as BatchRequest;
        requests.push(body);
        return HttpResponse.json({
          success: true,
          partial: true,
          action: body.action,
          requested: 2,
          processed: 2,
          succeeded: 1,
          failed: 1,
          capped: false,
          skipped_for_cap: 0,
          cap: 25,
          results: [],
        });
      }),
    );

    const user = userEvent.setup();
    render(<AttentionPage />, {
      route: "/activity/attention",
      useMemoryRouter: true,
    });

    await screen.findByText("Saga");
    await user.click(screen.getByRole("button", { name: "Search again" }));

    await waitFor(() => {
      expect(requests).toEqual([
        { action: "search_again", release_keys: ["rk-1", "rk-2"] },
      ]);
    });
    // A partial result is a summary, never a blocking modal.
    expect(
      await screen.findByText("Search again 1 of 2 — 1 still needs attention."),
    ).toBeTruthy();
  });

  it("says why each row failed when no row could be resolved", async () => {
    server.use(
      bandHandler([group()]),
      http.post("/api/attention/resolve", async ({ request }) => {
        const body = (await request.json()) as BatchRequest;
        return HttpResponse.json(
          {
            success: false,
            partial: false,
            action: body.action,
            requested: 2,
            processed: 2,
            succeeded: 0,
            failed: 2,
            capped: false,
            skipped_for_cap: 0,
            cap: 25,
            error: "No rows could be resolved",
            detail: "No rows could be resolved",
            results: [
              {
                release_key: "rk-1",
                ok: false,
                status: "blocked",
                error: "Search is blocked",
                problem: "search_blocked",
                status_code: 409,
              },
              {
                release_key: "rk-2",
                ok: false,
                status: "failed",
                error: "No matching issue, annual, or story-arc row to re-want",
                problem: "issue_not_found",
                status_code: 404,
              },
            ],
          },
          { status: 409 },
        );
      }),
    );

    const user = userEvent.setup();
    render(<AttentionPage />, {
      route: "/activity/attention",
      useMemoryRouter: true,
    });

    await screen.findByText("Saga");
    await user.click(screen.getByRole("button", { name: "Search again" }));

    expect(
      await screen.findByText("“Search again” did not work for 2 issues."),
    ).toBeTruthy();
    const toast = screen.getByTestId("toast");
    expect(toast.textContent).toContain(
      "1 issue: Searching is blocked right now. Check Activity → Health for the cause.",
    );
    expect(toast.textContent).toContain(
      "1 issue: The issue is no longer in your library.",
    );
    expect(toast.textContent).not.toContain("No rows could be resolved");
  });

  it("adds the reason for the rows a partial batch left behind", async () => {
    server.use(
      bandHandler([group()]),
      http.post("/api/attention/resolve", async ({ request }) => {
        const body = (await request.json()) as BatchRequest;
        return HttpResponse.json({
          success: true,
          partial: true,
          action: body.action,
          requested: 2,
          processed: 2,
          succeeded: 1,
          failed: 1,
          capped: false,
          skipped_for_cap: 0,
          cap: 25,
          results: [
            { release_key: "rk-1", ok: true, status: "retried", error: null },
            {
              release_key: "rk-2",
              ok: false,
              status: "failed",
              error: "A reason this build has no words for",
              problem: "some_future_problem",
              status_code: 500,
            },
          ],
        });
      }),
    );

    const user = userEvent.setup();
    render(<AttentionPage />, {
      route: "/activity/attention",
      useMemoryRouter: true,
    });

    await screen.findByText("Saga");
    await user.click(screen.getByRole("button", { name: "Search again" }));

    const toast = await screen.findByTestId("toast");
    expect(toast.textContent).toContain(
      "Search again 1 of 2 — 1 still needs attention.",
    );
    // An unknown code falls back to the server's own sentence.
    expect(toast.textContent).toContain(
      "1 issue: A reason this build has no words for",
    );
  });

  it("confirms before stop-wanting more than one issue", async () => {
    const requests: BatchRequest[] = [];
    server.use(
      bandHandler([group()]),
      http.post("/api/attention/resolve", async ({ request }) => {
        requests.push((await request.json()) as BatchRequest);
        return HttpResponse.json({
          success: true,
          partial: false,
          action: "stop_wanting",
          requested: 2,
          processed: 2,
          succeeded: 2,
          failed: 0,
          capped: false,
          skipped_for_cap: 0,
          cap: 25,
          results: [],
        });
      }),
    );

    const user = userEvent.setup();
    render(<AttentionPage />, {
      route: "/activity/attention",
      useMemoryRouter: true,
    });

    await screen.findByText("Saga");
    await user.click(screen.getByRole("button", { name: "Stop wanting…" }));

    // Nothing has been sent yet — the consequence has to be read first.
    expect(requests).toEqual([]);
    expect(
      await screen.findByText(/will be marked ignored in your library/),
    ).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Stop wanting" }));
    await waitFor(() => {
      expect(requests).toEqual([
        { action: "stop_wanting", release_keys: ["rk-1", "rk-2"] },
      ]);
    });
  });

  it("offers no group action when a group's members are at mixed stages", async () => {
    server.use(bandHandler([mixedGroup()]));

    render(<AttentionPage />, {
      route: "/activity/attention",
      useMemoryRouter: true,
    });

    await screen.findByText("Mixed Series");
    expect(
      screen.getByText(
        "these issues stopped at different stages — pick the ones you mean",
      ),
    ).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    // Rows are shown without a click — otherwise the group reads as a dead end.
    expect(screen.getByText("Mixed Series #1")).toBeTruthy();
    expect(screen.getByText("Mixed Series #2")).toBeTruthy();
  });

  it("resolves an individual row inside a mixed-stage group", async () => {
    const requests: BatchRequest[] = [];
    server.use(
      bandHandler([mixedGroup()]),
      http.post("/api/attention/resolve", async ({ request }) => {
        const body = (await request.json()) as BatchRequest;
        requests.push(body);
        return HttpResponse.json({
          success: true,
          partial: false,
          action: body.action,
          requested: 1,
          processed: 1,
          succeeded: 1,
          failed: 0,
          capped: false,
          skipped_for_cap: 0,
          cap: 25,
          results: [],
        });
      }),
    );

    const user = userEvent.setup();
    render(<AttentionPage />, {
      route: "/activity/attention",
      useMemoryRouter: true,
    });

    await screen.findByText("Mixed Series");
    // Pick only the `failed` row — Retry is legal for it and for nothing else.
    await user.click(
      screen.getByRole("checkbox", { name: "Select Mixed Series #2" }),
    );

    await user.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => {
      expect(requests).toEqual([
        { action: "retry", release_keys: ["rk-failed"] },
      ]);
    });
  });

  it("says so when a cross-stage selection shares no action", async () => {
    server.use(bandHandler([mixedGroup()]));

    const user = userEvent.setup();
    render(<AttentionPage />, {
      route: "/activity/attention",
      useMemoryRouter: true,
    });

    await screen.findByText("Mixed Series");
    await user.click(
      screen.getByRole("checkbox", {
        name: "Select all 2 in Mixed Series",
      }),
    );

    // One group, both its rows — the bar counts problems and issues separately.
    const bar = screen.getByRole("group", { name: "Selected issues" });
    expect(within(bar).getByText("1 problem · 2 issues")).toBeTruthy();
    // `stop_wanting` is the one action both stages admit, so it stays offered;
    // Retry and Import do not, because they'd be illegal for half the rows.
    expect(screen.getByRole("button", { name: "Stop wanting…" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Import" })).toBeNull();
  });

  it("says which actions take 25 at a time before the operator commits", async () => {
    server.use(bandHandler([bigGroup(30)]));

    const user = userEvent.setup();
    openPage();

    await screen.findByText("Looney Tunes");
    await user.click(
      screen.getByRole("checkbox", { name: "Select all 30 in Looney Tunes" }),
    );

    const bar = screen.getByRole("group", { name: "Selected issues" });
    expect(within(bar).getByText("1 problem · 30 issues")).toBeTruthy();
    expect(
      within(bar).getByText(
        "Stop wanting takes all of them. Other actions take 25 at a time and leave the rest here.",
      ),
    ).toBeTruthy();
  });

  it("stops wanting all 60 selected issues after one confirmation that says 60", async () => {
    const { requests } = liveList(60);
    openPage();
    const { user, dialog } = await stopWantingAll(60);

    expect(within(dialog).getByText("Stop wanting 60 issues?")).toBeTruthy();
    expect(
      within(dialog).getByText(/^These 60 issues in Looney Tunes/),
    ).toBeTruthy();
    expect(within(dialog).getByText(/keep this tab open/)).toBeTruthy();
    expect(requests).toEqual([]);

    await user.click(
      within(dialog).getByRole("button", { name: "Stop wanting" }),
    );

    expect(await screen.findByText("Stop wanting — 60 issues.")).toBeTruthy();
    expect(requests.map((r) => r.release_keys.length)).toEqual([25, 25, 10]);
    await waitFor(() => expect(screen.queryByText("Looney Tunes")).toBeNull());
    expect(screen.queryByTestId("stop-wanting-progress")).toBeNull();
  });

  it("shows a run to a page opened during it, and starts no second one", async () => {
    const open: (() => void)[] = [];
    const { requests } = liveList(60, () => {
      return new Promise<void>((resolve) => open.push(resolve));
    });
    const queryClient = createTestQueryClient();
    const first = openPage(queryClient);
    const { user, dialog } = await stopWantingAll(60);
    await user.click(
      within(dialog).getByRole("button", { name: "Stop wanting" }),
    );
    await waitFor(() => expect(open).toHaveLength(1));
    first.unmount();

    openPage(queryClient);
    const progress = await screen.findByTestId("stop-wanting-progress");
    expect(progress.textContent).toContain("0 of 60 issues done");
    const button = await screen.findByRole("button", { name: "Stop wanting…" });
    expect((button as HTMLButtonElement).disabled).toBe(true);

    open[0]();
    await waitFor(() =>
      expect(
        within(screen.getByTestId("stop-wanting-progress"))
          .getByRole("progressbar")
          .getAttribute("aria-valuenow"),
      ).toBe("25"),
    );
    await waitFor(() => expect(open).toHaveLength(2));
    open[1]();
    await waitFor(() => expect(open).toHaveLength(3));
    open[2]();

    await waitFor(() => expect(screen.queryByText("Looney Tunes")).toBeNull());
    expect(requests).toHaveLength(3);
  });

  it("can be stopped during a run and keeps the rest selected", async () => {
    const open: (() => void)[] = [];
    const { requests } = liveList(60, () => {
      return new Promise<void>((resolve) => open.push(resolve));
    });
    openPage();
    const { user, dialog } = await stopWantingAll(60);
    await user.click(
      within(dialog).getByRole("button", { name: "Stop wanting" }),
    );
    await waitFor(() => expect(open).toHaveLength(1));

    const progress = await screen.findByTestId("stop-wanting-progress");
    const stop = within(progress).getByRole("button", { name: "Stop" });
    await user.click(stop);
    expect((stop as HTMLButtonElement).disabled).toBe(true);
    open[0]();

    expect(
      await screen.findByText("“Stop wanting” stopped before the end."),
    ).toBeTruthy();
    expect(
      await screen.findByRole("checkbox", { name: "Select all 35 issues" }),
    ).toBeTruthy();
    expect(requests).toHaveLength(1);
  });

  it("says what is done and what is left when the connection breaks", async () => {
    liveList(60, (request) => {
      if (request === 2) throw new Error("cut");
    });
    openPage();
    const { user, dialog } = await stopWantingAll(60);
    await user.click(
      within(dialog).getByRole("button", { name: "Stop wanting" }),
    );

    expect(
      await screen.findByText("“Stop wanting” stopped before the end."),
    ).toBeTruthy();
    expect(screen.getByTestId("toast").textContent).toContain(
      "25 of 60 issues done, up to 35 left.",
    );
    // The list is read again, and what is left is still selected.
    expect(
      await screen.findByRole("checkbox", { name: "Select all 35 issues" }),
    ).toBeTruthy();
    const bar = screen.getByRole("group", { name: "Selected issues" });
    expect(within(bar).getByText("1 problem · 35 issues")).toBeTruthy();
    const again = within(bar).getByRole("button", { name: "Stop wanting…" });
    expect((again as HTMLButtonElement).disabled).toBe(false);
  });

  it("filters by stage without hiding the rest of the queue permanently", async () => {
    server.use(
      bandHandler([
        group({ group_key: "a|r", series_label: "Review Series" }),
        group({
          group_key: "b|r",
          series_label: "Failed Series",
          stage: "failed",
          available_actions: ["retry", "stop_wanting"],
        }),
      ]),
    );

    const user = userEvent.setup();
    render(<AttentionPage />, {
      route: "/activity/attention",
      useMemoryRouter: true,
    });

    await screen.findByText("Review Series");
    await user.click(screen.getByRole("button", { name: "Failed" }));

    expect(screen.queryByText("Review Series")).toBeNull();
    expect(screen.getByText("Failed Series")).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "All" }));
    expect(screen.getByText("Review Series")).toBeTruthy();
  });

  it("opens the group a band card deep-linked to, and lets it be collapsed", async () => {
    server.use(
      bandHandler([
        group({ group_key: "a|r", series_label: "Quiet Series" }),
        group({ group_key: "b|r", series_label: "Linked Series" }),
      ]),
    );

    const user = userEvent.setup();
    render(<AttentionPage />, {
      route: "/activity/attention?group=b%7Cr",
      useMemoryRouter: true,
    });

    await screen.findByText("Linked Series");
    // The deep-linked group is open; its sibling is not.
    expect(screen.getByText("Saga #1")).toBeTruthy();
    expect(screen.getAllByText("Saga #1")).toHaveLength(1);

    await user.click(screen.getByRole("button", { name: "hide issues" }));
    expect(screen.queryByText("Saga #1")).toBeNull();
  });

  it("says so plainly when nothing needs attention", async () => {
    server.use(bandHandler([]), keyedConfig);

    render(<AttentionPage />, {
      route: "/activity/attention",
      useMemoryRouter: true,
    });

    expect(
      await screen.findByText("Nothing needs your attention"),
    ).toBeTruthy();
  });

  it("lists a failing job and a search blocker instead of saying all clear (#1493)", async () => {
    const now = Math.floor(Date.now() / 1000);
    server.use(
      bandHandler([]),
      keyedConfig,
      http.get("/api/system/jobs", () =>
        HttpResponse.json({
          jobs: [
            {
              id: "rss",
              name: "RSS Feeds",
              next_run_time: new Date((now + 600) * 1000).toISOString(),
              state: "error",
              status: "Error",
              dispatch: {
                state: "error",
                last_attempt: now - 60,
                last_success: now - 86400,
                last_failure: now - 60,
                last_error: "Feed returned HTTP 503",
              },
            },
          ],
        }),
      ),
      http.get("/api/search/health", () =>
        HttpResponse.json({
          viable_route: false,
          routes: {
            nzb: { ready: false, reason: "provider_not_configured" },
            torrent: { ready: false, reason: "provider_not_configured" },
            ddl: { ready: false, reason: "provider_not_configured" },
          },
          workers: { search: { state: "idle", alive: true, healthy: true } },
          maintenance: { blocked: false },
          blocked_producer_count: 0,
          providers: [],
        }),
      ),
    );

    render(<AttentionPage />, {
      route: "/activity/attention",
      useMemoryRouter: true,
    });

    expect(await screen.findByText("RSS check is failing")).toBeTruthy();
    expect(screen.getByText("Feed returned HTTP 503")).toBeTruthy();
    expect(
      await screen.findByText("No indexer, so nothing can be searched"),
    ).toBeTruthy();
    expect(
      screen.getByRole("link", { name: "Open Health" }).getAttribute("href"),
    ).toBe("/activity?view=health");
    expect(
      screen.getByRole("button", { name: "Run RSS check now" }),
    ).toBeTruthy();
    expect(screen.queryByText("Nothing needs your attention")).toBeNull();
  });

  it("flags a missing Comic Vine key with a link to Sources and keys", async () => {
    server.use(
      bandHandler([]),
      http.get("/api/config", () =>
        HttpResponse.json({
          comicvine_enabled: true,
          comicvine_api_set: false,
        }),
      ),
    );

    render(<AttentionPage />, {
      route: "/activity/attention",
      useMemoryRouter: true,
    });

    expect(
      await screen.findByText(
        "No Comic Vine API key, so comics can't be searched or refreshed",
      ),
    ).toBeTruthy();
    expect(
      screen
        .getByRole("link", { name: "Open Sources and keys" })
        .getAttribute("href"),
    ).toBe("/settings?section=api");
  });
});

const keyedConfig = http.get("/api/config", () =>
  HttpResponse.json({ comicvine_enabled: true, comicvine_api_set: true }),
);

describe("the reason in the reader's language", () => {
  afterEach(() => activateLocale("en"));

  const groups = [
    group(),
    group({
      group_key: "43|untraceable_record",
      series_label: "Monstress",
      base_reason: "untraceable_record",
      reason_phrase:
        "no release name was saved for this download, so there is nothing to import",
    }),
    group({
      group_key: "44|",
      series_label: "Paper Girls",
      base_reason: null,
      reason_phrase: "something went wrong",
    }),
    group({
      group_key: "46|an_old_code",
      series_label: "Black Science",
      base_reason: "an_old_code",
      reason_phrase: "something went wrong",
    }),
    group({
      group_key: "45|from_a_newer_server",
      series_label: "Descender",
      base_reason: "from_a_newer_server",
      reason_phrase: "a phrase this build has no words for",
    }),
  ];

  it("shows it on the page and finds it by the words shown", async () => {
    await activateLocale("de");
    server.use(bandHandler(groups));
    openPage();

    expect(
      await screen.findByText("Nachbearbeitung fehlgeschlagen"),
    ).toBeTruthy();
    expect(
      screen.getByText(/für diesen Download wurde kein Release-Name/),
    ).toBeTruthy();
    expect(screen.getAllByText("etwas ist schiefgelaufen")).toHaveLength(2);
    // Never hide what the server says about a code this build does not know.
    expect(
      screen.getByText("a phrase this build has no words for"),
    ).toBeTruthy();

    await userEvent.type(screen.getByRole("textbox"), "Nachbearbeitung");
    await waitFor(() => expect(screen.queryByText("Monstress")).toBeNull());
    expect(screen.getByText("Saga")).toBeTruthy();
  });

  it("shows it on the cards above the timeline", async () => {
    await activateLocale("de");
    render(
      <AttentionBand
        groups={groups.slice(0, 1)}
        total={1}
        memberTotal={2}
        previewCap={5}
      />,
      { useMemoryRouter: true },
    );
    expect(screen.getByText("Nachbearbeitung fehlgeschlagen")).toBeTruthy();
  });
});
