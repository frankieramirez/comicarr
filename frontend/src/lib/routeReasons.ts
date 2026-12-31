import { ph, t } from "@lingui/core/macro";

/** What stops every search, as `blocking_route_reason` in `comicarr/app/search/health.py` codes it. */
const ROUTE_REASON_COPY = (): Record<string, string> => ({
  no_viable_acquisition_route: t`No download route is configured yet. Enable a DDL, Usenet, or torrent route in Settings.`,
  route_health_unavailable: t`Route health could not be read. Check the server logs, then refresh this preview.`,
  disabled: t`Every download route is disabled. Enable one in Settings, along with at least one provider.`,
  provider_not_configured: t`No Usenet indexer is configured. Add and enable one in Search settings.`,
  provider_disabled: t`Usenet indexers are configured but disabled. Enable one in Search settings.`,
  downloader_disabled: t`The Usenet download client is disabled. Choose one in Download client settings.`,
  client_not_ready: t`The download client is missing its host or API key. Finish configuring it in Settings.`,
  path_not_ready: t`Comicarr cannot read the download folder, or none is set. Check it in Download client settings, along with any container mounts.`,
  providers_temporarily_blocked: t`Every provider is in a temporary backoff. This clears on its own — try again shortly.`,
  unsupported_restart_correlation: t`The selected download client cannot correlate downloads across a restart. Choose a client that can.`,
});

export function formatRouteReason(reason?: string | null): string {
  if (!reason) return t`No safe acquisition route is currently ready.`;
  return (
    ROUTE_REASON_COPY()[reason] ??
    t`Search is blocked: ${ph({ reason: reason.replace(/_/g, " ") })}.`
  );
}

/** A search error in words: the API answers a blocked search with one of the codes above. */
export function explainSearchError(message: string): string {
  return message in ROUTE_REASON_COPY() || /^[a-z]+(_[a-z]+)+$/.test(message)
    ? formatRouteReason(message)
    : message;
}
