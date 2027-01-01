import { describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { server } from "../mocks/server";
import { render, screen, waitFor } from "../test-utils";
import WantedPage from "@/pages/WantedPage";
import { formatWantedAcquisitionAnnotation } from "@/lib/wantedAnnotation";

// Every row asks for its status text when it renders, so the calls count rows.
vi.mock("@/lib/wantedAnnotation", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/lib/wantedAnnotation")>();
  return {
    ...actual,
    formatWantedAcquisitionAnnotation: vi.fn(
      actual.formatWantedAcquisitionAnnotation,
    ),
  };
});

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

  it("renders the pressed row alone for a tick, a key and a Skip", async () => {
    let answer = () => {};
    server.use(
      http.get("/api/wanted", () =>
        HttpResponse.json({
          issues: ["Saga", "Zorro"].map((ComicName, n) => ({
            IssueID: String(n),
            ComicID: `4${n}`,
            ComicName,
            Issue_Number: "7",
            Status: "Wanted",
            DateAdded: "2026-01-01",
            acquisition: null,
          })),
          pagination: { total: 2, limit: 50, offset: 0, has_more: false },
        }),
      ),
      http.put("/api/series/issues/:id/unqueue", async () => {
        await new Promise<void>((done) => (answer = done));
        return HttpResponse.json({ detail: "Saga is locked" }, { status: 409 });
      }),
    );
    render(<WantedPage />, {
      useMemoryRouter: true,
      route: "/wanted?view=issue",
    });
    const user = userEvent.setup();
    const skips = await screen.findAllByRole<HTMLButtonElement>("button", {
      name: "Skip",
    });
    const rows = vi.mocked(formatWantedAcquisitionAnnotation);

    rows.mockClear();
    await user.type(screen.getByLabelText("Filter wanted issues"), "z");
    expect(rows).not.toHaveBeenCalled();
    await user.keyboard("{Backspace}");

    await user.click(skips[0]);
    await waitFor(() => expect(skips[0].disabled).toBe(true));
    expect(skips[1].disabled).toBe(false);
    answer();
    expect(await screen.findByText("Saga is locked")).toBeTruthy();
    expect(skips[0].disabled).toBe(false);
    expect(rows).not.toHaveBeenCalled();

    await user.click(screen.getByLabelText("Select Zorro"));
    expect(rows).toHaveBeenCalledTimes(1);
    expect(screen.getByText("1 issue selected")).toBeTruthy();
  });
});
