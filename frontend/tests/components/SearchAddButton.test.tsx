import { describe, expect, it } from "vitest";
import { act, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { Route, Routes } from "react-router-dom";
import { server } from "../mocks/server";
import { render, screen } from "../test-utils";
import SearchAddButton from "@/components/search/SearchAddButton";
import type { SearchResult } from "@/types";

const wizard = {
  comicid: "18692",
  id: "18692",
  name: "Wizard",
} as SearchResult;

function narrate(status: string, comicid = "18692") {
  act(() => {
    window.dispatchEvent(
      new CustomEvent("comic-added", {
        detail: JSON.stringify({
          comicid,
          comicname: "Wizard",
          status,
          message: "Couldn't add Wizard",
        }),
      }),
    );
  });
}

async function addWizard() {
  server.use(
    http.post("/api/search/add", () =>
      HttpResponse.json({ success: true, comicid: "18692" }),
    ),
  );
  const user = userEvent.setup();
  render(
    <Routes>
      <Route
        path="/"
        element={<SearchAddButton comic={wizard} contentType="comic" />}
      />
      <Route path="/library/:comicId" element={<p>series page</p>} />
    </Routes>,
    { useMemoryRouter: true },
  );
  await user.click(screen.getByRole("button", { name: "Add Wizard" }));
  await screen.findByRole("button", { name: "Wizard added" });
}

describe("SearchAddButton", () => {
  it("opens the series page once it has something to show", async () => {
    await addWizard();
    narrate("started", "another");
    expect(screen.queryByText("series page")).toBeNull();

    narrate("started");

    expect(await screen.findByText("series page")).toBeTruthy();
    narrate("success");
    expect(screen.queryByText("Failed to Add Series")).toBeNull();
  });

  it("reports an add that fails after its page opened, once", async () => {
    await addWizard();
    narrate("started");
    await screen.findByText("series page");

    narrate("failure", "another");
    expect(screen.queryByText("Failed to Add Series")).toBeNull();
    narrate("failure");
    narrate("failure");

    expect(await screen.findAllByText("Failed to Add Series")).toHaveLength(1);
    expect(screen.getByText("Couldn't add Wizard")).toBeTruthy();
  });

  it("still opens the page and reports a failure without an early start", async () => {
    await addWizard();
    narrate("failure");
    expect(await screen.findByText("Failed to Add Series")).toBeTruthy();
    expect(screen.queryByText("series page")).toBeNull();
    expect(screen.getByRole("button", { name: "Add Wizard" })).toBeTruthy();
  });

  it("adds a comic straight into a chosen folder", async () => {
    let payload: unknown;
    server.use(
      http.post("/api/search/add", async ({ request }) => {
        payload = await request.json();
        return HttpResponse.json({ success: true, comicid: "18692" });
      }),
    );
    const user = userEvent.setup();
    render(<SearchAddButton comic={wizard} contentType="comic" />);

    await user.click(
      screen.getByRole("button", { name: "Add Wizard to a chosen folder" }),
    );
    await user.type(
      await screen.findByLabelText("Folder"),
      "/magazines/Wizard",
    );
    await user.click(screen.getByRole("button", { name: "Add comic" }));

    await waitFor(() =>
      expect(payload).toEqual({ id: "18692", folder: "/magazines/Wizard" }),
    );
    expect(
      await screen.findByText(
        "Wizard is being added to /magazines/Wizard. Please wait...",
      ),
    ).toBeTruthy();
  });

  it("keeps the folder dialog open with the reason a folder was refused", async () => {
    server.use(
      http.post("/api/search/add", () =>
        HttpResponse.json(
          {
            detail:
              "Folder must be inside a library root, not the root itself.",
          },
          { status: 400 },
        ),
      ),
    );
    const user = userEvent.setup();
    render(<SearchAddButton comic={wizard} contentType="comic" />);

    await user.click(
      screen.getByRole("button", { name: "Add Wizard to a chosen folder" }),
    );
    await user.type(await screen.findByLabelText("Folder"), "/etc");
    await user.click(screen.getByRole("button", { name: "Add comic" }));

    expect((await screen.findByRole("alert")).textContent).toContain(
      "inside a library root",
    );
    expect(
      screen.getByRole("dialog", { name: "Add Wizard to a folder" }),
    ).toBeTruthy();
  });

  it("still adds with one click and no folder", async () => {
    let payload: unknown;
    server.use(
      http.post("/api/search/add", async ({ request }) => {
        payload = await request.json();
        return HttpResponse.json({ success: true, comicid: "18692" });
      }),
    );
    const user = userEvent.setup();
    render(<SearchAddButton comic={wizard} contentType="comic" />);

    await user.click(screen.getByRole("button", { name: "Add Wizard" }));

    await waitFor(() => expect(payload).toEqual({ id: "18692" }));
  });
});
