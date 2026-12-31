import { useEffect, useState } from "react";
import { beforeEach, describe, expect, it } from "vitest";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { server } from "../mocks/server";
import { render, screen } from "../test-utils";
import { DownloadClientsTab } from "@/components/settings/DownloadClientsTab";
import { SearchTab } from "@/components/settings/SearchTab";

type Values = Record<string, unknown>;

let form: Values = {};

/** One tab over a page form, as SettingsPage holds it. */
function Page({
  tab: Tab,
  config,
}: {
  tab: React.ElementType;
  config: Values;
}) {
  const [formData, setFormData] = useState(config);
  useEffect(() => {
    form = formData;
  }, [formData]);
  return (
    <Tab
      config={config}
      formData={formData}
      onChange={(key: string, value: unknown) =>
        setFormData((current) => ({ ...current, [key]: value }))
      }
    />
  );
}

const QBIT = { torrent_downloader: 5, qbittorrent_host: "http://qbit:8080" };
const clientSwitch = () =>
  screen.getByRole("switch", { name: /Send torrent releases/ });
const searchBox = () =>
  screen.queryByRole<HTMLInputElement>("checkbox", {
    name: /^Enable torrent search/,
  });

beforeEach(() => {
  form = {};
});

describe("torrent search beside the torrent client", () => {
  it("comes on with a torrent client that is added, and can be unticked", async () => {
    const user = userEvent.setup();
    render(
      <Page
        tab={DownloadClientsTab}
        config={{ enable_torrents: false, enable_torrent_search: false }}
      />,
    );
    expect(searchBox()).toBeNull();
    await user.click(screen.getByRole("button", { name: "Add client" }));
    await user.click(
      await screen.findByRole("menuitem", { name: "qBittorrent" }),
    );

    expect(form.enable_torrent_search).toBe(true);
    expect(searchBox()!.checked).toBe(true);
    await user.click(searchBox()!);
    expect(form.enable_torrent_search).toBe(false);
  });

  it("is not turned on by a Usenet client", async () => {
    const user = userEvent.setup();
    render(
      <Page
        tab={DownloadClientsTab}
        config={{ nzb_downloader: 3, enable_torrent_search: false }}
      />,
    );
    await user.click(screen.getByRole("button", { name: "Add client" }));
    await user.click(await screen.findByRole("menuitem", { name: "SABnzbd" }));

    expect(form.enable_torrent_search).toBe(false);
  });

  it("goes off with the client and comes back with it", async () => {
    const user = userEvent.setup();
    render(
      <Page
        tab={DownloadClientsTab}
        config={{ ...QBIT, enable_torrents: true, enable_torrent_search: true }}
      />,
    );
    await user.click(clientSwitch());
    expect(form.enable_torrent_search).toBe(false);
    await user.click(clientSwitch());
    expect(form.enable_torrent_search).toBe(true);
  });

  it("stays off for someone who had it off, and says so", async () => {
    const user = userEvent.setup();
    render(
      <Page
        tab={DownloadClientsTab}
        config={{
          ...QBIT,
          enable_torrents: true,
          enable_torrent_search: false,
        }}
      />,
    );
    expect(searchBox()!.checked).toBe(false);
    expect(
      screen.getByText(
        "Torrent search is off, so your torrent indexers are not searched.",
      ),
    ).toBeTruthy();
    await user.click(clientSwitch());
    await user.click(clientSwitch());
    expect(form.enable_torrents).toBe(true);
    expect(form.enable_torrent_search).toBe(false);
  });

  it("is left on when only the client was off", async () => {
    const user = userEvent.setup();
    render(
      <Page
        tab={DownloadClientsTab}
        config={{
          ...QBIT,
          enable_torrents: false,
          enable_torrent_search: true,
        }}
      />,
    );
    await user.click(clientSwitch());
    expect(form.enable_torrent_search).toBe(true);
    expect(searchBox()!.checked).toBe(true);
  });
});

describe("torrent search above the torrent indexers", () => {
  const OFF =
    "Torrent search is off, so your torrent indexers are not searched.";

  function useIndexers(enabled: boolean) {
    server.use(
      http.get("/api/config/providers", () =>
        HttpResponse.json({
          newznab: { enabled: false, providers: [] },
          torznab: {
            enabled,
            providers: [
              {
                id: 1,
                name: "Torz",
                host: "http://torz/api",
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
  }

  it("says that it is off and turns it on with the page's Save", async () => {
    useIndexers(true);
    const user = userEvent.setup();
    render(
      <Page
        tab={SearchTab}
        config={{ enable_torrents: true, enable_torrent_search: false }}
      />,
    );
    await screen.findByText(OFF);
    await user.click(
      screen.getByRole("button", { name: "Enable torrent search" }),
    );

    expect(form.enable_torrent_search).toBe(true);
    expect(
      screen.getByText(
        "Torrent search turns on when you save the changes on this page.",
      ),
    ).toBeTruthy();
  });

  it("asks for a torrent client first, without a button", async () => {
    useIndexers(true);
    render(
      <Page
        tab={SearchTab}
        config={{ enable_torrents: false, enable_torrent_search: false }}
      />,
    );
    await screen.findByText(/Add a torrent client under Download clients/);
    expect(
      screen.queryByRole("button", { name: "Enable torrent search" }),
    ).toBeNull();
  });

  it.each([
    ["torrent search is on", true, true],
    ["the indexers are off", false, false],
  ])("is silent when %s", async (_when, indexers, search) => {
    useIndexers(indexers);
    render(
      <Page
        tab={SearchTab}
        config={{ enable_torrents: true, enable_torrent_search: search }}
      />,
    );
    await screen.findByDisplayValue("Torz");
    expect(screen.queryByText(/^Torrent search/)).toBeNull();
  });
});
