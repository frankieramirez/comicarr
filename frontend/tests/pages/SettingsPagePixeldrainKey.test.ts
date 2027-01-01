import userEvent from "@testing-library/user-event";
import { createElement } from "react";
import { describe, expect, it } from "vitest";
import { http, HttpResponse } from "msw";
import { server } from "../mocks/server";
import { render, screen, waitFor } from "../test-utils";
import SettingsPage from "@/pages/SettingsPage";

async function openDirectDownload(config: Record<string, unknown>) {
  const saved: { body: unknown } = { body: null };
  server.use(
    http.get("/api/config", () =>
      HttpResponse.json({ enable_ddl: true, ...config }),
    ),
    http.put("/api/config", async ({ request }) => {
      saved.body = await request.json();
      return HttpResponse.json({ success: true });
    }),
  );
  const user = userEvent.setup();
  render(createElement(SettingsPage), {
    route: "/settings?section=clients",
    useMemoryRouter: true,
  });
  await user.click(
    await screen.findByRole("button", { name: /^Direct download/ }),
  );
  const field = screen.getByLabelText<HTMLInputElement>("Pixeldrain API key");
  return { user, saved, field };
}

describe("Pixeldrain API key in Settings", () => {
  it("saves a new key", async () => {
    const { user, saved, field } = await openDirectDownload({});
    expect(field.type).toBe("password");
    expect(field.placeholder).toBe("Optional");

    await user.type(field, "my-key");
    await user.click(screen.getByRole("button", { name: "Save Changes" }));

    await waitFor(() =>
      expect(saved.body).toEqual({ pixeldrain_api_key: "my-key" }),
    );
  });

  it("says that a key is saved and keeps it when something else is saved", async () => {
    const { user, saved, field } = await openDirectDownload({
      pixeldrain_api_key_set: true,
      ddl_priority_order: "mega, mediafire, pixeldrain, main",
    });
    expect(field.value).toBe("");
    expect(field.placeholder).toBe("Saved (enter a new one to change)");

    await user.click(
      screen.getByRole("button", { name: "Move Pixeldrain up" }),
    );
    await user.click(screen.getByRole("button", { name: "Save Changes" }));

    await waitFor(() =>
      expect(saved.body).toEqual({
        ddl_priority_order: "mega, pixeldrain, mediafire, main",
      }),
    );
  });
});
