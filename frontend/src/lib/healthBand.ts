import { ph, plural, t } from "@lingui/core/macro";
/**
 * The health band's reading of `GET /api/search/health` — the whole derivation,
 * pure, with no React and no I/O (docs/architecture/dashboard-spec.md §3.1).
 *
 * Two rules shape everything here:
 *
 * 1. **Absence of evidence is not health.** A missing payload is `unknown`, and
 *    `unknown` renders degraded. Every signal that cannot be substantiated says
 *    so rather than falling through to the healthy phrasing.
 * 2. **Last successful search fails loud on absence.** Every other signal
 *    reports the state of a component; this one reports whether the pipeline has
 *    actually produced a result. It degrades past 2× `SEARCH_INTERVAL` and is
 *    never hidden — in the failure that motivated the spec, every component
 *    reported itself fine while this line read "11 days ago".
 */

import { formatList, formatRelative } from "@/lib/intl";
import type {
  AcquisitionHealthResponse,
  AcquisitionRouteHealth,
  AcquisitionWorkerHealth,
} from "@/hooks/useAcquisitionHealth";
import { sanitizeAcquisitionMessage } from "@/hooks/useAcquisitionHealth";
import type { ConnectionCheck } from "@/hooks/useAcquisitionHealth";
import {
  isPausedAfterImport,
  searchBlockers,
  type SearchBlocker,
} from "@/lib/searchBlockers";
import { connectionVerdict } from "@/lib/connectionVerdict";

/** Quiet, amber, red — in escalating order, which is also their precedence. */
export type HealthTone = "healthy" | "degraded" | "blocked";

const TONE_RANK: Record<HealthTone, number> = {
  healthy: 0,
  degraded: 1,
  blocked: 2,
};

/** Where a blocked signal is fixed. Blocked names the component *and* links. */
export interface HealthFix {
  label: string;
  to: string;
}

export interface HealthSignal {
  /** Stable identity for keys and tests, never rendered. */
  key:
    | "library"
    | "route"
    | "import"
    | "usenet-import"
    | "indexers"
    | "torrent-search"
    | "workers"
    | "gate"
    | "unknown";
  tone: HealthTone;
  text: string;
  fix?: HealthFix;
}

export interface LastSearchLine {
  /** Epoch seconds of the newest completed provider search, if there is one. */
  at: number | null;
  /** Past 2× `SEARCH_INTERVAL`, or never having run at all. */
  stale: boolean;
  text: string;
}

export interface HealthBandView {
  tone: HealthTone;
  /** `true` when the endpoint itself could not be read. Renders degraded. */
  unknown: boolean;
  signals: HealthSignal[];
  lastSearch: LastSearchLine;
}

const SETTINGS_CLIENTS = "/settings?section=clients";
const SETTINGS_SEARCH = "/settings?section=search";
const SETTINGS_ACQUISITION = "/settings?section=acquisition";

/** Registry default for `SEARCH_INTERVAL`, in minutes. */
export const DEFAULT_SEARCH_INTERVAL_MINUTES = 1440;

/** Downstream keys as `_downstream_readiness` reports them. */
const DOWNSTREAM_LABELS = (): Record<string, string> => ({
  sabnzbd: "SABnzbd",
  nzbget: "NZBGet",
  blackhole: t`Blackhole`,
  qbittorrent: "qBittorrent",
  transmission: "Transmission",
  deluge: "Deluge",
  rtorrent: "rTorrent",
  utorrent: "uTorrent",
  watchfolder: t`Watch folder`,
  local: t`Direct download`,
});

/**
 * Route blockers, nearest-to-ready first, so the phrase names the smallest
 * remaining gap. Mirrors `_ROUTE_REASON_RANK` in `comicarr/app/search/health.py`.
 */
const ROUTE_REASONS = (): Array<[string, string]> => [
  ["providers_temporarily_blocked", t`every indexer is temporarily blocked`],
  ["path_not_ready", t`the download directory is not reachable`],
  ["client_not_ready", t`the download client is not configured`],
  [
    "unsupported_restart_correlation",
    t`the configured client cannot be verified after a restart`,
  ],
  ["provider_disabled", t`every configured indexer is disabled`],
  ["downloader_disabled", t`the download client is disabled`],
  ["provider_not_configured", t`no indexer is configured`],
  ["disabled", t`no route is enabled`],
];

const WORKER_LABELS = (): Record<string, string> => ({
  search: t`Search`,
  downloader: t`Download`,
  download: t`Download`,
  postprocess: t`Post-processing`,
  postprocessing: t`Post-processing`,
  post_processing: t`Post-processing`,
});

/** A finite, positive epoch — the client-side twin of `health.py::_timestamp`. */
function timestamp(value: unknown): number | null {
  const seconds = Number(value);
  return Number.isFinite(seconds) && seconds > 0 ? seconds : null;
}

function label(key: string, labels: Record<string, string>): string {
  return labels[key.toLowerCase()] ?? key;
}

/** "a", "a and b", "a, b, and c", in the reader's language. */
function listPhrase(items: string[]): string {
  return formatList(items);
}

function alive(worker: AcquisitionWorkerHealth): boolean {
  return Boolean(worker.alive ?? worker.live ?? worker.healthy);
}

/** The nearest-to-ready blocker across the routes that are not ready. */
function routeBlocker(
  routes: Array<[string, AcquisitionRouteHealth]>,
): { reason: string; phrase: string } | null {
  const reasons = new Set(
    routes
      .filter(([, route]) => !route.ready)
      .map(([, route]) =>
        String(route.reason ?? "")
          .trim()
          .toLowerCase(),
      ),
  );
  for (const [reason, phrase] of ROUTE_REASONS()) {
    if (reasons.has(reason)) return { reason, phrase };
  }
  return null;
}

function routeSignal(health: AcquisitionHealthResponse): HealthSignal {
  const routes = Object.entries(health.routes ?? {});
  const ready = routes.filter(([, route]) => route.ready);

  if (health.viable_route && ready.length > 0) {
    const names = Array.from(
      new Set(
        ready.map(([, route]) =>
          label(String(route.downstream ?? ""), DOWNSTREAM_LABELS()),
        ),
      ),
    ).filter(Boolean);
    return {
      key: "route",
      tone: "healthy",
      text:
        names.length > 0
          ? t`${ph({ routes: names.join(" + ") })} ready`
          : t`Download route ready`,
    };
  }

  const blocker = routeBlocker(routes);
  const providerBlocker =
    blocker?.reason === "provider_not_configured" ||
    blocker?.reason === "provider_disabled";
  return {
    key: "route",
    tone: "blocked",
    text: blocker
      ? t`No usable download route — ${ph({ reason: blocker.phrase })}`
      : t`No usable download route`,
    fix: providerBlocker
      ? { label: t`open search providers`, to: SETTINGS_SEARCH }
      : { label: t`open download clients`, to: SETTINGS_CLIENTS },
  };
}

/** Without the Folder Monitor a finished download stays where the client put it. */
function importSignals(health: AcquisitionHealthResponse): HealthSignal[] {
  const { torrent, nzb } = health.routes ?? {};
  const signals: HealthSignal[] = [];
  const add = (key: HealthSignal["key"], text: string) =>
    signals.push({
      key,
      tone: "degraded",
      text,
      fix: { label: t`open download clients`, to: SETTINGS_CLIENTS },
    });
  if (torrent?.enabled && torrent.imports_finished === false) {
    add(
      "import",
      t`Finished torrents are not imported: no completed downloads folder is set`,
    );
  }
  if (nzb?.enabled && nzb.imports_finished === false) {
    add(
      "usenet-import",
      t`Finished Usenet downloads are not imported: no completed downloads folder is set`,
    );
  } else if (nzb?.ready && nzb.path_ready === false) {
    add(
      "usenet-import",
      t`The completed downloads folder cannot be read, so finished Usenet downloads may not be imported`,
    );
  }
  return signals;
}

function indexerSignal(health: AcquisitionHealthResponse): HealthSignal {
  const byName = new Map<string, boolean>();
  for (const route of Object.values(health.routes ?? {})) {
    for (const provider of route.providers ?? []) {
      const name = String(provider.name ?? "").trim();
      if (!name) continue;
      byName.set(
        name,
        (byName.get(name) ?? false) || Boolean(provider.blocked),
      );
    }
  }

  const total = byName.size;
  if (total === 0) {
    return {
      key: "indexers",
      tone: "degraded",
      text: t`No indexers configured`,
      fix: { label: t`open search providers`, to: SETTINGS_SEARCH },
    };
  }

  const blocked = Array.from(byName.values()).filter(Boolean).length;
  if (blocked === 0) {
    return {
      key: "indexers",
      tone: "healthy",
      text: t`${total} of ${total} indexers responding`,
    };
  }
  return {
    key: "indexers",
    tone: blocked === total ? "blocked" : "degraded",
    text: plural(blocked, {
      one: "# indexer unreachable",
      other: "# indexers unreachable",
    }),
    fix: { label: t`open search providers`, to: SETTINGS_SEARCH },
  };
}

/** Every connection answers, yet nothing ever asks the torrent indexers. */
function torrentSearchSignals(
  health: AcquisitionHealthResponse,
): HealthSignal[] {
  if (!health.routes?.torrent?.search_off) return [];
  return [
    {
      key: "torrent-search",
      tone: "degraded",
      text: t`Torrent search is off, so your torrent indexers are not searched`,
      fix: { label: t`open search providers`, to: SETTINGS_SEARCH },
    },
  ];
}

function workerSignal(health: AcquisitionHealthResponse): HealthSignal {
  const workers = Object.entries(health.workers ?? {});

  if (
    workers.length === 0 ||
    (workers.length === 1 && workers[0][0] === "unavailable")
  ) {
    return {
      key: "workers",
      tone: "degraded",
      text: t`Cannot determine worker liveness`,
      fix: { label: t`open acquisition health`, to: SETTINGS_ACQUISITION },
    };
  }

  const down = workers.filter(([, worker]) => !alive(worker));
  if (down.length === 0) {
    const names = workers.map(([name]) => label(name, WORKER_LABELS()));
    return {
      key: "workers",
      tone: "healthy",
      text: t`${ph({ workers: listPhrase(names) })} running`,
    };
  }

  const downNames = listPhrase(
    down.map(([name]) => label(name, WORKER_LABELS())),
  );
  return {
    key: "workers",
    tone: "degraded",
    text: plural(down.length, {
      one: `${downNames} worker not running`,
      other: `${downNames} workers not running`,
    }),
    fix: { label: t`open acquisition health`, to: SETTINGS_ACQUISITION },
  };
}

/**
 * The runtime acquisition gate. Silent when open — a healthy band is one quiet
 * line, and "gate open" is not news.
 */
function gateSignal(health: AcquisitionHealthResponse): HealthSignal | null {
  const maintenance = health.maintenance;
  // `pausedSignal` already says this one, in words.
  if (isPausedAfterImport(health)) return null;
  if (maintenance?.blocked) {
    const reason = maintenance.reason
      ? sanitizeAcquisitionMessage(maintenance.reason)
      : "";
    return {
      key: "gate",
      tone: "degraded",
      text: reason
        ? t`Paused for maintenance: ${reason}`
        : t`Paused for maintenance`,
      fix: { label: t`open acquisition health`, to: SETTINGS_ACQUISITION },
    };
  }

  const deferred = Number(health.blocked_producer_count ?? 0);
  if (Number.isFinite(deferred) && deferred > 0) {
    return {
      key: "gate",
      tone: "degraded",
      text: plural(deferred, {
        one: "# producer deferred",
        other: "# producers deferred",
      }),
      fix: { label: t`open acquisition health`, to: SETTINGS_ACQUISITION },
    };
  }
  return null;
}

/** An unmounted disk leaves an empty folder. Comicarr writes nothing into it. */
function librarySignals(health: AcquisitionHealthResponse): HealthSignal[] {
  const folders = listPhrase(health.missing_libraries ?? []);
  if (!folders) return [];
  return [
    {
      key: "library",
      tone: "blocked",
      text: t`The library folder looks empty. Is the disk connected? Imports wait until it is: ${folders}. If it is empty on purpose, put any file or folder in it.`,
    },
  ];
}

/**
 * The newest completed provider search. Never hidden, and loud on absence:
 * "never" is the reading a pipeline that has produced nothing deserves.
 */
function lastSearchLine(
  health: AcquisitionHealthResponse | null,
  searchIntervalMinutes: number,
  now: number,
): LastSearchLine {
  if (!health) {
    return { at: null, stale: true, text: t`Last successful search: unknown` };
  }

  const runs = (health.providers ?? [])
    .map((provider) => timestamp(provider.lastrun))
    .filter((value): value is number => value !== null);
  const at = runs.length > 0 ? Math.max(...runs) : null;
  if (at === null) {
    return { at: null, stale: true, text: t`Last successful search: never` };
  }

  const interval =
    Number.isFinite(searchIntervalMinutes) && searchIntervalMinutes > 0
      ? searchIntervalMinutes
      : DEFAULT_SEARCH_INTERVAL_MINUTES;
  const ageSeconds = now / 1000 - at;
  const age = formatRelative(new Date(at * 1000), new Date(now));
  return {
    at,
    stale: ageSeconds > interval * 60 * 2,
    text: t`Last successful search: ${age}`,
  };
}

/**
 * A route that was never set up is a step still to take, not a breakage: amber,
 * not red. Red stays for a route that was configured and stopped working.
 */
function setupTone(
  signal: HealthSignal,
  blockers: SearchBlocker[],
): HealthSignal {
  return blockers.length > 0 && signal.tone === "blocked"
    ? { ...signal, tone: "degraded" }
    : signal;
}

/**
 * With nothing to search, an idle search worker is not news, and "Search
 * running" reads as progress that cannot happen.
 */
function pausedSignal(blocker: SearchBlocker): HealthSignal {
  return {
    key: "workers",
    tone: "degraded",
    text: t`Search paused: ${ph({ reason: blocker.short })}`,
    fix: { label: blocker.fix.label.toLowerCase(), to: blocker.fix.to },
  };
}

/**
 * A route or indexer the acquisition health calls ready is only configured and
 * not blocked. Hold it to the last connection check before saying "ready": a
 * failed check turns the signal red with its reason, and a configured
 * connection that has not answered yet says so instead of claiming "ready".
 */
function checkedSignal(
  signal: HealthSignal,
  connections: ConnectionCheck[] | null | undefined,
  kind: "client" | "indexers",
): HealthSignal {
  if (connections == null || signal.tone !== "healthy") return signal;
  const verdict = connectionVerdict(connections, kind);
  const fix =
    kind === "client"
      ? { label: t`open download clients`, to: SETTINGS_CLIENTS }
      : { label: t`open search providers`, to: SETTINGS_SEARCH };
  if (verdict.state === "failed") {
    const { row } = verdict;
    const { label, result } = row;
    return {
      ...signal,
      tone:
        kind === "indexers" && (row.responding ?? 0) > 0
          ? "degraded"
          : "blocked",
      text: result
        ? t`${label} not answering — ${result}`
        : t`${label} not answering`,
      fix,
    };
  }
  if (verdict.state === "unchecked") {
    const firstLabel = verdict.rows[0].label;
    return {
      ...signal,
      tone: "degraded",
      text:
        kind === "client"
          ? t`${firstLabel} set up, not checked yet`
          : t`Indexers set up, not checked yet`,
    };
  }
  return signal;
}

function worstTone(tones: HealthTone[]): HealthTone {
  return tones.reduce<HealthTone>(
    (worst, tone) => (TONE_RANK[tone] > TONE_RANK[worst] ? tone : worst),
    "healthy",
  );
}

/**
 * Read the band. `health` is `null` when the endpoint could not be read — which
 * is `unknown`, and renders degraded, never healthy and never absent.
 */
export function healthBandView({
  health,
  connections,
  searchIntervalMinutes = DEFAULT_SEARCH_INTERVAL_MINUTES,
  now,
}: {
  health: AcquisitionHealthResponse | null;
  /** The last connection checks; leave out to judge by configuration alone. */
  connections?: ConnectionCheck[] | null;
  searchIntervalMinutes?: number;
  now: number;
}): HealthBandView {
  const lastSearch = lastSearchLine(health, searchIntervalMinutes, now);

  if (!health) {
    return {
      tone: "degraded",
      unknown: true,
      signals: [
        {
          key: "unknown",
          tone: "degraded",
          text: t`Cannot determine health`,
          fix: { label: t`open acquisition health`, to: SETTINGS_ACQUISITION },
        },
      ],
      lastSearch,
    };
  }

  const gate = gateSignal(health);
  const blockers = searchBlockers(health);
  const signals: HealthSignal[] = [
    // Every route reads "not ready" during this pause, whatever the client says.
    ...(isPausedAfterImport(health)
      ? []
      : [
          checkedSignal(
            setupTone(routeSignal(health), blockers),
            connections,
            "client",
          ),
        ]),
    ...importSignals(health),
    checkedSignal(indexerSignal(health), connections, "indexers"),
    ...torrentSearchSignals(health),
    blockers.length > 0 ? pausedSignal(blockers[0]) : workerSignal(health),
    ...(gate ? [gate] : []),
    ...librarySignals(health),
  ];

  return {
    tone: worstTone([
      ...signals.map((signal) => signal.tone),
      lastSearch.stale ? "degraded" : "healthy",
    ]),
    unknown: false,
    signals,
    lastSearch,
  };
}
