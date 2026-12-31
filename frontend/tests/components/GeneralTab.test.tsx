import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { http, HttpResponse } from "msw";
import { server } from "../mocks/server";
import { render, screen, waitFor } from "../test-utils";
import SettingsPage from "@/pages/SettingsPage";

function openGeneral(config: Record<string, unknown>) {
  let saved: Record<string, unknown> | null = null;
  server.use(
    http.get("/api/config", () =>
      HttpResponse.json({ comicvine_enabled: true, ...config }),
    ),
    http.put("/api/config", async ({ request }) => {
      saved = (await request.json()) as Record<string, unknown>;
      return HttpResponse.json({ success: true });
    }),
  );
  render(<SettingsPage />, { useMemoryRouter: true, route: "/settings" });
  return () => saved;
}

describe("Reading apps (OPDS) settings", () => {
  it.each([undefined, false, true])(
    "shows opds_enable=%s and saves the other state only after a click",
    async (enabled) => {
      const saved = openGeneral({ opds_enable: enabled });
      const user = userEvent.setup();
      const box = (await screen.findByLabelText(
        /Enable OPDS catalog/,
      )) as HTMLInputElement;
      expect(box.checked).toBe(enabled ?? false);

      await user.click(box);
      expect(saved()).toBeNull();
      await user.click(screen.getByRole("button", { name: "Save Changes" }));

      await waitFor(() =>
        expect(saved()).toMatchObject({ opds_enable: !enabled }),
      );
    },
  );

  it.each([
    [undefined, "/opds/"],
    ["/", "/opds/"],
    ["/comicarr/", "/comicarr/opds/"],
  ])("with http_root %s the address ends in %s", async (httpRoot, path) => {
    openGeneral({ opds_enable: true, http_root: httpRoot });

    const address = await screen.findByText(`${window.location.origin}${path}`);
    // In Arabic the last slash would otherwise move to the front.
    expect(address.getAttribute("dir")).toBe("ltr");
  });
});
