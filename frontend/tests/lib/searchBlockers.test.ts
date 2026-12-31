import { describe, expect, it } from "vitest";
import {
  folderGap,
  needsDownloadsFolder,
  searchBlockers,
  searchPausedReason,
} from "@/lib/searchBlockers";
import { UNCONFIGURED_SEARCH_HEALTH } from "../mocks/searchHealth";

const keys = (health: Parameters<typeof searchBlockers>[0]) =>
  searchBlockers(health).map((blocker) => blocker.key);

describe("searchBlockers", () => {
  it("names both setup gaps on an install with no indexer and no client", () => {
    const blockers = searchBlockers(UNCONFIGURED_SEARCH_HEALTH);
    expect(blockers.map((b) => b.key)).toEqual(["indexer", "client"]);
    expect(blockers[0].fix).toEqual({
      label: "Add an indexer",
      to: "/settings?section=search",
    });
    expect(blockers[1].fix).toEqual({
      label: "Add a download client",
      to: "/settings?section=clients",
    });
    expect(searchPausedReason(blockers)).toBe("no indexer");
  });

  it("is empty once any route is ready", () => {
    expect(keys({ ...UNCONFIGURED_SEARCH_HEALTH, viable_route: true })).toEqual(
      [],
    );
  });

  it("is empty while health is unknown, so screens keep their wording", () => {
    expect(keys(null)).toEqual([]);
    expect(keys(undefined)).toEqual([]);
    expect(keys({})).toEqual([]);
    expect(searchPausedReason([])).toBeNull();
  });

  it("asks only for a client once an indexer exists", () => {
    const routes = UNCONFIGURED_SEARCH_HEALTH.routes!;
    const blockers = searchBlockers({
      ...UNCONFIGURED_SEARCH_HEALTH,
      routes: {
        ...routes,
        nzb: { ...routes.nzb, configured_provider_count: 1 },
      },
    });
    expect(blockers.map((b) => b.key)).toEqual(["client"]);
    expect(searchPausedReason(blockers)).toBe("no download client");
  });

  it("leaves a chosen but broken client to the health band", () => {
    const routes = UNCONFIGURED_SEARCH_HEALTH.routes!;
    expect(
      keys({
        ...UNCONFIGURED_SEARCH_HEALTH,
        routes: {
          ...routes,
          nzb: {
            ...routes.nzb,
            enabled: true,
            downstream: "sabnzbd",
            reason: "client_not_ready",
            configured_provider_count: 2,
          },
        },
      }),
    ).toEqual([]);
  });

  it("needs no client for direct downloads", () => {
    const routes = UNCONFIGURED_SEARCH_HEALTH.routes!;
    expect(
      keys({
        ...UNCONFIGURED_SEARCH_HEALTH,
        routes: {
          ...routes,
          ddl: { ...routes.ddl, enabled: true, configured_provider_count: 1 },
        },
      }),
    ).toEqual([]);
  });

  const paused = (reason: string, run_id: string | null = null) => ({
    ...UNCONFIGURED_SEARCH_HEALTH,
    maintenance: { blocked: true, reason, run_id },
  });

  it.each([
    "migration_reconciliation_pending_preview",
    "migration_reconciliation_failed",
  ])("puts the pause after an import first: %s", (reason) => {
    const blockers = searchBlockers(paused(reason));
    expect(blockers.map((b) => b.key)).toEqual(["paused", "indexer", "client"]);
    expect(blockers[0].fix).toEqual({
      label: "Review and resume",
      to: "/settings?section=acquisition",
    });
  });

  it("leaves a pause that ends by itself to the health band", () => {
    expect(keys(paused("series repair", "repair-1"))).not.toContain("paused");
    expect(keys(paused("migration_in_progress"))).not.toContain("paused");
    expect(keys(paused("operator_maintenance"))).not.toContain("paused");
  });
});

describe("needsDownloadsFolder", () => {
  const needed = needsDownloadsFolder;
  const on = (imports_finished: boolean | null) => ({
    enabled: true,
    imports_finished,
  });

  it("is needed until a client or direct downloads are set up", () => {
    expect(needed(UNCONFIGURED_SEARCH_HEALTH)).toBe(true);
    expect(needed(null)).toBe(true);
    expect(needed({ routes: { ddl: { enabled: true } } })).toBe(false);
  });

  it("is not needed when Comicarr asks the client itself", () => {
    expect(needed({ routes: { nzb: on(true) } })).toBe(false);
    expect(needed({ routes: { nzb: on(true), torrent: on(false) } })).toBe(
      true,
    );
    expect(needed({ routes: { nzb: on(null) } })).toBe(true);
    // Direct downloads next to a client do not import what the client gets.
    expect(
      needed({ routes: { ddl: { enabled: true }, torrent: on(false) } }),
    ).toBe(true);
  });
});

describe("folderGap", () => {
  it("speaks only when the server says that a download waits", () => {
    expect(folderGap(null)).toBeNull();
    expect(folderGap(UNCONFIGURED_SEARCH_HEALTH)).toBeNull();
    expect(folderGap({ waits_for_folder: true })?.fix.to).toBe(
      "/settings?section=clients",
    );
    // It stops no search.
    expect(searchBlockers({ waits_for_folder: true })).toEqual([]);
  });
});
