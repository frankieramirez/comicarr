import { describe, expect, it } from "vitest";
import { http, HttpResponse } from "msw";
import { waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { server } from "../mocks/server";
import { render, screen } from "../test-utils";
import MovedLibraryNotice from "@/components/settings/MovedLibraryNotice";
import DashboardPage from "@/pages/DashboardPage";
import SettingsPage from "@/pages/SettingsPage";

const MOVED = {
  looking: false,
  count: 350,
  lost: 340,
  left: 2,
  examples: [{ old: "/old/DC/Hush (2002)", new: "/comics/DC/Hush (2002)" }],
};
const NOTHING = { looking: false, count: 0, lost: 0, left: 0, examples: [] };

/** Serve one answer after the other; the last one stays. */
function answer(...answers: object[]) {
  const asked: string[] = [];
  server.use(
    http.get("/api/library/moved-folders", ({ request }) => {
      asked.push(new URL(request.url).search);
      return HttpResponse.json(
        answers[Math.min(asked.length, answers.length) - 1],
      );
    }),
  );
  return asked;
}

describe("MovedLibraryNotice", () => {
  it("shows what was found and changes it on a click", async () => {
    const asked = answer(MOVED, NOTHING);
    let posts = 0;
    server.use(
      http.post("/api/library/moved-folders", () => {
        posts += 1;
        return HttpResponse.json({ success: true, changed: 350 });
      }),
    );
    render(<MovedLibraryNotice place="settings" />);

    expect(
      await screen.findByText(/^350 series still use their old folders/),
    ).toBeTruthy();
    expect(screen.getByText("/old/DC/Hush (2002)")).toBeTruthy();
    expect(screen.getByText(/The files of 340 series/)).toBeTruthy();
    expect(screen.getByText(/^2 more series/)).toBeTruthy();
    expect(asked).toEqual(["?fresh=true"]);
    expect(posts).toBe(0);

    await userEvent.dblClick(
      screen.getByRole("button", { name: "Use the folders in my library" }),
    );

    expect(await screen.findByText(/^350 series now use/)).toBeTruthy();
    await waitFor(() =>
      expect(screen.queryByTestId("moved-library")).toBeNull(),
    );
    expect(posts).toBe(1);
  });

  it("says why nothing was changed and stays", async () => {
    answer(MOVED);
    server.use(
      http.post("/api/library/moved-folders", () =>
        HttpResponse.json(
          { detail: "Post-processing is running." },
          { status: 409 },
        ),
      ),
    );
    render(<MovedLibraryNotice place="settings" />);

    await userEvent.click(await screen.findByRole("button"));

    expect(await screen.findByText("Post-processing is running.")).toBeTruthy();
    expect(screen.getByTestId("moved-library")).toBeTruthy();
  });

  it("asks again while the server still looks", async () => {
    answer({ ...NOTHING, looking: true }, MOVED);
    render(<MovedLibraryNotice place="settings" />);

    expect(
      await screen.findByTestId("moved-library", {}, { timeout: 4000 }),
    ).toBeTruthy();
  });

  it("is on the dashboard only when files are out of reach", async () => {
    const asked = answer({ ...MOVED, lost: 0 });
    const { unmount } = render(<DashboardPage />);
    await waitFor(() => expect(asked).toEqual([""]));
    await screen.findByText("Recent activity");
    expect(screen.queryByTestId("moved-library")).toBeNull();
    unmount();

    answer(MOVED);
    render(<DashboardPage />);
    expect(await screen.findByTestId("moved-library")).toBeTruthy();
  });

  it("looks again when library folders are saved in Settings", async () => {
    const asked = answer(NOTHING, MOVED);
    server.use(
      http.put("/api/config", () => HttpResponse.json({ success: true })),
    );
    render(<SettingsPage />, {
      route: "/settings?section=media",
      useMemoryRouter: true,
    });
    const field = await screen.findByLabelText("Library folder");
    await waitFor(() => expect(asked).toHaveLength(1));
    expect(screen.queryByTestId("moved-library")).toBeNull();

    await userEvent.type(field, "/comics");
    await userEvent.click(screen.getAllByRole("button", { name: /save/i })[0]);

    expect(await screen.findByTestId("moved-library")).toBeTruthy();
  });
});
