import { createElement } from "react";
import { describe, expect, it } from "vitest";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { server } from "../mocks/server";
import { render, screen } from "../test-utils";
import { ProwlarrSettings } from "@/components/settings/ProwlarrSettings";
import type {
  ReadableConfig,
  SettingsFormData,
} from "@/types/config.generated";

function renderSettings(
  formData: SettingsFormData,
  config: ReadableConfig = {},
) {
  return render(
    createElement(ProwlarrSettings, {
      config,
      formData,
      onChange: () => {},
    }),
  );
}

describe("Prowlarr settings", () => {
  it("tests the saved key and reports how many indexers of each kind answer", async () => {
    let body: unknown;
    server.use(
      http.post("/api/config/prowlarr/test", async ({ request }) => {
        body = await request.json();
        return HttpResponse.json({
          success: true,
          torrent_indexers: 4,
          usenet_indexers: 1,
          indexers: 6,
        });
      }),
    );
    const user = userEvent.setup();
    renderSettings(
      { enable_prowlarr: true, prowlarr_host: "http://prowlarr:9696" },
      { prowlarr_apikey_set: true },
    );

    await user.click(screen.getByRole("button", { name: /test connection/i }));

    expect(
      await screen.findByText(
        "Connected. Prowlarr has 4 enabled torrent indexers and 1 enabled Usenet indexer.",
      ),
    ).toBeTruthy();
    expect(body).toEqual({
      host: "http://prowlarr:9696",
      api_key: "",
      verify: true,
    });
  });

  it("shows why a test failed", async () => {
    server.use(
      http.post("/api/config/prowlarr/test", () =>
        HttpResponse.json({
          success: false,
          error: "Prowlarr rejected the API key",
        }),
      ),
    );
    const user = userEvent.setup();
    renderSettings({
      prowlarr_host: "http://prowlarr:9696",
      prowlarr_apikey: "wrong",
    });

    await user.click(screen.getByRole("button", { name: /test connection/i }));

    expect((await screen.findByRole("alert")).textContent).toContain(
      "Prowlarr rejected the API key",
    );
  });

  it("cannot test without a URL and a key", () => {
    renderSettings({ prowlarr_host: "http://prowlarr:9696" });

    expect(
      (
        screen.getByRole("button", {
          name: /test connection/i,
        }) as HTMLButtonElement
      ).disabled,
    ).toBe(true);
  });

  it("enables torrent search from settings", async () => {
    const changes: Array<[string, unknown]> = [];
    const user = userEvent.setup();
    render(
      createElement(ProwlarrSettings, {
        config: { enable_torrent_search: false },
        formData: { enable_prowlarr: true },
        onChange: (key, value) => changes.push([key, value]),
      }),
    );

    const toggle = screen.getByRole<HTMLInputElement>("checkbox", {
      name: /enable torrent search/i,
    });
    expect(toggle.checked).toBe(false);
    await user.click(toggle);
    expect(changes).toEqual([["enable_torrent_search", true]]);
  });

  it("explains the scope of torrent search even without Prowlarr", () => {
    renderSettings({ enable_prowlarr: false });
    expect(
      screen.getByText(/Prowlarr and Torznab.*Download clients/),
    ).toBeTruthy();
    expect(screen.queryByText(/Prowlarr won't be searched/)).toBeNull();
  });

  it("warns only when both search options are off in the current form", () => {
    const config = { enable_torrent_search: true, prowlarr_usenet: true };
    const settings = (torrents: boolean, usenet: boolean) =>
      createElement(ProwlarrSettings, {
        config,
        formData: {
          enable_prowlarr: true,
          enable_torrent_search: torrents,
          prowlarr_usenet: usenet,
        },
        onChange: () => {},
      });
    const { rerender } = render(settings(false, false));
    const warning = /Prowlarr won't be searched/;
    expect(screen.getByText(warning).textContent).toContain(
      "Enable torrent search",
    );
    rerender(settings(true, false));
    expect(screen.queryByText(warning)).toBeNull();
    rerender(settings(false, true));
    expect(screen.queryByText(warning)).toBeNull();
  });

  it("keeps Usenet opt-in separate from torrent search", () => {
    renderSettings(
      { enable_prowlarr: true, prowlarr_usenet: true },
      { enable_torrent_search: false },
    );

    expect(
      screen.getByRole<HTMLInputElement>("checkbox", {
        name: /enable torrent search/i,
      }).checked,
    ).toBe(false);
    expect(
      screen.getByRole<HTMLInputElement>("checkbox", {
        name: /include usenet indexers/i,
      }).checked,
    ).toBe(true);
  });

  it("saves the Usenet opt-in", async () => {
    const changes: Array<[string, unknown]> = [];
    const user = userEvent.setup();
    render(
      createElement(ProwlarrSettings, {
        config: {},
        formData: { enable_prowlarr: true },
        onChange: (key, value) => changes.push([key, value]),
      }),
    );

    await user.click(
      screen.getByRole("checkbox", { name: /include usenet indexers/i }),
    );

    expect(changes).toEqual([["prowlarr_usenet", true]]);
  });

  it("hides the Usenet opt-in until Prowlarr search is on", () => {
    renderSettings({ enable_prowlarr: false });

    expect(
      screen.queryByRole("checkbox", { name: /include usenet indexers/i }),
    ).toBeNull();
  });
});
