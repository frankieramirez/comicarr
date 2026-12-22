import userEvent from "@testing-library/user-event";
import { createElement } from "react";
import { describe, expect, it } from "vitest";
import { http, HttpResponse } from "msw";
import { server } from "../mocks/server";
import { render, screen, waitFor } from "../test-utils";
import SettingsPage from "@/pages/SettingsPage";

function serveConfig(config: Record<string, unknown>) {
  const saved: { body: unknown } = { body: null };
  server.use(
    http.get("/api/config", () => HttpResponse.json(config)),
    http.put("/api/config", async ({ request }) => {
      saved.body = await request.json();
      return HttpResponse.json({ success: true });
    }),
  );
  return saved;
}

describe("GetComics mirror order in Settings", () => {
  it("saves a new order from the Direct download card", async () => {
    const saved = serveConfig({
      enable_ddl: true,
      ddl_priority_order: "mega, mediafire, pixeldrain, main",
    });
    const user = userEvent.setup();
    render(createElement(SettingsPage), {
      route: "/settings?section=clients",
      useMemoryRouter: true,
    });

    await user.click(
      await screen.findByRole("button", { name: /^Direct download/ }),
    );
    for (let step = 0; step < 3; step += 1) {
      await user.click(
        screen.getByRole("button", { name: "Move GetComics server up" }),
      );
    }
    await user.click(screen.getByRole("button", { name: "Save Changes" }));

    await waitFor(() => expect(saved.body).not.toBeNull());
    expect(saved.body).toEqual({
      ddl_priority_order: "main, mega, mediafire, pixeldrain",
    });
  });

  it("leaves a stored partial order out of an unrelated save", async () => {
    const saved = serveConfig({
      enable_ddl: true,
      ddl_priority_order: "main",
      search_delay: 10,
    });
    const user = userEvent.setup();
    render(createElement(SettingsPage), {
      route: "/settings?section=search",
      useMemoryRouter: true,
    });

    const delay = await screen.findByRole("spinbutton", {
      name: /^Search delay/,
    });
    await user.clear(delay);
    await user.type(delay, "20");
    await user.click(screen.getByRole("button", { name: "Save Changes" }));

    await waitFor(() => expect(saved.body).not.toBeNull());
    expect(saved.body).toEqual({ search_delay: 20 });
  });
});
