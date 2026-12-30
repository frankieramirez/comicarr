import { describe, expect, it } from "vitest";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { server } from "../mocks/server";
import { render, screen, waitFor } from "../test-utils";
import WantedPage from "@/pages/WantedPage";

describe("Wanted by issue", () => {
  it("keeps its rows when the list is read again", async () => {
    let reads = 0;
    server.use(
      http.get("/api/wanted", () => {
        reads += 1;
        return HttpResponse.json({
          issues: [
            {
              IssueID: "1",
              ComicID: "42",
              ComicName: "Saga",
              Issue_Number: "7",
              Status: "Wanted",
              DateAdded: "2026-01-01",
              acquisition: null,
            },
          ],
          pagination: { total: 1, limit: 50, offset: 0, has_more: false },
        });
      }),
    );
    render(<WantedPage />, {
      useMemoryRouter: true,
      route: "/wanted?view=issue",
    });
    const skip = await screen.findByRole("button", { name: "Skip" });
    const refresh = screen.getByRole("button", { name: "Refresh" });
    await userEvent.click(refresh);
    await waitFor(() => expect(reads).toBe(2));
    await waitFor(() => expect(refresh).toHaveProperty("disabled", false));

    expect(screen.getByRole("button", { name: "Skip" })).toBe(skip);
  });
});
