import { describe, expect, it, vi } from "vitest";
import { waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { server } from "../mocks/server";
import { render, screen } from "../test-utils";
import ArcIssueTable from "@/components/storyarcs/ArcIssueTable";
import { useStoryArcDetail } from "@/hooks/useStoryArcs";
import type { ArcIssue } from "@/types";

const drawn = vi.hoisted(() => [] as string[]);
vi.mock("@/components/StatusBadge", () => ({
  default: ({ label }: { label: string }) => {
    drawn.push(label);
    return <span>{label}</span>;
  },
}));

const arcIssue: ArcIssue = {
  IssueArcID: "arc-issue-9",
  ReadingOrder: 1,
  ComicID: "comic-1",
  ComicName: "Absolute Batman",
  IssueNumber: "9",
  IssueID: "issue-9",
  Status: "Wanted",
  IssueDate: "2026-08-12",
  IssueName: "Ready to search",
  IssuePublisher: "DC Comics",
  Location: null,
};

describe("ArcIssueTable", () => {
  it("starts Interactive Search for a story-arc issue in place", async () => {
    let searchBody: unknown;
    server.use(
      http.post("/api/search/interactive", async ({ request }) => {
        searchBody = await request.json();
        return HttpResponse.json({
          session_id: "session-arc",
          entity_type: "story_arc_issue",
          entity_id: "arc-issue-9",
          series_id: "comic-1",
          state: "complete",
          candidate_count: 0,
          progress: {
            provider_total: 0,
            provider_completed: 0,
            current_provider: null,
          },
          provider_failures: [],
          created_at: "2026-08-12T04:00:00Z",
          expires_at: "2026-08-12T04:10:00Z",
          candidates: [],
        });
      }),
    );
    const user = userEvent.setup();
    render(<ArcIssueTable issues={[arcIssue]} storyArcId="arc-1" />);

    await user.click(
      screen.getByRole("button", {
        name: "Actions for Absolute Batman #9",
      }),
    );
    await user.click(
      screen.getByRole("menuitem", { name: "Interactive Search" }),
    );

    await waitFor(() => {
      expect(searchBody).toEqual({
        entity_type: "story_arc_issue",
        entity_id: "arc-issue-9",
      });
    });
    expect(
      await screen.findByRole("heading", { name: "Review releases" }),
    ).toBeTruthy();
  });

  it("asks the server to bring back the status from before when a read issue becomes unread", async () => {
    let body: unknown;
    server.use(
      http.put(
        "/api/storyarcs/arc-1/issues/:id/status",
        async ({ request }) => {
          body = await request.json();
          return HttpResponse.json({ success: true });
        },
      ),
    );
    const user = userEvent.setup();
    render(
      <ArcIssueTable
        issues={[{ ...arcIssue, Status: "Read" }]}
        storyArcId="arc-1"
      />,
    );

    await user.click(
      screen.getByRole("button", { name: "Actions for Absolute Batman #9" }),
    );
    await user.click(screen.getByRole("menuitem", { name: "Mark as Unread" }));

    await waitFor(() => expect(body).toMatchObject({ status: "Unread" }));
  });

  it("moves keyboard focus through menu items and returns it to the trigger on Escape", async () => {
    const user = userEvent.setup();
    render(<ArcIssueTable issues={[arcIssue]} storyArcId="arc-1" />);

    const trigger = screen.getByRole("button", {
      name: "Actions for Absolute Batman #9",
    });
    trigger.focus();
    await user.keyboard("{Enter}");

    const firstItem = await screen.findByRole("menuitem", {
      name: "Interactive Search",
    });
    await waitFor(() => {
      expect(document.activeElement).toBe(firstItem);
    });

    await user.keyboard("{ArrowDown}");
    expect(document.activeElement).toBe(
      screen.getByRole("menuitem", { name: "Mark as Read" }),
    );

    await user.keyboard("{Escape}");
    await waitFor(() => {
      expect(screen.queryByRole("menu")).toBeNull();
    });
    await waitFor(() => {
      expect(document.activeElement).toBe(trigger);
    });
  });

  it("reaches Confirm with the keyboard after Remove from Arc", async () => {
    let deleted: { storyArcId?: string; issueArcId?: string } | undefined;
    server.use(
      http.delete(
        "/api/storyarcs/:storyArcId/issues/:issueArcId",
        ({ params }) => {
          deleted = params;
          return HttpResponse.json({ success: true });
        },
      ),
    );
    const user = userEvent.setup();
    render(<ArcIssueTable issues={[arcIssue]} storyArcId="arc-1" />);

    const trigger = screen.getByRole("button", {
      name: "Actions for Absolute Batman #9",
    });
    trigger.focus();
    await user.keyboard("{Enter}");

    const remove = await screen.findByRole("menuitem", {
      name: "Remove from Arc",
    });
    remove.focus();
    await user.keyboard("{Enter}");

    const confirm = await screen.findByRole("menuitem", { name: "Confirm" });
    if (document.activeElement !== confirm) {
      await user.keyboard("{ArrowDown}");
    }
    expect(document.activeElement).toBe(confirm);

    await user.keyboard("{Enter}");
    await waitFor(() => {
      expect(deleted).toEqual({
        storyArcId: "arc-1",
        issueArcId: "arc-issue-9",
      });
    });
  });

  describe("changing one status in an arc that is open", () => {
    function OpenArc() {
      const { data } = useStoryArcDetail("arc-1");
      return data ? (
        <ArcIssueTable issues={data.issues} storyArcId="arc-1" />
      ) : null;
    }

    /** An arc of three wanted issues whose saves wait for `answer`. */
    async function openArc() {
      const issues = ["1", "2", "3"].map((number) => ({
        ...arcIssue,
        IssueArcID: `arc-issue-${number}`,
        IssueNumber: number,
      }));
      const arc = { reads: 0, answer: (_ok: boolean) => {} };
      const answered = new Promise<boolean>((resolve) => {
        arc.answer = resolve;
      });
      server.use(
        http.get("/api/storyarcs/arc-1", () => {
          arc.reads += 1;
          return HttpResponse.json({ arc: {}, issues, missing: [] });
        }),
        http.put(
          "/api/storyarcs/arc-1/issues/:id/status",
          async ({ params }) => {
            if (!(await answered))
              return new HttpResponse(null, { status: 500 });
            issues.find((issue) => issue.IssueArcID === params.id)!.Status =
              "Read";
            return HttpResponse.json({ success: true });
          },
        ),
      );
      const user = userEvent.setup();
      render(<OpenArc />);
      const menu = await screen.findByRole("button", {
        name: "Actions for Absolute Batman #2",
      });
      await user.click(menu);
      const item = screen.getByRole("menuitem", { name: "Mark as Read" });
      drawn.length = 0;
      arc.reads = 0;
      await user.click(item);
      return { arc, menu };
    }

    it("draws only that row again, keeps focus in it and reads the arc once", async () => {
      const { arc, menu } = await openArc();
      expect(await screen.findByText("Read")).toBeTruthy();
      await waitFor(() => expect(document.activeElement).toBe(menu));

      arc.answer(true);
      await waitFor(() => expect(arc.reads).toBeGreaterThan(0));
      await new Promise((resolve) => setTimeout(resolve, 50));

      expect(arc.reads).toBe(1);
      expect(new Set(drawn)).toEqual(new Set(["Read"]));
      expect(screen.getAllByText("Wanted")).toHaveLength(2);
    });

    it("goes back to the old status when the save fails", async () => {
      const { arc, menu } = await openArc();
      expect(await screen.findByText("Read")).toBeTruthy();

      arc.answer(false);

      expect(await screen.findByText("Failed to update status.")).toBeTruthy();
      await waitFor(() =>
        expect(screen.getAllByText("Wanted")).toHaveLength(3),
      );
      expect(document.activeElement).toBe(menu);
    });
  });
});
