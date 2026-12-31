import { t } from "@lingui/core/macro";
/**
 * What stops *every* search until a person acts: no indexer, no download
 * client, or the pause after a Mylar3 import.
 *
 * Read from `GET /api/search/health` alone, pure, no React. Every screen that
 * would otherwise promise progress ("Searching", "Queued", "Search 117
 * missing") asks this first, so the dashboard, Releases, Wanted and the series
 * page all tell the same story when nothing can run.
 *
 * The pause after a Mylar3 import counts too: it lasts until a person ends it.
 * A temporarily blocked indexer or a maintenance pause clears by itself and
 * stays the health band's business; calling those "can't search" would send
 * someone to Settings for nothing.
 */

import type { AcquisitionHealthResponse } from "@/hooks/useAcquisitionHealth";

export const SETTINGS_INDEXERS = "/settings?section=search";
export const SETTINGS_CLIENTS = "/settings?section=clients";
export const SETTINGS_ACQUISITION = "/settings?section=acquisition";

/**
 * True while the pause that follows a Mylar3 import waits for a person. No
 * running operation owns it (a repair or an import has a run id), and every
 * route reads "not ready" for as long as it lasts.
 */
export function isPausedAfterImport(
  health: AcquisitionHealthResponse | null | undefined,
): boolean {
  const maintenance = health?.maintenance;
  return (
    Boolean(maintenance?.blocked) &&
    !maintenance?.run_id &&
    (maintenance?.reason === "migration_reconciliation_pending_preview" ||
      importFailed(health))
  );
}

/** The import, or the last try to resume after it, did not finish. */
export function importFailed(
  health: AcquisitionHealthResponse | null | undefined,
): boolean {
  return health?.maintenance?.reason === "migration_reconciliation_failed";
}

export interface SearchBlocker {
  /** Stable identity for keys and tests, never rendered. */
  key: "indexer" | "client" | "paused";
  /** The Needs you headline. */
  headline: string;
  /** What it stops, in one line. */
  detail: string;
  /** The short form for row labels: "no indexer". */
  short: string;
  fix: { label: string; to: string };
}

const INDEXER = (): SearchBlocker => ({
  key: "indexer",
  headline: t`No indexer, so nothing can be searched`,
  detail: t`Add Prowlarr, a Newznab or Torznab indexer, or turn on GetComics.`,
  short: t`no indexer`,
  fix: { label: t`Add an indexer`, to: SETTINGS_INDEXERS },
});

const CLIENT = (): SearchBlocker => ({
  key: "client",
  headline: t`No download client, so nothing can be downloaded`,
  detail: t`Add SABnzbd, NZBGet, qBittorrent, or another client.`,
  short: t`no download client`,
  fix: { label: t`Add a download client`, to: SETTINGS_CLIENTS },
});

const PAUSED = (): SearchBlocker => ({
  key: "paused",
  headline: t`Paused since the Mylar3 import`,
  detail: t`Nothing is searched, downloaded, imported or refreshed until you resume.`,
  short: t`Mylar3 import not reviewed`,
  fix: { label: t`Review and resume`, to: SETTINGS_ACQUISITION },
});

/** Routes that hand a release to an outside client. DDL downloads itself. */
const CLIENT_ROUTES = ["nzb", "torrent"];

/**
 * The pause after an import, then the setup gaps, indexer first. Empty when any route is ready, and empty
 * when health is unknown: absence of evidence is not a blocker either, and the
 * health band already says "Cannot determine health".
 */
export function searchBlockers(
  health: AcquisitionHealthResponse | null | undefined,
): SearchBlocker[] {
  if (!health || health.viable_route) return [];
  const blockers: SearchBlocker[] = [];
  if (isPausedAfterImport(health)) blockers.push(PAUSED());
  const routes = health.routes ?? {};
  if (Object.keys(routes).length === 0) return blockers;

  const configuredIndexers =
    (health.providers?.length ?? 0) +
    Object.values(routes).reduce(
      (sum, route) => sum + Number(route.configured_provider_count ?? 0),
      0,
    );

  if (configuredIndexers === 0) blockers.push(INDEXER());

  // A DDL provider downloads by itself, so it needs no client. A client that
  // is chosen but half set up (no host, bad path) is a breakage the health
  // band reports in red, not a step never taken.
  const ddlEnabled = Boolean(routes.ddl?.enabled);
  const noClientChosen = CLIENT_ROUTES.every((key) => {
    const route = routes[key];
    return route?.enabled === false || route?.downstream === "disabled";
  });
  if (noClientChosen && !ddlEnabled) blockers.push(CLIENT());
  return blockers;
}

/**
 * Why searching cannot happen, in row-label form ("no indexer"), or null when
 * it can. The first gap wins: without an indexer there is nothing to hand a client.
 */
export function searchPausedReason(blockers: SearchBlocker[]): string | null {
  return blockers[0]?.short ?? null;
}

/**
 * Whether a finished download reaches the library only through the completed
 * downloads folder. True as well while no client is set up, and when that is
 * not known.
 */
export function needsDownloadsFolder(
  health: AcquisitionHealthResponse | null | undefined,
): boolean {
  const routes = health?.routes ?? {};
  const clients = CLIENT_ROUTES.map((key) => routes[key]).filter(
    (route) => route?.enabled,
  );
  if (clients.length === 0) return !routes.ddl?.enabled;
  return clients.some((route) => route.imports_finished !== true);
}

/**
 * A download was sent and nothing will import it. It does not stop a search, so
 * it is not one of `searchBlockers`. A client is set up then, so its key is free.
 */
export function folderGap(
  health: AcquisitionHealthResponse | null | undefined,
): SearchBlocker | null {
  if (!health?.waits_for_folder) return null;
  const headline = t`Finished downloads do not reach your library`;
  return {
    key: "client",
    headline,
    detail: t`Comicarr does not know the folder your download client puts them in.`,
    short: headline,
    fix: { label: t`Choose the folder`, to: SETTINGS_CLIENTS },
  };
}
