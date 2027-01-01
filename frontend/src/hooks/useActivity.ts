import { useCallback } from "react";
import {
  skipToken,
  useInfiniteQuery,
  useIsMutating,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { ApiError, apiRequest, apiRequestWithTimeout } from "@/lib/api";
import {
  ACTIVITY_BAND_QUERY_KEY,
  ACTIVITY_IN_FLIGHT_QUERY_KEY,
  ACTIVITY_STATUS_QUERY_KEY,
  ACTIVITY_TIMELINE_QUERY_KEY,
} from "@/lib/activityKeys";
import type {
  BandAction,
  BandPage,
  TimelinePage,
} from "@/components/activity/timeline/types";
import type { PaginationMeta } from "@/types";

/** Permanent 30s poll for open timeline/band surfaces (Activity Center ADR §8). */
export const ACTIVITY_POLL_MS = 30_000;

/** Event page size for infinite timeline fetches (story page of 25 is client-side). */
export const TIMELINE_EVENT_PAGE_SIZE = 100;

/** Rows the server changes per resolve request (`BATCH_CAP` in comicarr/app/attention). */
export const BAND_BATCH_CAP = 25;

/** A connection that dies without an error must not keep a run open for good. */
const BAND_REQUEST_TIMEOUT_MS = 60_000;

const BAND_BATCH_MUTATION_KEY = ["activity-band-batch"] as const;
const BAND_BATCH_PROGRESS_QUERY_KEY = ["activity-band-batch-progress"] as const;

export type ActivityScope = {
  scope_type?: string | null;
  scope_id?: string | null;
};

/** Wire ids (#525). The URL segment is the same id with `_` swapped for `-`. */
export type BandResolutionAction = BandAction;

export interface BandBatchResultRow {
  release_key: string;
  ok: boolean;
  status?: string | null;
  error?: string | null;
  /** Why this row failed, as a stable code the UI translates (#1616). */
  problem?: string | null;
}

export interface BandBatchResult {
  success: boolean;
  partial: boolean;
  action: BandResolutionAction;
  requested: number;
  processed: number;
  succeeded: number;
  failed: number;
  capped: boolean;
  skipped_for_cap: number;
  cap: number;
  results: BandBatchResultRow[];
  error?: string;
}

export interface HistoryItem {
  IssueID: string;
  ComicName: string;
  Issue_Number: string;
  Size: number;
  DateAdded: string;
  Status: string;
  FolderName: string;
  ComicID: string;
  Provider: string;
}

interface HistoryResponse {
  history: HistoryItem[];
  pagination: PaginationMeta;
}

export interface QueueItem {
  ID: string;
  series: string;
  year: string;
  filename: string;
  size: string;
  issueid: string;
  comicid: string;
  link: string;
  status: string;
  remote_filesize: string;
  updated_date: string;
  site: string;
  submit_date: string;
}

interface QueueResponse {
  queue: QueueItem[];
  pagination: PaginationMeta;
}

export type InFlightRunItem = {
  kind: "run";
  item_id: number;
  run_id: string;
  state: string;
  label: string;
  entity_type: string;
  entity_id: string;
  comicid?: string | null;
  issueid?: string | null;
  command_kind: string;
  updated_at: string;
};

export type InFlightJournalItem = {
  kind: "journal";
  release_key: string;
  stage: string;
  label: string;
  issueid?: string | null;
  comicid?: string | null;
  provider?: string | null;
  updated_at: string;
  retry_postprocess?: boolean;
};

export type InFlightItem = InFlightRunItem | InFlightJournalItem;

export interface InFlightPage {
  results: InFlightItem[];
  total: number;
}

interface RequeueDownloadResult {
  success: boolean;
  error?: string;
}

interface ActivityQuery {
  limit: number;
  offset: number;
  q?: string;
  status?: string;
  sort: string;
  order: "asc" | "desc";
}

function activityUrl(path: string, query: ActivityQuery): string {
  const params = new URLSearchParams({
    limit: String(query.limit),
    offset: String(query.offset),
    sort: query.sort,
    order: query.order,
  });
  if (query.q?.trim()) params.set("q", query.q.trim());
  if (query.status?.trim()) params.set("status", query.status.trim());
  return `${path}?${params.toString()}`;
}

export function useDownloadHistory(query: ActivityQuery) {
  return useQuery<HistoryResponse>({
    queryKey: ["downloads", "history", query],
    queryFn: () =>
      apiRequest<HistoryResponse>(
        "GET",
        activityUrl("/api/downloads/history", query),
      ),
    staleTime: 30 * 1000, // 30 seconds
  });
}

/**
 * Derived in-flight rows — the same set GET /api/activity/status counts.
 * Do not reuse the DDL queue as the source of truth (#676).
 */
export function useInFlightItems() {
  return useQuery<InFlightPage>({
    queryKey: ACTIVITY_IN_FLIGHT_QUERY_KEY,
    queryFn: () => apiRequest<InFlightPage>("GET", "/api/activity/in-flight"),
    staleTime: ACTIVITY_POLL_MS,
    refetchInterval: ACTIVITY_POLL_MS,
  });
}

export type CancelInFlightInput =
  { kind: "run"; item_id: number } | { kind: "journal"; release_key: string };

export function useRetryPostProcess() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (release_key: string) =>
      apiRequest<{ success: boolean; action: string }>(
        "POST",
        "/api/downloads/retry-postprocess",
        { release_key },
      ),
    onSuccess: async () => {
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: ACTIVITY_IN_FLIGHT_QUERY_KEY,
        }),
        queryClient.invalidateQueries({ queryKey: ACTIVITY_STATUS_QUERY_KEY }),
      ]);
    },
  });
}

export function useCancelInFlight() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: CancelInFlightInput) =>
      apiRequest<{ ok: boolean; state: string }>(
        "POST",
        "/api/activity/in-flight/cancel",
        input,
      ),
    onSuccess: async () => {
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: ACTIVITY_IN_FLIGHT_QUERY_KEY,
        }),
        queryClient.invalidateQueries({ queryKey: ACTIVITY_STATUS_QUERY_KEY }),
        queryClient.invalidateQueries({
          queryKey: ACTIVITY_TIMELINE_QUERY_KEY,
        }),
        // A stopped download gives its issue back to the wanted list.
        queryClient.invalidateQueries({ queryKey: ["series"] }),
        queryClient.invalidateQueries({ queryKey: ["wanted"] }),
      ]);
    },
  });
}

export function useDownloadQueue(query: ActivityQuery) {
  return useQuery<QueueResponse>({
    queryKey: ["downloads", "queue", query],
    queryFn: () =>
      apiRequest<QueueResponse>(
        "GET",
        activityUrl("/api/downloads/queue", query),
      ),
    staleTime: 10 * 1000, // 10 seconds — queue data is transient
    refetchInterval: 15 * 1000, // Poll every 15 seconds
  });
}

/**
 * Requeue only a failed DDL queue item through the server's validated retry
 * endpoint. Other downloader states deliberately have no client-side retry.
 */
export function useRequeueDownload() {
  const queryClient = useQueryClient();
  return useMutation<RequeueDownloadResult, Error, string>({
    mutationFn: async (itemId) => {
      const result = await apiRequest<RequeueDownloadResult>(
        "POST",
        `/api/downloads/${encodeURIComponent(itemId)}/requeue`,
      );
      if (!result.success) {
        throw new Error(
          result.error || "Unable to requeue the direct download.",
        );
      }
      return result;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["downloads", "queue"] });
    },
  });
}

function scopeParams(scope?: ActivityScope): URLSearchParams {
  const params = new URLSearchParams();
  const type = scope?.scope_type?.trim();
  const id = scope?.scope_id?.trim();
  if (type && id) {
    params.set("scope_type", type);
    params.set("scope_id", id);
  }
  return params;
}

/**
 * Narrative timeline events (newest first). Pages *events* via infinite query;
 * story grouping of 25 is a client concern. Polls every 30s while mounted.
 */
export function useActivityTimeline(options: ActivityScope = {}) {
  const scope_type = options.scope_type?.trim() || undefined;
  const scope_id = options.scope_id?.trim() || undefined;
  const limit = TIMELINE_EVENT_PAGE_SIZE;

  return useInfiniteQuery({
    queryKey: [...ACTIVITY_TIMELINE_QUERY_KEY, { limit, scope_type, scope_id }],
    queryFn: ({ pageParam }) => {
      const params = scopeParams({ scope_type, scope_id });
      params.set("limit", String(limit));
      params.set("offset", String(pageParam));
      return apiRequest<TimelinePage>(
        "GET",
        `/api/activity/timeline?${params.toString()}`,
      );
    },
    initialPageParam: 0,
    getNextPageParam: (lastPage) =>
      lastPage.has_more ? lastPage.offset + lastPage.limit : undefined,
    staleTime: ACTIVITY_POLL_MS,
    refetchInterval: ACTIVITY_POLL_MS,
  });
}

/**
 * Needs-attention groups from pipeline_journal (derived, never narrative).
 * The server groups by `(comicid, base_reason)` — the client renders what it
 * is given and never re-derives group identity (#524). Polls every 30s. With
 * `select`, a screen that uses only a part renders again only when that part
 * changes.
 */
export function useActivityBand<T = BandPage>(
  scope: ActivityScope = {},
  select?: (band: BandPage) => T,
) {
  const scope_type = scope.scope_type?.trim() || undefined;
  const scope_id = scope.scope_id?.trim() || undefined;

  return useQuery<BandPage, Error, T>({
    select,
    queryKey: [...ACTIVITY_BAND_QUERY_KEY, { scope_type, scope_id }],
    queryFn: () => {
      const params = scopeParams({ scope_type, scope_id });
      const qs = params.toString();
      return apiRequest<BandPage>(
        "GET",
        qs ? `/api/attention?${qs}` : "/api/attention",
      );
    },
    staleTime: ACTIVITY_POLL_MS,
    refetchInterval: ACTIVITY_POLL_MS,
  });
}

/**
 * A batch in which no row could be resolved. The server answers 409 and still
 * sends one result per row; this carries them to the caller so it can say why
 * each row failed instead of only that all of them did (#1616).
 */
export class BandBatchError extends Error {
  result: BandBatchResult;

  constructor(message: string, result: BandBatchResult) {
    super(message);
    this.name = "BandBatchError";
    this.result = result;
  }
}

/**
 * A stop-wanting run that ended part way, with what it did until then. `left`
 * is an upper bound: the request that got no answer may have been applied.
 * `cause` is null when the user stopped it.
 */
export class BandBatchInterruptedError extends Error {
  result: BandBatchResult;
  left: number;
  cause: unknown;

  constructor(result: BandBatchResult, left: number, cause: unknown) {
    super(cause instanceof Error ? cause.message : "");
    this.name = "BandBatchInterruptedError";
    this.result = result;
    this.left = left;
    this.cause = cause;
  }
}

/** The per-row report inside a failed resolve response, when it has one. */
export function batchResultFromError(error: unknown): BandBatchResult | null {
  if (!(error instanceof ApiError)) return null;
  const body = error.body;
  if (!body || !Array.isArray(body.results)) return null;
  return body as unknown as BandBatchResult;
}

async function resolveBandRows(
  action: BandResolutionAction,
  releaseKeys: string[],
): Promise<BandBatchResult> {
  try {
    return await apiRequestWithTimeout<BandBatchResult>(
      "POST",
      "/api/attention/resolve",
      { action, release_keys: releaseKeys },
      BAND_REQUEST_TIMEOUT_MS,
    );
  } catch (error) {
    const result = batchResultFromError(error);
    if (result) throw new BandBatchError((error as Error).message, result);
    throw error;
  }
}

function addBatchResults(
  a: BandBatchResult,
  b: BandBatchResult,
): BandBatchResult {
  const succeeded = a.succeeded + b.succeeded;
  const failed = a.failed + b.failed;
  return {
    ...a,
    success: succeeded > 0,
    partial: succeeded > 0 && failed > 0,
    requested: a.requested + b.requested,
    processed: a.processed + b.processed,
    succeeded,
    failed,
    capped: a.capped || b.capped,
    skipped_for_cap: a.skipped_for_cap + b.skipped_for_cap,
    results: [...a.results, ...b.results],
  };
}

/** Stop wanting any number of rows, one request of the server's cap after another. */
async function stopWantingRows(
  releaseKeys: string[],
  onProgress: (done: number) => void,
  isStopped: () => boolean,
): Promise<BandBatchResult> {
  let total: BandBatchResult | null = null;
  let refusal: BandBatchError | null = null;
  for (let done = 0; done < releaseKeys.length; done += BAND_BATCH_CAP) {
    if (total !== null && isStopped())
      throw new BandBatchInterruptedError(
        total,
        releaseKeys.length - done,
        null,
      );
    let next: BandBatchResult;
    try {
      next = await resolveBandRows(
        "stop_wanting",
        releaseKeys.slice(done, done + BAND_BATCH_CAP),
      );
    } catch (error) {
      // Rows someone else resolved meanwhile are refused; the others go on.
      if (error instanceof BandBatchError) {
        refusal = error;
        next = error.result;
      } else if (total === null) throw error;
      else
        throw new BandBatchInterruptedError(
          total,
          releaseKeys.length - done,
          error,
        );
    }
    total = total === null ? next : addBatchResults(total, next);
    onProgress(Math.min(done + BAND_BATCH_CAP, releaseKeys.length));
  }
  if (total === null) throw new Error("no release_keys supplied");
  if (refusal && total.succeeded === 0)
    throw new BandBatchError(refusal.message, total);
  return total;
}

/**
 * Fan one action out over many release keys (#525).
 *
 * A partial result is *not* an error: the server resolves what it can and
 * reports the rest per row, so this resolves with the multi-status body and
 * lets the caller phrase "Retried 13 of 16". Only a malformed request, a
 * wholly failed batch or an interrupted run rejects.
 *
 * The cap keeps one click from starting many searches or imports. Stop wanting
 * starts none, so it alone goes on until every row is done. The run belongs to
 * the mutation, not to the page that started it.
 */
export function useBandBatchResolution() {
  const queryClient = useQueryClient();
  return useMutation<
    BandBatchResult,
    Error,
    { releaseKeys: string[]; action: BandResolutionAction }
  >({
    mutationKey: BAND_BATCH_MUTATION_KEY,
    mutationFn: async ({ releaseKeys, action }) => {
      if (action !== "stop_wanting" || releaseKeys.length <= BAND_BATCH_CAP)
        return resolveBandRows(action, releaseKeys);
      const report = (progress: BandBatchProgress | null) =>
        queryClient.setQueryData(BAND_BATCH_PROGRESS_QUERY_KEY, progress);
      const total = releaseKeys.length;
      const progress = () =>
        queryClient.getQueryData<BandBatchProgress | null>(
          BAND_BATCH_PROGRESS_QUERY_KEY,
        );
      const isStopped = () => progress()?.stopping === true;
      report({ done: 0, total, stopping: false });
      try {
        return await stopWantingRows(
          releaseKeys,
          (done) => report({ done, total, stopping: isStopped() }),
          isStopped,
        );
      } finally {
        report(null);
      }
    },
    // Also after a failure: rows done before it, or by someone else, are gone.
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: ACTIVITY_BAND_QUERY_KEY });
      void queryClient.invalidateQueries({
        queryKey: ACTIVITY_TIMELINE_QUERY_KEY,
      });
      void queryClient.invalidateQueries({
        queryKey: ACTIVITY_STATUS_QUERY_KEY,
      });
    },
  });
}

export interface BandBatchProgress {
  done: number;
  total: number;
  /** The user asked to stop. The request on its way is still finished. */
  stopping: boolean;
}

/**
 * The batch in flight anywhere in the app, so a page opened during a long run
 * shows it and cannot start a second one.
 */
export function useBandBatchRun() {
  const queryClient = useQueryClient();
  const busy = useIsMutating({ mutationKey: BAND_BATCH_MUTATION_KEY }) > 0;
  const { data } = useQuery<BandBatchProgress | null>({
    queryKey: BAND_BATCH_PROGRESS_QUERY_KEY,
    queryFn: skipToken,
  });
  /** The same answer without waiting for a render, for a quick second click. */
  const isRunning = useCallback(
    () => queryClient.isMutating({ mutationKey: BAND_BATCH_MUTATION_KEY }) > 0,
    [queryClient],
  );
  const stop = useCallback(
    () =>
      queryClient.setQueryData<BandBatchProgress | null>(
        BAND_BATCH_PROGRESS_QUERY_KEY,
        (progress) => progress && { ...progress, stopping: true },
      ),
    [queryClient],
  );
  return { busy, isRunning, stop, progress: busy ? (data ?? null) : null };
}
