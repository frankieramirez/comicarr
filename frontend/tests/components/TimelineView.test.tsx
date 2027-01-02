import { afterEach, describe, expect, it, vi } from "vitest";
import { http, HttpResponse } from "msw";
import { server } from "../mocks/server";
import { fireEvent, render, screen } from "../test-utils";
import { TimelineView } from "@/components/activity/timeline/TimelineView";

const scrollIntoView = Element.prototype.scrollIntoView;

describe("TimelineView", () => {
  afterEach(() => {
    Element.prototype.scrollIntoView = scrollIntoView;
  });

  it("exposes in-progress severity as an image role", async () => {
    server.use(
      http.get("/api/activity/timeline", () =>
        HttpResponse.json({
          results: [
            {
              event_id: 1,
              created_at: "2026-07-10 12:00:00",
              activity: "grab",
              status: "succeeded",
              subject_type: "issue",
              subject_id: "iss-1",
              subject_label: "Saga #1",
            },
          ],
          total: 1,
          limit: 100,
          offset: 0,
          has_more: false,
        }),
      ),
      http.get("/api/attention", () =>
        HttpResponse.json({
          results: [],
          total: 0,
          member_total: 0,
          preview_cap: 5,
        }),
      ),
    );

    render(<TimelineView />, { useMemoryRouter: true, route: "/activity" });

    expect(
      await screen.findByRole("img", { name: "In progress" }),
    ).toBeTruthy();
  });

  it("starts the next page at the top of the list", async () => {
    const scrolled = vi.fn();
    Element.prototype.scrollIntoView = function (this: Element) {
      scrolled(this.getAttribute("role"));
    };
    server.use(
      http.get("/api/activity/timeline", () =>
        HttpResponse.json({
          results: Array.from({ length: 30 }, (_, index) => ({
            event_id: 30 - index,
            created_at: `2026-07-10 12:${59 - index}:00`,
            activity: "import",
            status: "succeeded",
            subject_type: "issue",
            subject_id: `iss-${index}`,
            subject_label: `Saga #${index}`,
          })),
          total: 30,
          limit: 100,
          offset: 0,
          has_more: false,
        }),
      ),
      http.get("/api/attention", () =>
        HttpResponse.json({
          results: [],
          total: 0,
          member_total: 0,
          preview_cap: 5,
        }),
      ),
    );

    render(<TimelineView />, { useMemoryRouter: true, route: "/activity" });
    fireEvent.click(await screen.findByRole("button", { name: "Next" }));

    expect(await screen.findByText("Imported Saga #29")).toBeTruthy();
    expect(scrolled.mock.calls).toEqual([["feed"]]);
  });
});
