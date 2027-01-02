import userEvent from "@testing-library/user-event";
import { createElement } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { http, HttpResponse } from "msw";
import { server } from "../mocks/server";
import { render, screen, waitFor } from "../test-utils";
import { prepareConfigSaveData, withServerValues } from "@/lib/configSave";
import type { ReadableConfig } from "@/types/config.generated";
import SettingsPage from "@/pages/SettingsPage";
import { settingsPanelClassName } from "@/lib/settingsPanel";

afterEach(() => {
  vi.unstubAllGlobals();
});

/** The heading is there while the page loads too, so wait for the version beside it. */
function findLoadedSettings() {
  return screen.findByText(/ · .*config\.ini/);
}

describe("settings configuration", () => {
  it("chooses the library and import folders from Folders and naming", async () => {
    let saved: unknown = null;
    server.use(
      http.get("/api/config", () =>
        HttpResponse.json({ comic_dir: "/comics" }),
      ),
      http.put("/api/config", async ({ request }) => {
        saved = await request.json();
        return HttpResponse.json({ success: true });
      }),
    );
    const user = userEvent.setup();

    render(createElement(SettingsPage), {
      route: "/settings?section=media",
      useMemoryRouter: true,
    });
    const folder = await screen.findByLabelText("Library folder");
    expect(folder.hasAttribute("readonly")).toBe(false);
    await user.type(folder, "/data/comics");
    const inbox = screen.getByLabelText("Import folder");
    expect(inbox.hasAttribute("readonly")).toBe(false);
    await user.type(inbox, "/data/imports");
    await user.click(
      screen.getByRole("radio", { name: "File them into the library" }),
    );
    await user.click(screen.getByRole("button", { name: "Save Changes" }));

    await waitFor(() => expect(saved).not.toBeNull());
    expect(saved).toMatchObject({
      destination_dir: "/data/comics",
      import_dir: "/data/imports",
      imp_move: true,
    });
  });

  it("keeps what another device saved while the page was open", async () => {
    let stored: Record<string, unknown> = {
      file_format: "$Series $Issue",
      folder_format: "$Series ($Year)",
      destination_dir: "/comics",
    };
    const sent: unknown[] = [];
    server.use(
      http.get("/api/config", () => HttpResponse.json(stored)),
      http.put("/api/config", async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        sent.push(body);
        stored = { ...stored, ...body };
        return HttpResponse.json({ success: true });
      }),
    );
    const user = userEvent.setup();
    render(createElement(SettingsPage), {
      route: "/settings?section=media",
      useMemoryRouter: true,
    });
    const library = await screen.findByLabelText("Library folder");
    const save = () =>
      user.click(screen.getByRole("button", { name: "Save Changes" }));

    // The other device saves after this page was opened.
    stored = { ...stored, file_format: "$Series #$Issue", minsize: "25" };
    await user.type(library, "/a");
    await save();
    await screen.findByDisplayValue("$Series #$Issue");
    await user.type(library, "/b");
    await save();

    await waitFor(() => expect(sent).toHaveLength(2));
    expect(sent).toEqual([
      { destination_dir: "/comics/a" },
      { destination_dir: "/comics/a/b" },
    ]);
  });

  it("keeps an edit when the settings are read again", () => {
    const original = { file_format: "a", minsize: "10", use_minsize: false };
    const form = { ...original, minsize: "15", sab_apikey: "new-key" };
    const config = { file_format: "b", minsize: "25", use_minsize: true };
    expect(withServerValues(form, original, config as ReadableConfig)).toEqual({
      file_format: "b",
      minsize: "15",
      use_minsize: true,
      sab_apikey: "new-key",
    });
  });

  it("sends a saved key again only to a new address of its server", () => {
    const config = {
      sab_host: "http://sab",
      sab_category: "comics",
      sab_apikey_set: true,
    } as ReadableConfig;
    const saved = { ...config, sab_apikey: "typed-here" };
    const send = (edit: Partial<typeof saved>) =>
      prepareConfigSaveData({ ...saved, ...edit }, config, saved);

    expect(send({ sab_category: "manga" })).toEqual({ sab_category: "manga" });
    expect(send({ sab_apikey: "newer" })).toEqual({ sab_apikey: "newer" });
    expect(send({ sab_host: "http://nas" })).toEqual({
      sab_host: "http://nas",
      sab_apikey: "typed-here",
    });
    // The first save, or one that failed before.
    expect(
      prepareConfigSaveData(
        { ...config, sab_apikey: "typed-here" },
        config,
        config,
      ),
    ).toEqual({ sab_apikey: "typed-here" });
  });

  it("sends only edits while the settings are still being read after a save", () => {
    const config = { file_format: "a", minsize: "10" } as ReadableConfig;
    const saved = { file_format: "b", minsize: "10" };
    expect(
      prepareConfigSaveData({ ...saved, minsize: "15" }, config, saved),
    ).toEqual({ minsize: "15" });
    // Back to the value from before the save.
    expect(
      prepareConfigSaveData({ ...saved, file_format: "a" }, config, saved),
    ).toEqual({ file_format: "a" });
  });

  it("makes the browser ask before unsaved settings are lost", async () => {
    server.use(
      http.get("/api/config", () => HttpResponse.json({ rename_files: true })),
    );
    const leaves = () =>
      window.dispatchEvent(new Event("beforeunload", { cancelable: true }));
    render(createElement(SettingsPage), {
      route: "/settings?section=media",
      useMemoryRouter: true,
    });

    const rename = await screen.findByRole("checkbox", {
      name: /^Rename downloaded files\b/,
    });
    await waitFor(() =>
      expect((rename as HTMLInputElement).checked).toBe(true),
    );
    expect(leaves()).toBe(true);
    await userEvent.click(rename);
    expect(leaves()).toBe(false);
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(leaves()).toBe(true);
  });

  it("asks what happens to the files when an import folder is set for the first time", async () => {
    let saved: unknown = null;
    server.use(
      http.get("/api/config", () =>
        HttpResponse.json({ comic_dir: "/comics", imp_move: false }),
      ),
      http.put("/api/config", async ({ request }) => {
        saved = await request.json();
        return HttpResponse.json({ success: true });
      }),
    );
    const user = userEvent.setup();
    render(createElement(SettingsPage), {
      route: "/settings?section=media",
      useMemoryRouter: true,
    });
    const inbox = await screen.findByLabelText("Import folder");
    expect(screen.queryByRole("radio")).toBeNull();
    await user.type(inbox, "/data/imports");
    const [file, leave] = screen.getAllByRole("radio") as HTMLInputElement[];
    expect([file.checked, leave.checked]).toEqual([false, false]);
    await user.click(screen.getByRole("button", { name: "Save Changes" }));

    const group = screen.getByRole("group", {
      name: "When a file matches a series in your library",
    });
    await waitFor(() =>
      expect(group.textContent).toContain(
        "Choose what happens to the files in the import folder.",
      ),
    );
    expect(saved).toBeNull();

    await user.click(leave);
    expect(leave.checked).toBe(true);
    await user.click(screen.getByRole("button", { name: "Save Changes" }));

    await waitFor(() => expect(saved).toEqual({ import_dir: "/data/imports" }));
  });

  it("asks nothing when an import folder is already set, and shows what it does", async () => {
    let saved: unknown = null;
    server.use(
      http.get("/api/config", () =>
        HttpResponse.json({ import_dir: "/imports", imp_move: false }),
      ),
      http.put("/api/config", async ({ request }) => {
        saved = await request.json();
        return HttpResponse.json({ success: true });
      }),
    );
    const user = userEvent.setup();
    render(createElement(SettingsPage), {
      route: "/settings?section=media",
      useMemoryRouter: true,
    });
    const leave = await screen.findByRole("radio", {
      name: "Leave them in the import folder",
    });
    expect((leave as HTMLInputElement).checked).toBe(true);
    await user.type(screen.getByLabelText("Import folder"), "2");
    await user.click(screen.getByRole("button", { name: "Save Changes" }));

    await waitFor(() => expect(saved).toEqual({ import_dir: "/imports2" }));
  });

  it("turns off renaming of downloaded files from Folders and naming", async () => {
    let saved: unknown = null;
    server.use(
      http.get("/api/config", () => HttpResponse.json({ rename_files: true })),
      http.put("/api/config", async ({ request }) => {
        saved = await request.json();
        return HttpResponse.json({ success: true });
      }),
    );
    const user = userEvent.setup();

    render(createElement(SettingsPage), {
      route: "/settings?section=media",
      useMemoryRouter: true,
    });
    const rename = await screen.findByRole("checkbox", {
      name: /^Rename downloaded files\b/,
    });
    await waitFor(() =>
      expect((rename as HTMLInputElement).checked).toBe(true),
    );
    await user.click(rename);
    await user.click(screen.getByRole("button", { name: "Save Changes" }));

    await waitFor(() => expect(saved).not.toBeNull());
    expect(saved).toEqual({ rename_files: false });
  });

  it("turns RSS on from Search settings, where the Wanted banner links", async () => {
    let saved: unknown = null;
    server.use(
      http.get("/api/config", () => HttpResponse.json({ enable_rss: false })),
      http.put("/api/config", async ({ request }) => {
        saved = await request.json();
        return HttpResponse.json({ success: true });
      }),
    );
    const user = userEvent.setup();

    render(createElement(SettingsPage), {
      route: "/settings?section=search",
      useMemoryRouter: true,
    });
    await user.click(
      await screen.findByRole("checkbox", { name: /^Enable RSS\b/ }),
    );
    await user.click(screen.getByRole("button", { name: "Save Changes" }));

    await waitFor(() => expect(saved).not.toBeNull());
    expect(saved).toEqual({ enable_rss: true });
  });

  it("shows and saves Usenet retention from Search settings", async () => {
    let saved: unknown = null;
    server.use(
      http.get("/api/config", () =>
        HttpResponse.json({ usenet_retention: 1500 }),
      ),
      http.put("/api/config", async ({ request }) => {
        saved = await request.json();
        return HttpResponse.json({ success: true });
      }),
    );
    const user = userEvent.setup();

    render(createElement(SettingsPage), {
      route: "/settings?section=search",
      useMemoryRouter: true,
    });
    const field = await screen.findByRole("spinbutton", {
      name: /^Usenet retention \(days\)/,
    });
    expect((field as HTMLInputElement).value).toBe("1500");
    await user.clear(field);
    await user.type(field, "5500");
    await user.click(screen.getByRole("button", { name: "Save Changes" }));

    await waitFor(() => expect(saved).not.toBeNull());
    expect(saved).toEqual({ usenet_retention: 5500 });
  });

  it("saves other settings while a stored Usenet retention of 0 is untouched", async () => {
    let saved: unknown = null;
    server.use(
      http.get("/api/config", () =>
        HttpResponse.json({ usenet_retention: 0, search_delay: 10 }),
      ),
      http.put("/api/config", async ({ request }) => {
        saved = await request.json();
        return HttpResponse.json({ success: true });
      }),
    );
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

    await waitFor(() => expect(saved).not.toBeNull());
    expect(saved).toEqual({ search_delay: 20 });
  });

  it("widens the Logs panel and keeps other tabs in a readable column", () => {
    expect(settingsPanelClassName("logs")).toContain("max-w-none");
    expect(settingsPanelClassName("logs")).not.toContain("max-w-4xl");
    expect(settingsPanelClassName("general")).toContain("max-w-4xl");
    expect(settingsPanelClassName("clients")).toContain("max-w-4xl");
  });

  it.each([
    ["disabled client with empty host", 3, ""],
    ["non-SAB client with legacy-invalid host", 1, "sab host without scheme"],
  ])(
    "saves unrelated settings for %s without validating SAB URL",
    async (_description, nzbDownloader, sabHost) => {
      let saved: unknown = null;
      server.use(
        http.get("/api/config", () =>
          HttpResponse.json({
            nzb_downloader: nzbDownloader,
            sab_host: sabHost,
            comicvine_enabled: true,
            mangadex_enabled: true,
          }),
        ),
        http.put("/api/config", async ({ request }) => {
          saved = await request.json();
          return HttpResponse.json({ success: true });
        }),
      );
      const user = userEvent.setup();

      render(createElement(SettingsPage));
      await findLoadedSettings();
      const comics = await screen.findByText("Comics (Comic Vine)");
      await user.click(comics);
      await user.click(screen.getByRole("button", { name: "Save Changes" }));

      await waitFor(() => expect(saved).not.toBeNull());
      expect(saved).toMatchObject({ comicvine_enabled: false });
    },
  );

  it("omits blank redacted secrets and raw API key values from saves", () => {
    const saveData = prepareConfigSaveData(
      {
        api_key: "do-not-send",
        ai_api_key: "",
        comicvine_api: "",
        mal_client_id: "",
        prowl_keys: "",
        slack_webhook_url: "",
        mattermost_webhook_url: "",
        discord_webhook_url: "",
        sab_apikey: "",
        comic_dir: "/comics",
      },
      {
        ai_api_key_set: true,
        comicvine_api_set: true,
        mal_client_id_set: true,
        prowl_keys_set: true,
        slack_webhook_url_set: true,
        mattermost_webhook_url_set: true,
        discord_webhook_url_set: true,
        sab_apikey_set: true,
      },
    );

    expect(saveData).toEqual({ comic_dir: "/comics" });
  });

  it("edits SABnzbd configuration from Download clients", async () => {
    let saved: unknown = null;
    server.use(
      http.get("/api/config", () =>
        HttpResponse.json({
          nzb_downloader: 0,
          nzb_downloader_label: "SABnzbd",
          sab_host: "http://sabnzbd:8080",
          sab_category: "comics",
          sab_directory: "/downloads",
          sab_verify: false,
          sab_apikey_set: true,
        }),
      ),
      http.put("/api/config", async ({ request }) => {
        saved = await request.json();
        return HttpResponse.json({ success: true });
      }),
    );
    const user = userEvent.setup();

    render(createElement(SettingsPage));
    await findLoadedSettings();
    await user.click(
      screen.getAllByRole("button", { name: "Download clients" })[0],
    );

    await user.click(
      await screen.findByRole("button", { name: "Edit SABnzbd" }),
    );
    const host = await screen.findByLabelText("URL");
    expect(screen.getByLabelText("API key").getAttribute("placeholder")).toBe(
      "Saved (enter a new one to change)",
    );
    await user.clear(host);
    await user.type(host, "http://sab:8080");
    await user.type(screen.getByLabelText("API key"), "replacement-key");
    await user.click(screen.getByRole("button", { name: "Save Changes" }));

    await waitFor(() => expect(saved).not.toBeNull());
    expect(saved).toMatchObject({ sab_host: "http://sab:8080" });
    expect(saved).toMatchObject({ sab_apikey: "replacement-key" });
  });

  it("asks for the qBittorrent password again when its server changes", async () => {
    let saved: unknown = null;
    server.use(
      http.get("/api/config", () =>
        HttpResponse.json({
          nzb_downloader: 3,
          enable_torrents: true,
          torrent_downloader: 5,
          qbittorrent_host: "http://qbit:8080",
          qbittorrent_username: "comicarr",
          qbittorrent_password_set: true,
        }),
      ),
      http.put("/api/config", async ({ request }) => {
        saved = await request.json();
        return HttpResponse.json({ success: true });
      }),
    );
    const user = userEvent.setup();
    render(createElement(SettingsPage));
    await findLoadedSettings();
    await user.click(
      screen.getAllByRole("button", { name: "Download clients" })[0],
    );
    await user.click(
      await screen.findByRole("button", { name: "Edit qBittorrent" }),
    );
    const url = screen.getByLabelText("URL");
    await user.clear(url);
    await user.type(url, "http://elsewhere:8080");
    await user.click(screen.getByRole("button", { name: "Save Changes" }));
    expect(
      await screen.findByText(
        "Enter the qBittorrent password again when changing the server",
      ),
    ).toBeTruthy();
    expect(saved).toBeNull();

    await user.type(screen.getByLabelText("Password"), "fresh");
    await user.click(screen.getByRole("button", { name: "Save Changes" }));
    await waitFor(() =>
      expect(saved).toEqual({
        qbittorrent_host: "http://elsewhere:8080",
        qbittorrent_password: "fresh",
      }),
    );
  });

  it("turns a client off and adds one from Add client", async () => {
    let saved: unknown = null;
    server.use(
      http.get("/api/config", () =>
        HttpResponse.json({
          nzb_downloader: 0,
          sab_host: "http://sab:8080",
          sab_apikey_set: true,
          enable_torrents: false,
          torrent_downloader: 0,
          enable_ddl: false,
        }),
      ),
      http.put("/api/config", async ({ request }) => {
        saved = await request.json();
        return HttpResponse.json({ success: true });
      }),
    );
    const user = userEvent.setup();
    render(createElement(SettingsPage));
    await findLoadedSettings();
    await user.click(
      screen.getAllByRole("button", { name: "Download clients" })[0],
    );

    const sab = await screen.findByRole("switch", {
      name: "Send Usenet releases to SABnzbd",
    });
    expect(sab.getAttribute("aria-checked")).toBe("true");
    await user.click(sab);
    expect(sab.getAttribute("aria-checked")).toBe("false");

    await user.click(screen.getByRole("button", { name: "Add client" }));
    await user.click(
      await screen.findByRole("menuitem", { name: "qBittorrent" }),
    );
    expect(
      screen
        .getByRole("switch", { name: "Send torrent releases to qBittorrent" })
        .getAttribute("aria-checked"),
    ).toBe("true");
    expect(screen.getByLabelText("URL")).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Save Changes" }));
    await waitFor(() =>
      expect(saved).toEqual({
        nzb_downloader: 3,
        torrent_downloader: 5,
        enable_torrents: true,
        enable_torrent_search: true,
      }),
    );
  });

  it("edits Newznab indexers without exposing stored API keys", async () => {
    let saved: unknown = null;
    server.use(
      http.get("/api/config/providers", () =>
        HttpResponse.json({
          newznab: {
            enabled: true,
            providers: [
              {
                id: 101,
                name: "Indexer",
                host: "https://indexer.test",
                verify: true,
                categories: "5030",
                enabled: true,
                api_key_set: true,
              },
            ],
          },
        }),
      ),
      http.put("/api/config/providers", async ({ request }) => {
        saved = await request.json();
        return HttpResponse.json({ success: true });
      }),
    );
    const user = userEvent.setup();

    render(createElement(SettingsPage));
    await findLoadedSettings();
    await user.click(
      screen.getAllByRole("button", { name: "Indexers and search" })[0],
    );

    const name = await screen.findByLabelText("Indexer name");
    expect(
      screen.getByLabelText("Indexer API key").getAttribute("placeholder"),
    ).toBe("API key saved (enter a new value to change)");
    await user.clear(name);
    await user.type(name, "My indexer");
    expect(screen.getByText("Unsaved indexer changes")).toBeTruthy();
    await user.click(screen.getAllByRole("button", { name: "General" })[0]);
    await screen.findByRole("alertdialog", {
      name: "Discard unsaved indexer changes?",
    });
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.getByLabelText("Indexer name")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Save indexers" }));

    await waitFor(() => expect(saved).not.toBeNull());
    expect(saved).toMatchObject({
      type: "newznab",
      providers: [
        expect.objectContaining({
          id: 101,
          name: "My indexer",
          api_key: "",
          api_key_set: true,
        }),
      ],
    });
  });

  it("shows the indexers that Prowlarr added and says which ones it changed", async () => {
    const indexer = (id: number, name: string) => ({
      id,
      name,
      host: `https://indexer.test/${id}/api`,
      verify: true,
      categories: "7030",
      enabled: true,
      api_key_set: true,
    });
    const providers = [indexer(1, "Own")];
    let saved: Record<string, unknown> | null = null;
    server.use(
      http.get("/api/config/providers", () =>
        HttpResponse.json({
          newznab: { enabled: true, providers },
          torznab: { enabled: false, providers: [] },
        }),
      ),
      http.put("/api/config/providers", async ({ request }) => {
        saved = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({ success: true });
      }),
    );
    const user = userEvent.setup();
    render(createElement(SettingsPage), {
      route: "/settings?section=search",
      useMemoryRouter: true,
    });
    const own = await screen.findByLabelText("Indexer name");

    providers.push(indexer(2, "Ix (Prowlarr)"));
    await user.click(screen.getAllByRole("button", { name: "General" })[0]);
    await waitFor(() => expect(own.isConnected).toBe(false));
    await user.click(
      screen.getAllByRole("button", { name: "Indexers and search" })[0],
    );
    expect(await screen.findByDisplayValue("Ix (Prowlarr)")).toBeTruthy();

    // A list with edits is not read again, so the third one is not on screen.
    await user.type(screen.getByDisplayValue("Own"), "!");
    providers.push(indexer(3, "Late (Prowlarr)"));
    document.dispatchEvent(new Event("visibilitychange"));
    await user.click(screen.getByRole("button", { name: "Save indexers" }));
    await waitFor(() => expect(saved).not.toBeNull());
    expect(saved).toMatchObject({ type: "newznab", changed_ids: [1] });
    expect(saved).not.toHaveProperty("enabled");
    expect(await screen.findByDisplayValue("Late (Prowlarr)")).toBeTruthy();
  });

  it("keeps the indexers on screen when they cannot be read again", async () => {
    let reads = 0;
    server.use(
      http.get("/api/config/providers", () => {
        reads += 1;
        if (reads > 1) return new HttpResponse(null, { status: 500 });
        return HttpResponse.json({
          newznab: {
            enabled: true,
            providers: [
              {
                id: 1,
                name: "Own",
                host: "https://own.test",
                verify: true,
                categories: "7030",
                enabled: true,
                api_key_set: true,
              },
            ],
          },
          torznab: { enabled: false, providers: [] },
        });
      }),
    );
    render(createElement(SettingsPage), {
      route: "/settings?section=search",
      useMemoryRouter: true,
    });
    await screen.findByDisplayValue("Own");

    window.dispatchEvent(new Event("visibilitychange"));
    // Once more by itself, about a second later.
    await waitFor(() => expect(reads).toBe(3), { timeout: 3000 });
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.getByDisplayValue("Own")).toBeTruthy();
  });

  it("keeps saved and newly added indexer field IDs unique", async () => {
    server.use(
      http.get("/api/config/providers", () =>
        HttpResponse.json({
          newznab: {
            enabled: true,
            providers: [
              {
                id: 1,
                name: "Saved indexer",
                host: "https://indexer.test",
                verify: true,
                categories: "5030",
                enabled: true,
                api_key_set: false,
              },
            ],
          },
        }),
      ),
    );
    const user = userEvent.setup();

    render(createElement(SettingsPage));
    await findLoadedSettings();
    await user.click(
      screen.getAllByRole("button", { name: "Indexers and search" })[0],
    );
    await screen.findByLabelText("Indexer name");
    await user.click(screen.getByRole("button", { name: "Add indexer" }));

    const names = screen.getAllByLabelText("Indexer name");
    expect(names).toHaveLength(2);
    expect(names.map((input) => input.id)).toHaveLength(
      new Set(names.map((input) => input.id)).size,
    );
  });

  it("edits Newznab categories and the RSS user ID as separate fields", async () => {
    let saved: unknown = null;
    server.use(
      http.get("/api/config/providers", () =>
        HttpResponse.json({
          newznab: {
            enabled: true,
            providers: [
              {
                id: 101,
                name: "Indexer",
                host: "https://indexer.test",
                verify: true,
                // Server-side split of the stored `42#7030` field. The uid
                // used to be folded into the Categories box, where editing
                // categories quietly rewrote it.
                categories: "7030",
                rss_uid: "42",
                enabled: true,
                api_key_set: true,
              },
            ],
          },
        }),
      ),
      http.put("/api/config/providers", async ({ request }) => {
        saved = await request.json();
        return HttpResponse.json({ success: true });
      }),
    );
    const user = userEvent.setup();

    render(createElement(SettingsPage));
    await findLoadedSettings();
    await user.click(
      screen.getAllByRole("button", { name: "Indexers and search" })[0],
    );

    const categories = await screen.findByLabelText("Categories");
    expect((categories as HTMLInputElement).value).toBe("7030");
    expect(
      (screen.getByLabelText("RSS user ID") as HTMLInputElement).value,
    ).toBe("42");

    await user.clear(categories);
    await user.type(categories, "7030,7020");
    await user.click(screen.getByRole("button", { name: "Save indexers" }));

    await waitFor(() => expect(saved).not.toBeNull());
    expect(saved).toMatchObject({
      type: "newznab",
      providers: [
        expect.objectContaining({ categories: "7030,7020", rss_uid: "42" }),
      ],
    });
  });

  it("requires a replacement indexer key when its server changes", async () => {
    let saved: unknown = null;
    server.use(
      http.get("/api/config/providers", () =>
        HttpResponse.json({
          newznab: {
            enabled: true,
            providers: [
              {
                id: 101,
                name: "Indexer",
                host: "https://indexer.test/api",
                verify: true,
                categories: "5030",
                enabled: true,
                api_key_set: true,
              },
            ],
          },
        }),
      ),
      http.put("/api/config/providers", async ({ request }) => {
        saved = await request.json();
        return HttpResponse.json({ success: true });
      }),
    );
    const user = userEvent.setup();

    render(createElement(SettingsPage));
    await findLoadedSettings();
    await user.click(
      screen.getAllByRole("button", { name: "Indexers and search" })[0],
    );
    const host = await screen.findByLabelText("Indexer URL");
    await user.clear(host);
    await user.type(host, "https://other.test/api");
    await user.click(screen.getByRole("button", { name: "Save indexers" }));

    expect(
      await screen.findByText(
        "Enter the API key again when changing an indexer server.",
      ),
    ).toBeTruthy();
    expect(saved).toBeNull();
  });

  it("adds a Torznab indexer when both provider lists start empty", async () => {
    server.use(
      http.get("/api/config/providers", () =>
        HttpResponse.json({
          newznab: { enabled: false, providers: [] },
          torznab: { enabled: false, providers: [] },
        }),
      ),
    );
    const user = userEvent.setup();

    render(createElement(SettingsPage));
    await findLoadedSettings();
    await user.click(
      screen.getAllByRole("button", { name: "Indexers and search" })[0],
    );
    await screen.findByRole("button", { name: "Add Torznab indexer" });
    await user.click(
      screen.getByRole("button", { name: "Add Torznab indexer" }),
    );

    expect(await screen.findByLabelText("Torznab indexer name")).toBeTruthy();
    expect(screen.queryByLabelText("RSS user ID")).toBeNull();
    expect(screen.getByText("Unsaved Torznab indexer changes")).toBeTruthy();
  });

  it("edits Torznab indexers without an RSS user ID field", async () => {
    let saved: unknown = null;
    server.use(
      http.get("/api/config/providers", () =>
        HttpResponse.json({
          newznab: { enabled: false, providers: [] },
          torznab: {
            enabled: true,
            providers: [
              {
                id: 202,
                name: "Prowlarr",
                host: "https://prowlarr.test/1/api",
                verify: true,
                categories: "7030",
                enabled: true,
                api_key_set: true,
              },
            ],
          },
        }),
      ),
      http.put("/api/config/providers", async ({ request }) => {
        saved = await request.json();
        return HttpResponse.json({ success: true });
      }),
    );
    const user = userEvent.setup();

    render(createElement(SettingsPage));
    await findLoadedSettings();
    await user.click(
      screen.getAllByRole("button", { name: "Indexers and search" })[0],
    );

    const name = await screen.findByLabelText("Torznab indexer name");
    expect(screen.queryByLabelText("RSS user ID")).toBeNull();
    expect(
      screen
        .getByLabelText("Torznab indexer API key")
        .getAttribute("placeholder"),
    ).toBe("API key saved (enter a new value to change)");
    await user.clear(name);
    await user.type(name, "My tracker");
    expect(screen.getByText("Unsaved Torznab indexer changes")).toBeTruthy();
    await user.click(
      screen.getByRole("button", { name: "Save Torznab indexers" }),
    );

    await waitFor(() => expect(saved).not.toBeNull());
    expect(saved).toMatchObject({
      type: "torznab",
      providers: [
        expect.objectContaining({
          id: 202,
          name: "My tracker",
          api_key: "",
          api_key_set: true,
        }),
      ],
    });
    expect(
      (saved as { providers: Array<Record<string, unknown>> }).providers[0],
    ).not.toHaveProperty("rss_uid");
  });

  it("requires a replacement Torznab key when its server changes", async () => {
    let saved: unknown = null;
    server.use(
      http.get("/api/config/providers", () =>
        HttpResponse.json({
          newznab: { enabled: false, providers: [] },
          torznab: {
            enabled: true,
            providers: [
              {
                id: 202,
                name: "Prowlarr",
                host: "https://prowlarr.test/1/api",
                verify: true,
                categories: "7030",
                enabled: true,
                api_key_set: true,
              },
            ],
          },
        }),
      ),
      http.put("/api/config/providers", async ({ request }) => {
        saved = await request.json();
        return HttpResponse.json({ success: true });
      }),
    );
    const user = userEvent.setup();

    render(createElement(SettingsPage));
    await findLoadedSettings();
    await user.click(
      screen.getAllByRole("button", { name: "Indexers and search" })[0],
    );
    const host = await screen.findByLabelText("Torznab indexer URL");
    await user.clear(host);
    await user.type(host, "https://other.test/1/api");
    await user.click(
      screen.getByRole("button", { name: "Save Torznab indexers" }),
    );

    expect(
      await screen.findByText(
        "Enter the API key again when changing an indexer server.",
      ),
    ).toBeTruthy();
    expect(saved).toBeNull();
  });

  it("keeps Newznab and Torznab field IDs unique when both have the same saved id", async () => {
    server.use(
      http.get("/api/config/providers", () =>
        HttpResponse.json({
          newznab: {
            enabled: true,
            providers: [
              {
                id: 1,
                name: "Usenet",
                host: "https://usenet.test",
                verify: true,
                categories: "7030",
                enabled: true,
                api_key_set: false,
              },
            ],
          },
          torznab: {
            enabled: true,
            providers: [
              {
                id: 1,
                name: "Prowlarr",
                host: "https://prowlarr.test",
                verify: true,
                categories: "7030",
                enabled: true,
                api_key_set: false,
              },
            ],
          },
        }),
      ),
    );
    const user = userEvent.setup();

    render(createElement(SettingsPage));
    await findLoadedSettings();
    await user.click(
      screen.getAllByRole("button", { name: "Indexers and search" })[0],
    );
    await screen.findByLabelText("Indexer name");

    const newznabName = screen.getByLabelText("Indexer name");
    const torznabName = screen.getByLabelText("Torznab indexer name");
    expect(newznabName.id).not.toBe(torznabName.id);
  });

  it("blocks dirty Torznab edits on section change when confirmation is declined", async () => {
    server.use(
      http.get("/api/config/providers", () =>
        HttpResponse.json({
          newznab: { enabled: false, providers: [] },
          torznab: {
            enabled: true,
            providers: [
              {
                id: 202,
                name: "Prowlarr",
                host: "https://prowlarr.test/1/api",
                verify: true,
                categories: "7030",
                enabled: true,
                api_key_set: true,
              },
            ],
          },
        }),
      ),
    );
    const user = userEvent.setup();

    render(createElement(SettingsPage));
    await findLoadedSettings();
    await user.click(
      screen.getAllByRole("button", { name: "Indexers and search" })[0],
    );
    const name = await screen.findByLabelText("Torznab indexer name");
    await user.type(name, " changed");
    await user.click(screen.getAllByRole("button", { name: "General" })[0]);

    await screen.findByRole("alertdialog", {
      name: "Discard unsaved indexer changes?",
    });
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.getByLabelText("Torznab indexer name")).toBeTruthy();
  });

  it("keeps explicit replacement secret values", () => {
    const saveData = prepareConfigSaveData(
      {
        api_key: "do-not-send",
        comicvine_api: "x".repeat(40),
        discord_webhook_url: "https://discord.com/api/webhooks/new",
      },
      {
        comicvine_api_set: true,
        discord_webhook_url_set: true,
      },
    );

    expect(saveData).toEqual({
      comicvine_api: "x".repeat(40),
      discord_webhook_url: "https://discord.com/api/webhooks/new",
    });
  });

  it("sends only settings that changed", () => {
    expect(
      prepareConfigSaveData(
        { sab_host: "https://sab.test:8080", comic_dir: "/new-comics" },
        { sab_host: "https://sab.test:8080", comic_dir: "/comics" },
      ),
    ).toEqual({ comic_dir: "/new-comics" });
  });
});

describe("SettingsPage", () => {
  it("opens the acquisition operator surface from Settings", async () => {
    server.use(
      http.get("/api/search/health", () =>
        HttpResponse.json({
          viable_route: true,
          maintenance: { blocked: false, drained: true, active_leases: 0 },
          routes: {},
          workers: {},
          acquisition: {},
        }),
      ),
      http.get("/api/system/diagnostics", () =>
        HttpResponse.json({
          build: { id: "test-build", commit: "abc1234", verified: true },
        }),
      ),
    );
    const user = userEvent.setup();

    render(createElement(SettingsPage));

    await findLoadedSettings();
    await user.click(
      (await screen.findAllByRole("button", { name: "Acquisition health" }))[0],
    );

    expect(await screen.findByText("Evidence-driven repair")).toBeTruthy();
  });

  it("blocks dirty indexer edits on internal SPA links when confirmation is declined", async () => {
    server.use(
      http.get("/api/config/providers", () =>
        HttpResponse.json({
          newznab: {
            enabled: true,
            providers: [
              {
                id: 1,
                name: "Indexer",
                host: "https://indexer.test",
                verify: true,
                categories: "5030",
                enabled: true,
                api_key_set: false,
              },
            ],
          },
        }),
      ),
    );
    const user = userEvent.setup();

    render(
      createElement(
        "div",
        null,
        createElement("a", { href: "/library" }, "Library preview link"),
        createElement(SettingsPage),
      ),
    );
    await findLoadedSettings();
    await user.click(
      screen.getAllByRole("button", { name: "Indexers and search" })[0],
    );
    const name = await screen.findByLabelText("Indexer name");
    await user.type(name, " changed");
    await user.click(
      screen.getByRole("link", { name: "Library preview link" }),
    );

    await screen.findByRole("alertdialog", {
      name: "Discard unsaved indexer changes?",
    });
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.getByLabelText("Indexer name")).toBeTruthy();
  });

  it("shows the Updates group with toggles, diagnostics, and Check now", async () => {
    server.use(
      http.get("/api/config", () =>
        HttpResponse.json({
          check_github: true,
          announce_releases: false,
          config_path: "/config/config.ini",
          data_dir: "/data",
          python_version: "3.12.0",
        }),
      ),
      http.get("/api/system/version", () =>
        HttpResponse.json({
          release_version: "0.21.0",
          latest_version: "0.22.0",
          update_state: "behind",
          update_reason: null,
          pending_whats_new: null,
        }),
      ),
      http.get("/api/system/whats-new/archive", () =>
        HttpResponse.json({
          sections: [{ version: "0.21.0", bullets: ["notes"] }],
          pending: null,
          current: "0.21.0",
          last_seen: "0.21.0",
        }),
      ),
    );
    const user = userEvent.setup();

    render(createElement(SettingsPage));
    await findLoadedSettings();
    await user.click(
      (await screen.findAllByRole("button", { name: "About" }))[0],
    );

    expect(await screen.findByText("Updates")).toBeTruthy();
    expect(screen.getByText("Check for updates")).toBeTruthy();
    expect(screen.getByText("Announce releases to notifiers")).toBeTruthy();
    expect(
      await screen.findByText("Update available: 0.21.0 → 0.22.0"),
    ).toBeTruthy();
    expect(screen.getByRole("button", { name: "Check now" })).toBeTruthy();
    // Order: Updates → What's new → Support bundle → Build / environment.
    const updates = screen.getByText("Updates");
    // SettingGroup title (exact); archive no longer duplicates an h2.
    const whatsNew = screen.getByText("What's new");
    expect(await screen.findByTestId("whats-new-archive-summary")).toBeTruthy();
    const supportBundle = screen.getByText("Support bundle");
    const build = screen.getByText("Build / environment");
    expect(
      updates.compareDocumentPosition(whatsNew) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      whatsNew.compareDocumentPosition(supportBundle) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      supportBundle.compareDocumentPosition(build) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      screen.getByRole("button", { name: "Create support bundle" }),
    ).toBeTruthy();
    // AUTO_UPDATE must not appear.
    expect(screen.queryByText(/auto.?update/i)).toBeNull();
    // No GitHub/git wording in the operator-facing labels/help in this group.
    expect(screen.queryByText(/GitHub/i)).toBeNull();
  });

  it("shows unknown update reason in operator language", async () => {
    server.use(
      http.get("/api/config", () =>
        HttpResponse.json({
          check_github: false,
          announce_releases: false,
        }),
      ),
      http.get("/api/system/version", () =>
        HttpResponse.json({
          update_state: "unknown",
          update_reason: "unreachable",
        }),
      ),
    );
    const user = userEvent.setup();

    render(createElement(SettingsPage));
    await findLoadedSettings();
    await user.click(
      (await screen.findAllByRole("button", { name: "About" }))[0],
    );

    expect(
      await screen.findByText("Could not reach the release source"),
    ).toBeTruthy();
  });
});

describe("settings values the server would change (#1492)", () => {
  it("refuses a search interval below the minimum on the field, without saving", async () => {
    let saved: unknown = null;
    server.use(
      http.get("/api/config", () =>
        HttpResponse.json({ search_interval: 1440, comicvine_enabled: true }),
      ),
      http.put("/api/config", async ({ request }) => {
        saved = await request.json();
        return HttpResponse.json({ success: true });
      }),
    );
    const user = userEvent.setup();
    render(createElement(SettingsPage), {
      route: "/settings?section=media",
      useMemoryRouter: true,
    });

    const field = await screen.findByLabelText("Search Interval");
    await user.clear(field);
    await user.type(field, "-5");
    await user.click(screen.getByRole("button", { name: "Save Changes" }));

    const message = "Search interval must be 360 minutes or more.";
    expect(
      await screen.findAllByText(message, { exact: false }),
    ).not.toHaveLength(0);
    expect(field.getAttribute("aria-invalid")).toBe("true");
    expect((field as HTMLInputElement).value).toBe("-5");
    expect(saved).toBeNull();
  });

  it("shows the server's refusal on the field it names", async () => {
    server.use(
      http.get("/api/config", () =>
        HttpResponse.json({
          comicvine_enabled: true,
          mangadex_enabled: true,
          mangadex_languages: "en",
        }),
      ),
      http.put("/api/config", () =>
        HttpResponse.json(
          {
            success: false,
            error: "Unknown MangaDex language code: zz-top",
            code: "mangadex_language_unknown",
            field: "mangadex_languages",
            params: { codes: "zz-top" },
          },
          { status: 400 },
        ),
      ),
    );
    const user = userEvent.setup();
    render(createElement(SettingsPage), {
      route: "/settings?section=api",
      useMemoryRouter: true,
    });

    const field = await screen.findByLabelText("Languages");
    await user.type(field, ",ja");
    await user.click(screen.getByRole("button", { name: "Save Changes" }));

    const message =
      "Unknown MangaDex language code: zz-top. Use codes like en, ja or pt-br.";
    expect(await screen.findAllByText(message)).not.toHaveLength(0);
    expect(field.getAttribute("aria-invalid")).toBe("true");
  });
});
