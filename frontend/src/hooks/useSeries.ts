import {
  useIsMutating,
  useQuery,
  useMutation,
  useMutationState,
  useQueryClient,
  type QueryClient,
  type UseQueryResult,
  type UseMutationResult,
} from "@tanstack/react-query";
import {
  apiRequest,
  checkHealth,
  errorText,
  isUnreachableError,
} from "@/lib/api";
import { forgetSeriesAdds, getLastAttempt } from "@/lib/seriesAdds";
import type { BulkIssueResult } from "@/hooks/useQueue";
import type {
  Comic,
  SeriesKind,
  ProviderOverride,
  SearchMissingConfirmationInput,
  SearchMissingPreview,
  SearchMissingResult,
  SearchRunCompletionState,
  SearchRunResult,
  SearchRunRetryResult,
  SeriesDetail,
  SettableIssueStatus,
} from "@/types";

const SEARCH_RUN_POLL_MS = 2_000;
const TERMINAL_SEARCH_RUN_STATES = new Set<SearchRunCompletionState>([
  "completed",
  "partial",
  "blocked",
  "failed",
]);

function invalidateSeriesAcquisitionQueries(
  queryClient: QueryClient,
  comicId: string,
) {
  queryClient.invalidateQueries({ queryKey: ["series"] });
  queryClient.invalidateQueries({ queryKey: ["series", comicId] });
  queryClient.invalidateQueries({ queryKey: ["wanted"] });
}

/** A series that is gone, paused or active again changes every list and count. */
function invalidateSeriesLists(queryClient: QueryClient) {
  for (const root of ["series", "wanted", "upcoming", "dashboard"]) {
    queryClient.invalidateQueries({ queryKey: [root] });
  }
}

const ISSUE_STATUS_KEYS = [
  ["issue-detail"],
  ["wanted"],
  ["upcoming"],
  ["dashboard", "upcoming"],
  ["series"],
];

/**
 * A save without an answer may have arrived all the same, so read the status
 * again. While Comicarr is away the pages keep what they show, and read it the
 * next time they open.
 */
async function rereadAfterLostAnswer(queryClient: QueryClient, error: Error) {
  if (!isUnreachableError(error)) return;
  const refetchType = (await checkHealth()) ? "active" : "none";
  for (const queryKey of ISSUE_STATUS_KEYS) {
    queryClient.invalidateQueries({ queryKey, refetchType });
  }
}

/**
 * Fetch all series from the library
 */
export function useSeries(): UseQueryResult<Comic[]> {
  return useQuery({
    queryKey: ["series"],
    queryFn: () => apiRequest<Comic[]>("GET", "/api/series"),
    staleTime: 5 * 60 * 1000, // 5 minutes
    // Few pages read it, and returning to one must not wait for it again.
    gcTime: Infinity,
  });
}

export type SeriesName = Pick<
  Comic,
  "ComicID" | "ComicName" | "Have" | "Total"
>;

/**
 * Every series as name and counts, a small part of the library list. A library
 * list already in the cache is shown until the names arrive.
 */
export function useSeriesNames(enabled: boolean): UseQueryResult<SeriesName[]> {
  const queryClient = useQueryClient();
  return useQuery({
    queryKey: ["series", "names"],
    queryFn: () => apiRequest<SeriesName[]>("GET", "/api/series/names"),
    staleTime: 5 * 60 * 1000,
    gcTime: Infinity,
    enabled,
    placeholderData: () => queryClient.getQueryData<Comic[]>(["series"]),
  });
}

/**
 * Fetch a single series with its issues
 */
export function useSeriesDetail(
  comicId: string | undefined,
): UseQueryResult<SeriesDetail> {
  return useQuery({
    queryKey: ["series", comicId],
    // A dead network share never answers. Without the signal, each series left
    // behind keeps one of the browser's few connections.
    queryFn: ({ signal }) =>
      apiRequest<SeriesDetail>(
        "GET",
        `/api/series/${comicId}`,
        undefined,
        signal,
      ),
    enabled: !!comicId,
  });
}

/**
 * Prepare a one-shot, session-bound preview. It is disabled until the UI opens
 * the confirmation flow, so viewing a series never mints disposable tokens.
 */
export function useSearchMissingPreview(
  comicId: string | undefined,
): UseQueryResult<SearchMissingPreview> {
  return useQuery({
    queryKey: ["series", comicId, "search-missing-preview"],
    queryFn: () =>
      apiRequest<SearchMissingPreview>(
        "GET",
        `/api/series/${comicId}/search-missing/preview`,
      ),
    enabled: false,
    staleTime: Infinity,
  });
}

/** Confirm a preview exactly once and let the durable run own subsequent work. */
export function useConfirmSearchMissing(): UseMutationResult<
  SearchMissingResult,
  Error,
  SearchMissingConfirmationInput
> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ comicId, previewToken, fingerprint }) =>
      apiRequest<SearchMissingResult>(
        "POST",
        `/api/series/${comicId}/search-missing`,
        {
          confirm: true,
          preview_token: previewToken,
          fingerprint,
        },
      ),
    onSuccess: (_, { comicId }) => {
      invalidateSeriesAcquisitionQueries(queryClient, comicId);
    },
  });
}

/** Poll a durable series search until the server reports a terminal outcome. */
export function useSearchRun(
  runId: string | null | undefined,
): UseQueryResult<SearchRunResult> {
  return useQuery({
    queryKey: ["search-run", runId],
    queryFn: () =>
      apiRequest<SearchRunResult>("GET", `/api/search/runs/${runId}`),
    enabled: Boolean(runId),
    refetchInterval: (query) => {
      const completionState = query.state.data?.run.completion_state;
      return completionState && TERMINAL_SEARCH_RUN_STATES.has(completionState)
        ? false
        : SEARCH_RUN_POLL_MS;
    },
  });
}

/** Retry only durable search items that missed their queue handoff. */
export function useRetrySearchRun(): UseMutationResult<
  SearchRunRetryResult,
  Error,
  string
> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (runId: string) =>
      apiRequest<SearchRunRetryResult>(
        "POST",
        `/api/search/runs/${runId}/retry`,
      ),
    onSuccess: (_, runId) => {
      queryClient.invalidateQueries({ queryKey: ["search-run", runId] });
      queryClient.invalidateQueries({ queryKey: ["series"] });
      queryClient.invalidateQueries({ queryKey: ["wanted"] });
    },
  });
}

export function usePauseSeries(): UseMutationResult<unknown, Error, string> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (comicId: string) =>
      apiRequest("PUT", `/api/series/${comicId}/pause`),
    onSuccess: () => invalidateSeriesLists(queryClient),
  });
}

export function useResumeSeries(): UseMutationResult<unknown, Error, string> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (comicId: string) =>
      apiRequest("PUT", `/api/series/${comicId}/resume`),
    onSuccess: () => invalidateSeriesLists(queryClient),
  });
}

export interface SeriesSearchSettingsInput {
  comicId: string;
  allowPacks?: boolean;
  ignoreType?: boolean;
  bareNumberMode?: "auto" | "volumes" | "chapters";
  monitorMode?: "blended" | "volumes" | "chapters";
}

export interface SeriesContentKindInput {
  comicId: string;
  contentType: SeriesKind;
}

export interface SeriesContentKindResult {
  success: boolean;
  content_type: SeriesKind;
  location_repointed?: boolean;
  comic_location?: string;
  previous_location?: string;
}

export function useUpdateSeriesContentKind(): UseMutationResult<
  SeriesContentKindResult,
  Error,
  SeriesContentKindInput
> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ comicId, contentType }) =>
      apiRequest<SeriesContentKindResult>(
        "PATCH",
        `/api/series/${comicId}/content-kind`,
        { content_type: contentType },
      ),
    onSuccess: (_, { comicId }) => {
      queryClient.invalidateQueries({ queryKey: ["series"] });
      queryClient.invalidateQueries({ queryKey: ["series", comicId] });
    },
  });
}

export interface SeriesLocationInput {
  comicId: string;
  /** A server path, or null to return to the automatic folder. */
  folder: string | null;
  moveFiles: boolean;
}

export interface SeriesLocationResult {
  success: boolean;
  comic_location: string;
  previous_location?: string | null;
  override: boolean;
  files_moved: number;
  files_left: number;
  retained_locations: string[];
  error?: string;
}

export function useUpdateSeriesLocation(): UseMutationResult<
  SeriesLocationResult,
  Error,
  SeriesLocationInput
> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ comicId, folder, moveFiles }) =>
      apiRequest<SeriesLocationResult>(
        "PATCH",
        `/api/series/${comicId}/location`,
        { folder, move_files: moveFiles },
      ),
    onSettled: (_, __, { comicId }) => {
      queryClient.invalidateQueries({ queryKey: ["series"] });
      queryClient.invalidateQueries({ queryKey: ["series", comicId] });
    },
  });
}

export interface SeriesProviderOverrideInput {
  comicId: string;
  /** Two empty lists return the series to the global order. */
  order: string[];
  exclude: string[];
}

export function useUpdateSeriesProviderOverride(): UseMutationResult<
  { success: boolean; provider_override: ProviderOverride | null },
  Error,
  SeriesProviderOverrideInput
> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ comicId, order, exclude }) =>
      apiRequest("PATCH", `/api/series/${comicId}/search-providers`, {
        order,
        exclude,
      }),
    onSuccess: (_, { comicId }) => {
      queryClient.invalidateQueries({ queryKey: ["series", comicId] });
    },
  });
}

/** Set the chapter a manga volume ends at; null goes back to MangaDex or the estimate. */
export function useSetMangaVolumeEnd(): UseMutationResult<
  unknown,
  Error,
  { comicId: string; volume: string; lastChapter: string | null }
> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ comicId, volume, lastChapter }) =>
      apiRequest(
        "PATCH",
        `/api/series/${comicId}/volumes/${encodeURIComponent(volume)}`,
        { last_chapter: lastChapter },
      ),
    onSuccess: (_, { comicId }) => {
      queryClient.invalidateQueries({ queryKey: ["series", comicId] });
    },
  });
}

/** Search for a manga volume again after Stop wanting. */
export function useWantMangaVolume(): UseMutationResult<
  unknown,
  Error,
  { comicId: string; volume: string }
> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ comicId, volume }) =>
      apiRequest(
        "PATCH",
        `/api/series/${comicId}/volumes/${encodeURIComponent(volume)}`,
        { wanted: true },
      ),
    onSuccess: (_, { comicId }) => {
      queryClient.invalidateQueries({ queryKey: ["series", comicId] });
    },
  });
}

export function useUpdateSeriesSearchSettings(): UseMutationResult<
  unknown,
  Error,
  SeriesSearchSettingsInput
> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({
      comicId,
      allowPacks,
      ignoreType,
      bareNumberMode,
      monitorMode,
    }) =>
      apiRequest("PATCH", `/api/series/${comicId}/search-settings`, {
        ...(allowPacks !== undefined && { allow_packs: allowPacks }),
        ...(ignoreType !== undefined && { ignore_type: ignoreType }),
        ...(bareNumberMode !== undefined && {
          bare_number_mode: bareNumberMode,
        }),
        ...(monitorMode !== undefined && { monitor_mode: monitorMode }),
      }),
    onSuccess: (_, { comicId }) => {
      queryClient.invalidateQueries({ queryKey: ["series"] });
      queryClient.invalidateQueries({ queryKey: ["series", comicId] });
    },
  });
}

export function useRefreshSeries(): UseMutationResult<unknown, Error, string> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (comicId: string) =>
      apiRequest("POST", `/api/series/${comicId}/refresh`),
    onSuccess: (_, comicId) => {
      queryClient.invalidateQueries({ queryKey: ["series"] });
      queryClient.invalidateQueries({ queryKey: ["series", comicId] });
    },
  });
}

export function useDeleteSeries(): UseMutationResult<unknown, Error, string> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (comicId: string) =>
      apiRequest("DELETE", `/api/series/${comicId}`),
    onMutate: getLastAttempt,
    onSuccess: (_, comicId, lastAttempt) => {
      forgetSeriesAdds([comicId], lastAttempt);
      invalidateSeriesLists(queryClient);
    },
  });
}

interface BulkDeleteResult {
  deleted: number;
  total: number;
  results: { id: string; success: boolean }[];
}

export function useBulkDeleteSeries(): UseMutationResult<
  BulkDeleteResult,
  Error,
  string[]
> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (ids: string[]) =>
      apiRequest<BulkDeleteResult>("POST", "/api/series/bulk-delete", { ids }),
    onMutate: getLastAttempt,
    onSuccess: ({ results }, _, lastAttempt) => {
      forgetSeriesAdds(
        results.filter((r) => r.success).map((r) => r.id),
        lastAttempt,
      );
      invalidateSeriesLists(queryClient);
    },
  });
}

export function useBulkPauseSeries(): UseMutationResult<
  unknown,
  Error,
  string[]
> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (ids: string[]) =>
      apiRequest("POST", "/api/series/bulk-pause", { ids }),
    onSuccess: () => invalidateSeriesLists(queryClient),
  });
}

export function useBulkResumeSeries(): UseMutationResult<
  unknown,
  Error,
  string[]
> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (ids: string[]) =>
      apiRequest("POST", "/api/series/bulk-resume", { ids }),
    onSuccess: () => invalidateSeriesLists(queryClient),
  });
}

const QUEUE_ISSUE = ["queue-issue"];

/**
 * Queue an issue (mark as wanted)
 */
export function useQueueIssue(): UseMutationResult<unknown, Error, string> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationKey: QUEUE_ISSUE,
    mutationFn: (issueId: string) =>
      apiRequest("PUT", `/api/series/issues/${issueId}/queue`),
    onError: (error) => void rereadAfterLostAnswer(queryClient, error),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["series"] });
      queryClient.invalidateQueries({ queryKey: ["wanted"] });
      queryClient.invalidateQueries({ queryKey: ["upcoming"] });
      queryClient.invalidateQueries({ queryKey: ["dashboard", "upcoming"] });
    },
  });
}

/**
 * True while Want or Skip is being saved for this one issue.
 */
export function useIsIssueSaving(issueId: string): boolean {
  return (
    useIsMutating({
      mutationKey: QUEUE_ISSUE,
      predicate: ({ state }) => state.variables === issueId,
    }) > 0
  );
}

/**
 * Unqueue an issue (mark as skipped)
 */
export function useUnqueueIssue(): UseMutationResult<unknown, Error, string> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationKey: QUEUE_ISSUE,
    mutationFn: (issueId: string) =>
      apiRequest("PUT", `/api/series/issues/${issueId}/unqueue`),
    onError: (error) => void rereadAfterLostAnswer(queryClient, error),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["series"] });
      queryClient.invalidateQueries({ queryKey: ["wanted"] });
      queryClient.invalidateQueries({ queryKey: ["upcoming"] });
      queryClient.invalidateQueries({ queryKey: ["dashboard", "upcoming"] });
    },
  });
}

export interface IssueStatusTarget {
  issueId: string;
  /** Omit to let the backend resolve the row across issues and annuals. */
  annual?: boolean;
}

function issueStatusBody(
  annual: boolean | undefined,
  status: SettableIssueStatus,
) {
  return {
    status,
    ...(annual === undefined
      ? {}
      : { entity_type: annual ? "annual" : "issue" }),
  };
}

type SetIssueStatusInput = IssueStatusTarget & { status: SettableIssueStatus };

const SET_ISSUE_STATUS = ["set-issue-status"];

/**
 * Set one issue or annual's status (Wanted / Skipped / Ignored / Archived)
 * without triggering a search. A change is pending until the open series shows
 * the saved answer.
 */
export function useSetIssueStatus(): UseMutationResult<
  unknown,
  Error,
  SetIssueStatusInput
> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationKey: SET_ISSUE_STATUS,
    mutationFn: ({ status, ...target }) =>
      apiRequest(
        "PUT",
        `/api/series/issues/${target.issueId}/status`,
        issueStatusBody(target.annual, status),
      ),
    onError: (error) => void rereadAfterLostAnswer(queryClient, error),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["issue-detail"] });
      queryClient.invalidateQueries({ queryKey: ["wanted"] });
      queryClient.invalidateQueries({ queryKey: ["upcoming"] });
      queryClient.invalidateQueries({ queryKey: ["dashboard", "upcoming"] });
      return queryClient.invalidateQueries({ queryKey: ["series"] });
    },
  });
}

/** The status changes still being saved, oldest first. */
export function usePendingIssueStatuses(): (SetIssueStatusInput | undefined)[] {
  return useMutationState({
    filters: { mutationKey: SET_ISSUE_STATUS, status: "pending" },
    select: (mutation) =>
      mutation.state.variables as SetIssueStatusInput | undefined,
  });
}

/** Most ids one bulk request may hold: MAX_BULK_IDS in the series router. */
const BULK_STATUS_IDS = 100;

interface BulkIssueStatusResponse {
  results: { id: string; success: boolean; error?: string }[];
}

/** One bulk request. When it fails, every id in it is reported as failed. */
async function setStatusBatch(
  ids: string[],
  annual: boolean | undefined,
  status: SettableIssueStatus,
): Promise<BulkIssueStatusResponse["results"]> {
  try {
    const { results } = await apiRequest<BulkIssueStatusResponse>(
      "POST",
      "/api/series/issues/bulk-status",
      { ids, ...issueStatusBody(annual, status) },
      AbortSignal.timeout(30_000),
    );
    return results;
  } catch (err) {
    return ids.map((id) => ({ id, success: false, error: errorText(err) }));
  }
}

/**
 * Set the same status on a batch of issues/annuals. A failed request does not
 * stop the ones after it, so partial failures report and keep their ids.
 */
export function useBulkSetIssueStatus(): UseMutationResult<
  BulkIssueResult,
  Error,
  { targets: IssueStatusTarget[]; status: SettableIssueStatus }
> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: async ({ targets, status }) => {
      const result: BulkIssueResult = { succeeded: [], failed: [] };
      for (const annual of [false, true, undefined]) {
        const ids = [
          ...new Set(
            targets.filter((t) => t.annual === annual).map((t) => t.issueId),
          ),
        ];
        for (let i = 0; i < ids.length; i += BULK_STATUS_IDS) {
          const batch = ids.slice(i, i + BULK_STATUS_IDS);
          for (const row of await setStatusBatch(batch, annual, status)) {
            const id = `${annual ? "annual" : "issue"}:${row.id}`;
            if (row.success) result.succeeded.push(id);
            else result.failed.push({ id, error: row.error ?? "" });
          }
        }
      }
      return result;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["series"] });
      queryClient.invalidateQueries({ queryKey: ["issue-detail"] });
      queryClient.invalidateQueries({ queryKey: ["wanted"] });
      queryClient.invalidateQueries({ queryKey: ["upcoming"] });
      queryClient.invalidateQueries({ queryKey: ["dashboard", "upcoming"] });
    },
  });
}
