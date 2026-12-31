import { describe, expect, it, vi } from "vitest";
import { waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { server } from "../mocks/server";
import { render, screen } from "../test-utils";
import { ApiError } from "@/lib/api";
import { ReleaseReviewSheet } from "@/components/releases/ReleaseReviewSheet";

describe("ReleaseReviewSheet", () => {
  const issue = {
    IssueID: "issue-1",
    ComicID: "comic-1",
    ComicName: "Example",
    Issue_Number: "1",
    IssueNumber: "1",
    Status: "Wanted",
  };

  function sessionCandidate(accepted: boolean, overrideable: boolean) {
    return {
      candidate_id: "candidate-1",
      state: "available",
      candidate: {
        title: "Example 001 (2026) (Digital)",
        provider: "Indexer",
        source_kind: "usenet",
        published_at: "2026-08-12T04:00:00Z",
        size_bytes: 98_000_000,
        pack: false,
        metrics: { grabs: 8 },
      },
      verdict: {
        status: accepted ? "accepted" : "rejected",
        accepted,
        overrideable,
        reason_code: accepted ? "accepted.issue" : "ignored.search_word",
        reasons: [
          {
            code: accepted ? "accepted.issue" : "ignored.search_word",
            message: accepted
              ? "Issue, year, and volume match"
              : "Contains a configured ignored word",
          },
        ],
        match_kind: accepted ? "standard" : "none",
      },
    };
  }

  function handleSession(accepted: boolean, overrideable: boolean) {
    server.use(
      http.get("/api/search/interactive/session-1", () =>
        HttpResponse.json({
          session_id: "session-1",
          entity_type: "issue",
          entity_id: "issue-1",
          state: "complete",
          candidate_count: 1,
          progress: {
            provider_total: 2,
            provider_completed: 2,
            current_provider: null,
          },
          provider_failures: [
            {
              provider: "Slow indexer",
              code: "timeout",
              detail: "Provider timed out",
            },
          ],
          created_at: "2026-08-12T04:00:00Z",
          expires_at: "2026-08-12T04:10:00Z",
          candidates: [sessionCandidate(accepted, overrideable)],
        }),
      ),
    );
  }

  it("opens for a selected issue while its search is starting", async () => {
    render(
      <ReleaseReviewSheet
        issue={issue}
        sessionId={null}
        startPending
        startError={null}
        onRetry={vi.fn()}
        onClose={vi.fn()}
        onGrabbed={vi.fn()}
      />,
    );

    expect(
      await screen.findByRole("heading", { name: "Review releases" }),
    ).toBeTruthy();
    expect(screen.getByText("Starting provider search…")).toBeTruthy();
  });

  it.each([
    ["path_not_ready", /^Comicarr cannot read the download folder, or none/],
    ["persistent_maintenance", "Search is blocked: persistent maintenance."],
    ["No enabled search provider is currently available", /^No enabled/],
  ])("says in words why the search was refused: %s", async (code, words) => {
    render(
      <ReleaseReviewSheet
        issue={issue}
        sessionId={null}
        startPending={false}
        startError={new ApiError(409, code)}
        onRetry={vi.fn()}
        onClose={vi.fn()}
        onGrabbed={vi.fn()}
      />,
    );

    expect(await screen.findByText("Search unavailable")).toBeTruthy();
    expect(screen.getByText(words)).toBeTruthy();
    expect(screen.queryByText(/_/)).toBeNull();
  });

  it("explains candidates and submits an accepted grab", async () => {
    handleSession(true, false);
    let grabBody: unknown;
    server.use(
      http.post(
        "/api/search/interactive/session-1/candidates/candidate-1/grab",
        async ({ request }) => {
          grabBody = await request.json();
          return HttpResponse.json({
            success: true,
            status: "submitted",
            candidate_id: "candidate-1",
          });
        },
      ),
    );
    const onGrabbed = vi.fn();
    const user = userEvent.setup();
    render(
      <ReleaseReviewSheet
        issue={issue}
        sessionId="session-1"
        startPending={false}
        startError={null}
        onRetry={vi.fn()}
        onClose={vi.fn()}
        onGrabbed={onGrabbed}
      />,
    );

    expect(
      await screen.findByText("Example 001 (2026) (Digital)"),
    ).toBeTruthy();
    expect(screen.getByText("Issue, year, and volume match")).toBeTruthy();
    expect(screen.getByText("Slow indexer")).toBeTruthy();
    expect(screen.getByText("Provider timed out")).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Review grab" }));
    await user.click(screen.getByRole("button", { name: "Confirm grab" }));

    await waitFor(() => expect(grabBody).toEqual({ override: false }));
    expect(onGrabbed).toHaveBeenCalledOnce();
  });

  it("keeps the shown choice in place when an earlier provider answers late", async () => {
    const user = userEvent.setup();
    const named = (id: string) => {
      const base = sessionCandidate(true, false);
      return {
        ...base,
        candidate_id: id,
        candidate: { ...base.candidate, title: `Release ${id}` },
      };
    };
    let state = "running";
    let ids = ["fast-1", "fast-2"];
    server.use(
      http.get("/api/search/interactive/session-1", () =>
        HttpResponse.json({
          session_id: "session-1",
          entity_type: "issue",
          entity_id: "issue-1",
          state,
          candidate_count: ids.length,
          progress: {
            provider_total: 2,
            provider_completed: state === "running" ? 1 : 2,
            current_provider: null,
          },
          provider_failures: [],
          created_at: "2026-08-12T04:00:00Z",
          expires_at: "2026-08-12T04:10:00Z",
          candidates: ids.map(named),
        }),
      ),
    );
    // jsdom has no layout: give each row its place in the list.
    const measure = vi
      .spyOn(Element.prototype, "getBoundingClientRect")
      .mockImplementation(function (this: Element) {
        const rows = [...(this.parentElement?.children ?? [])];
        return new DOMRect(0, rows.indexOf(this) * 80, 400, 70);
      });
    render(
      <ReleaseReviewSheet
        issue={issue}
        sessionId="session-1"
        startPending={false}
        startError={null}
        onRetry={vi.fn()}
        onClose={vi.fn()}
        onGrabbed={vi.fn()}
      />,
    );

    const first = await screen.findByRole("button", { name: /Release fast-1/ });
    expect(first.getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByText("1 of 2 providers complete")).toBeTruthy();
    screen.getByRole("button", { name: /Release fast-2/ }).focus();

    state = "complete";
    ids = ["slow-1", "fast-1", "fast-2"];
    await screen.findByRole(
      "button",
      { name: /Release slow-1/ },
      { timeout: 4_000 },
    );

    expect(first.getAttribute("aria-pressed")).toBe("true");
    const list = first.closest(".overflow-y-auto");
    expect(list?.scrollTop).toBe(80);
    measure.mockRestore();
    await user.click(screen.getByRole("button", { name: "Review grab" }));
    const dialog = await screen.findByRole("dialog", {
      name: "Grab this release?",
    });
    expect(dialog.textContent).toContain("Release fast-1");
  });

  it("shows one card for providers that fail the same way", async () => {
    const refused =
      "Couldn't connect to prowlarr:9696: nothing accepted the connection.";
    server.use(
      http.get("/api/search/interactive/session-refused", () =>
        HttpResponse.json({
          session_id: "session-refused",
          entity_type: "issue",
          entity_id: "issue-1",
          state: "complete",
          candidate_count: 0,
          progress: {
            provider_total: 3,
            provider_completed: 3,
            current_provider: null,
          },
          provider_failures: [
            {
              provider: "Nyaa.si (Prowlarr)",
              code: "connection_error",
              detail: refused,
            },
            {
              provider: "Nyaa.si (Prowlarr)",
              code: "connection_error",
              detail: refused,
            },
            {
              provider: "LimeTorrents (Prowlarr)",
              code: "connection_error",
              detail: refused,
            },
            {
              provider: "NzbPlanet (Prowlarr)",
              code: "connection_error",
              detail: refused,
            },
          ],
          created_at: "2026-08-12T04:00:00Z",
          expires_at: "2026-08-12T04:10:00Z",
          candidates: [],
        }),
      ),
    );
    render(
      <ReleaseReviewSheet
        issue={issue}
        sessionId="session-refused"
        startPending={false}
        startError={null}
        onRetry={vi.fn()}
        onClose={vi.fn()}
        onGrabbed={vi.fn()}
      />,
    );

    expect(await screen.findAllByText(refused)).toHaveLength(1);
    expect(
      screen.getByText(
        "Nyaa.si (Prowlarr), LimeTorrents (Prowlarr), NzbPlanet (Prowlarr)",
      ),
    ).toBeTruthy();
    expect(screen.getByText(/Couldn't connect · 3 providers/)).toBeTruthy();
  });

  it("shows which missing issues a pack would satisfy", async () => {
    server.use(
      http.get("/api/search/interactive/session-series", () =>
        HttpResponse.json({
          session_id: "session-series",
          entity_type: "series",
          entity_id: "comic-1",
          state: "complete",
          candidate_count: 1,
          progress: {
            provider_total: 1,
            provider_completed: 1,
            current_provider: null,
          },
          provider_failures: [],
          created_at: "2026-08-12T04:00:00Z",
          expires_at: "2026-08-12T04:10:00Z",
          candidates: [
            {
              ...sessionCandidate(true, false),
              candidate: {
                ...sessionCandidate(true, false).candidate,
                title: "Example 001-003 (2026)",
                pack: true,
              },
              verdict: {
                ...sessionCandidate(true, false).verdict,
                reason_code: "accepted.pack",
                match_kind: "pack",
              },
              satisfies: [
                {
                  entity_type: "issue",
                  entity_id: "i1",
                  issue_number: "1",
                },
                {
                  entity_type: "issue",
                  entity_id: "i2",
                  issue_number: "2",
                },
                {
                  entity_type: "issue",
                  entity_id: "i3",
                  issue_number: "3",
                },
              ],
            },
          ],
        }),
      ),
    );

    render(
      <ReleaseReviewSheet
        issue={{
          ComicName: "Example",
          Status: "Wanted",
          scope: "series",
          missingCount: 4,
        }}
        sessionId="session-series"
        startPending={false}
        startError={null}
        onRetry={vi.fn()}
        onClose={vi.fn()}
        onGrabbed={vi.fn()}
      />,
    );

    expect(await screen.findByText("Example 001-003 (2026)")).toBeTruthy();
    expect(screen.getByText("covers #1–#3")).toBeTruthy();
    expect(screen.getByText(/4 missing issues/i)).toBeTruthy();
  });

  it("shows a timed-out state and stops polling when the session expired", async () => {
    let polls = 0;
    server.use(
      http.get("/api/search/interactive/session-1", () => {
        polls += 1;
        return HttpResponse.json(
          { detail: "interactive search session expired", status: "expired" },
          { status: 410 },
        );
      }),
    );
    const onRetry = vi.fn();
    const user = userEvent.setup();
    render(
      <ReleaseReviewSheet
        issue={issue}
        sessionId="session-1"
        startPending={false}
        startError={null}
        onRetry={onRetry}
        onClose={vi.fn()}
        onGrabbed={vi.fn()}
      />,
    );

    expect(
      await screen.findByRole("heading", { name: "Search timed out" }),
    ).toBeTruthy();
    expect(screen.getByText("Search session expired")).toBeTruthy();
    expect(screen.queryByText("Search unavailable")).toBeNull();
    // 410 is terminal: no retry fires for it.
    expect(polls).toBe(1);

    await user.click(
      screen.getByRole("button", { name: "Start a new search" }),
    );
    expect(onRetry).toHaveBeenCalledOnce();
  });

  it("suggests a single-issue search when a series-wide session expired", async () => {
    server.use(
      http.get("/api/search/interactive/session-series", () =>
        HttpResponse.json(
          { detail: "interactive search session expired", status: "expired" },
          { status: 410 },
        ),
      ),
    );
    render(
      <ReleaseReviewSheet
        issue={{
          ComicName: "Example",
          Status: "Wanted",
          scope: "series",
          missingCount: 40,
        }}
        sessionId="session-series"
        startPending={false}
        startError={null}
        onRetry={vi.fn()}
        onClose={vi.fn()}
        onGrabbed={vi.fn()}
      />,
    );

    expect(
      await screen.findByText(/search for a single issue instead/i),
    ).toBeTruthy();
  });

  function seriesReview() {
    let answer: Record<string, unknown> | null = null;
    server.use(
      http.get("/api/search/interactive/session-series", () =>
        answer
          ? HttpResponse.json({
              session_id: "session-series",
              entity_type: "series",
              entity_id: "series-1",
              provider_failures: [],
              expires_at: "2026-08-12T04:10:00Z",
              ...answer,
            })
          : HttpResponse.json({ status: "expired" }, { status: 410 }),
      ),
    );
    const show = (state: string, done: number, ids: string[]) => {
      const base = sessionCandidate(true, false);
      answer = {
        state,
        candidate_count: ids.length,
        progress: {
          provider_total: 40,
          provider_completed: done,
          current_provider: state === "running" ? "Beta" : null,
        },
        candidates: ids.map((id) => ({
          ...base,
          candidate_id: id,
          candidate: { ...base.candidate, title: `Release ${id}` },
        })),
      };
    };
    const open = () =>
      render(
        <ReleaseReviewSheet
          issue={{ ComicName: "Example", scope: "series", missingCount: 8 }}
          sessionId="session-series"
          startPending={false}
          startError={null}
          onRetry={vi.fn()}
          onClose={vi.fn()}
          onGrabbed={vi.fn()}
        />,
      );
    return { show, open, expire: () => (answer = null) };
  }

  const row = (id: string) =>
    screen.findByRole(
      "button",
      { name: new RegExp(`Release ${id}`) },
      { timeout: 4_000 },
    );
  const grabButton = () =>
    screen.getByRole<HTMLButtonElement>("button", { name: "Review grab" });

  it("chooses the best release of a series only when the search is done", async () => {
    const { show, open } = seriesReview();
    show("running", 1, ["early"]);
    open();

    expect((await row("early")).getAttribute("aria-pressed")).toBe("false");
    expect(grabButton().disabled).toBe(true);
    expect(screen.queryByText(/cannot be grabbed/)).toBeNull();
    expect(
      screen.getByText("1 of 40 searches done · asking Beta"),
    ).toBeTruthy();

    show("complete", 40, ["pack", "early"]);
    expect((await row("pack")).getAttribute("aria-pressed")).toBe("true");
    expect((await row("early")).getAttribute("aria-pressed")).toBe("false");
    expect(grabButton().disabled).toBe(false);
    expect(screen.getByText("40 searches done · 2 candidates")).toBeTruthy();
  });

  it("keeps the person's own choice when a series search ends", async () => {
    const user = userEvent.setup();
    const { show, open } = seriesReview();
    show("running", 1, ["early"]);
    open();
    await user.click(await row("early"));
    expect(grabButton().disabled).toBe(false);

    show("complete", 40, ["pack", "early"]);
    expect((await row("pack")).getAttribute("aria-pressed")).toBe("false");
    expect((await row("early")).getAttribute("aria-pressed")).toBe("true");
  });

  it("keeps what an expired series search found, and says it is over", async () => {
    const user = userEvent.setup();
    const { show, open, expire } = seriesReview();
    show("running", 12, ["early"]);
    open();
    await user.click(await row("early"));
    expire();

    expect(
      await screen.findByText(/found until then/, {}, { timeout: 4_000 }),
    ).toBeTruthy();
    expect(await row("early")).toBeTruthy();
    expect(screen.getByText("Search session expired")).toBeTruthy();
    expect(grabButton().disabled).toBe(true);
    expect(
      screen.getByRole("button", { name: "Start a new search" }),
    ).toBeTruthy();
  });

  it("explains expiry when a grab hits an expired session", async () => {
    handleSession(true, false);
    server.use(
      http.post(
        "/api/search/interactive/session-1/candidates/candidate-1/grab",
        () =>
          HttpResponse.json(
            { detail: "interactive search session expired", status: "expired" },
            { status: 410 },
          ),
      ),
    );
    const onGrabbed = vi.fn();
    const user = userEvent.setup();
    render(
      <ReleaseReviewSheet
        issue={issue}
        sessionId="session-1"
        startPending={false}
        startError={null}
        onRetry={vi.fn()}
        onClose={vi.fn()}
        onGrabbed={onGrabbed}
      />,
    );

    await user.click(
      await screen.findByRole("button", { name: "Review grab" }),
    );
    await user.click(screen.getByRole("button", { name: "Confirm grab" }));

    expect(await screen.findByText(/can no longer be grabbed/i)).toBeTruthy();
    expect(onGrabbed).not.toHaveBeenCalled();
  });

  it("requires acknowledgement before submitting an override", async () => {
    handleSession(false, true);
    let grabBody: unknown;
    server.use(
      http.post(
        "/api/search/interactive/session-1/candidates/candidate-1/grab",
        async ({ request }) => {
          grabBody = await request.json();
          return HttpResponse.json({
            success: true,
            status: "submitted",
            candidate_id: "candidate-1",
          });
        },
      ),
    );
    const user = userEvent.setup();
    render(
      <ReleaseReviewSheet
        issue={issue}
        sessionId="session-1"
        startPending={false}
        startError={null}
        onRetry={vi.fn()}
        onClose={vi.fn()}
        onGrabbed={vi.fn()}
      />,
    );

    await user.click(
      await screen.findByRole("button", { name: "Review override" }),
    );
    const confirm = screen.getByRole("button", { name: "Confirm grab" });
    expect(confirm).toHaveProperty("disabled", true);
    await user.click(screen.getByRole("checkbox"));
    expect(confirm).toHaveProperty("disabled", false);
    await user.click(confirm);

    await waitFor(() => expect(grabBody).toEqual({ override: true }));
  });
});
