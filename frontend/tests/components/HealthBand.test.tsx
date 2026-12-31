import { describe, expect, it } from "vitest";
import { http, HttpResponse } from "msw";
import { server } from "../mocks/server";
import { renderMinimal, screen, waitFor } from "../test-utils";
import HealthBand from "@/components/dashboard/HealthBand";

const MINUTE_MS = 60_000;

/** Epoch seconds, `minutes` before now — the shape `provider_searches` stores. */
function minutesAgo(minutes: number): number {
  return Math.floor((Date.now() - minutes * MINUTE_MS) / 1000);
}

function installHealth(payload: unknown) {
  server.use(http.get("/api/search/health", () => HttpResponse.json(payload)));
}

/** `SEARCH_INTERVAL` in minutes, so a test can place a run either side of 2×. */
function installConfig(searchInterval: number) {
  server.use(
    http.get("/api/config", () =>
      HttpResponse.json({ search_interval: searchInterval }),
    ),
  );
}

const healthyPayload = {
  viable_route: true,
  routes: {
    nzb: {
      ready: true,
      reason: "ready",
      downstream: "sabnzbd",
      providers: [
        { name: "nzbgeek", kind: "newznab", blocked: false, attempted: true },
        {
          name: "drunkenslug",
          kind: "newznab",
          blocked: false,
          attempted: true,
        },
      ],
    },
  },
  workers: { search: { state: "idle", alive: true, healthy: true } },
  maintenance: { blocked: false },
  blocked_producer_count: 0,
  providers: [{ provider: "nzbgeek", lastrun: minutesAgo(12) }],
};

/** The band once its queries have answered, whatever they answered. */
async function band(): Promise<HTMLElement> {
  return await screen.findByRole("region", { name: "Acquisition health" });
}

describe("HealthBand", () => {
  it("renders healthy as one quiet line above the last-successful-search", async () => {
    installHealth(healthyPayload);
    installConfig(1440);

    renderMinimal(<HealthBand />);

    expect((await band()).getAttribute("data-tone")).toBe("healthy");
    // One quiet row per healthy signal.
    expect(screen.getByText("SABnzbd ready")).toBeTruthy();
    expect(screen.getByText("2 of 2 indexers responding")).toBeTruthy();
    expect(screen.getByText("Search running")).toBeTruthy();
    expect(
      screen.getByText("Last successful search: 12 minutes ago"),
    ).toBeTruthy();
  });

  it("names the degraded component and keeps the healthy ones quiet", async () => {
    installHealth({
      ...healthyPayload,
      workers: {
        search: { alive: true },
        postprocess: { state: "stopped", alive: false },
      },
    });
    installConfig(1440);

    renderMinimal(<HealthBand />);

    expect((await band()).getAttribute("data-tone")).toBe("degraded");
    expect(screen.getByText("Post-processing worker not running")).toBeTruthy();
    expect(screen.getByText("SABnzbd ready")).toBeTruthy();
    expect(screen.getByText("2 of 2 indexers responding")).toBeTruthy();
  });

  it("says when finished torrents would never be imported", async () => {
    const torrent = { enabled: true, ready: true, downstream: "qbittorrent" };
    installHealth({
      ...healthyPayload,
      routes: { torrent: { ...torrent, imports_finished: false } },
    });
    installConfig(1440);

    renderMinimal(<HealthBand />);

    expect((await band()).getAttribute("data-tone")).toBe("degraded");
    expect(
      screen.getByText(/^Finished torrents are not imported: no completed/),
    ).toBeTruthy();
    expect(
      screen
        .getByRole("link", { name: "open download clients" })
        .getAttribute("href"),
    ).toBe("/settings?section=clients");
  });

  it.each([
    [
      { ready: false, path_ready: false, imports_finished: false },
      "Finished Usenet downloads are not imported: no completed downloads folder is set",
    ],
    [
      { ready: true, path_ready: false, imports_finished: true },
      "The completed downloads folder cannot be read, so finished Usenet downloads may not be imported",
    ],
    [{ ready: true, path_ready: null, imports_finished: true }, null],
    [{ ready: true, path_ready: true, imports_finished: true }, null],
  ])("warns when a Usenet download has no folder: %o", async (nzb, text) => {
    installHealth({
      ...healthyPayload,
      routes: { nzb: { enabled: true, downstream: "sabnzbd", ...nzb } },
    });
    installConfig(1440);

    renderMinimal(<HealthBand />);

    await band();
    const warnings = screen
      .queryAllByText(/completed downloads folder/)
      .map((row) => row.textContent);
    expect(warnings).toEqual(text ? [text] : []);
  });

  it("links a blocked route to where it is fixed", async () => {
    installHealth({
      ...healthyPayload,
      viable_route: false,
      routes: {
        nzb: {
          ready: false,
          reason: "client_not_ready",
          downstream: "sabnzbd",
        },
      },
    });
    installConfig(1440);

    renderMinimal(<HealthBand />);

    expect((await band()).getAttribute("data-tone")).toBe("blocked");
    expect(
      screen.getByText(
        "No usable download route — the download client is not configured",
      ),
    ).toBeTruthy();
    expect(
      screen
        .getByRole("link", { name: "open download clients" })
        .getAttribute("href"),
    ).toBe("/settings?section=clients");
  });

  it("renders degraded, not healthy and not absent, when the endpoint fails", async () => {
    server.use(
      http.get(
        "/api/search/health",
        () => new HttpResponse(null, { status: 500 }),
      ),
    );
    installConfig(1440);

    renderMinimal(<HealthBand />);

    expect((await band()).getAttribute("data-tone")).toBe("degraded");
    expect(screen.getByText("Cannot determine health")).toBeTruthy();
    // Absence of evidence is never health, and the load-bearing line still shows.
    expect(screen.queryByText(/indexers responding/)).toBeNull();
    expect(screen.getByText("Last successful search: unknown")).toBeTruthy();
  });

  it("degrades on a stale last successful search while every component reports fine", async () => {
    installHealth({
      ...healthyPayload,
      providers: [{ provider: "nzbgeek", lastrun: minutesAgo(11 * 1440) }],
    });
    installConfig(1440);

    renderMinimal(<HealthBand />);

    expect((await band()).getAttribute("data-tone")).toBe("degraded");
    expect(
      screen.getByText("Last successful search: 11 days ago"),
    ).toBeTruthy();
    // No component complained. The band says so anyway — the silent failure.
    // One quiet row per healthy signal.
    expect(screen.getByText("SABnzbd ready")).toBeTruthy();
    expect(screen.getByText("2 of 2 indexers responding")).toBeTruthy();
    expect(screen.getByText("Search running")).toBeTruthy();
  });

  it("never hides the last-successful-search line, even having never run", async () => {
    installHealth({ ...healthyPayload, providers: [] });
    installConfig(1440);

    renderMinimal(<HealthBand />);

    expect((await band()).getAttribute("data-tone")).toBe("degraded");
    expect(screen.getByText("Last successful search: never")).toBeTruthy();
  });

  it("occupies its final position while loading, rather than popping in", async () => {
    installHealth(healthyPayload);
    installConfig(1440);

    renderMinimal(<HealthBand />);

    expect(screen.getByTestId("health-band-loading")).toBeTruthy();
    await waitFor(() =>
      expect(screen.queryByTestId("health-band-loading")).toBeNull(),
    );
  });

  it("asks for the disk when the library folder is empty", async () => {
    installHealth({
      ...healthyPayload,
      missing_libraries: ["/comics", "/manga"],
    });
    installConfig(1440);

    renderMinimal(<HealthBand />);

    expect((await band()).getAttribute("data-tone")).toBe("blocked");
    expect(
      screen.getByText(
        /^The library folder looks empty\. Is the disk connected\?.*: \/comics and \/manga\..*put any file or folder in it\.$/,
      ),
    ).toBeTruthy();
  });
});
