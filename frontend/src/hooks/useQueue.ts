import { plural, t } from "@lingui/core/macro";
import {
  replaceEqualDeep,
  useQuery,
  useMutation,
  useQueryClient,
  type UseQueryResult,
  type UseMutationResult,
} from "@tanstack/react-query";
import { ApiError, apiGetWithTimeout, apiRequest } from "@/lib/api";
import { todayParam } from "@/lib/releaseWeek";
import type {
  ForceSearchResult,
  WantedIssue,
  UpcomingIssue,
  PaginationMeta,
  SearchMissingResult,
  WantedBucket,
  WantedSeriesResponse,
} from "@/types";

interface WantedResponse {
  issues: WantedIssue[];
  pagination: PaginationMeta;
}

interface WantedSearchPreview {
  preview_token: string;
  fingerprint: string;
}

/**
 * Outcome of a bulk issue mutation. The requests run sequentially, so a failure
 * partway through leaves earlier issues already applied -- callers need to know
 * which ids landed rather than treating the whole batch as failed.
 */
export interface BulkIssueResult {
  succeeded: string[];
  failed: { id: string; error: string }[];
}

/** What a bulk issue mutation did; picks the sentences that report it. */
export type BulkIssueAction =
  | "queue"
  | "skip"
  | "mark-wanted"
  | "mark-skipped"
  | "mark-ignored"
  | "mark-archived";

/** "2 issues skipped": every issue in the batch landed. */
function bulkDone(action: BulkIssueAction, n: number): string {
  switch (action) {
    case "queue":
      return plural(n, { one: "# issue queued", other: "# issues queued" });
    case "skip":
      return plural(n, { one: "# issue skipped", other: "# issues skipped" });
    case "mark-wanted":
      return plural(n, {
        one: "# issue marked wanted",
        other: "# issues marked wanted",
      });
    case "mark-skipped":
      return plural(n, {
        one: "# issue marked skipped",
        other: "# issues marked skipped",
      });
    case "mark-ignored":
      return plural(n, {
        one: "# issue marked ignored",
        other: "# issues marked ignored",
      });
    case "mark-archived":
      return plural(n, {
        one: "# issue marked archived",
        other: "# issues marked archived",
      });
  }
}

/** "2 of 3 issues skipped": the part of the batch that landed. */
function bulkPartial(action: BulkIssueAction, done: number, total: number) {
  switch (action) {
    case "queue":
      return t`${done} of ${total} issues queued`;
    case "skip":
      return t`${done} of ${total} issues skipped`;
    case "mark-wanted":
      return t`${done} of ${total} issues marked wanted`;
    case "mark-skipped":
      return t`${done} of ${total} issues marked skipped`;
    case "mark-ignored":
      return t`${done} of ${total} issues marked ignored`;
    case "mark-archived":
      return t`${done} of ${total} issues marked archived`;
  }
}

function bulkFailed(action: BulkIssueAction, error: string): string {
  switch (action) {
    case "queue":
      return t`Failed to queue issues: ${error}`;
    case "skip":
      return t`Failed to skip issues: ${error}`;
    default:
      return t`Failed to update issues: ${error}`;
  }
}

/**
 * Turns a bulk outcome into what the page should show and keep selected, so
 * both queue pages report partial failures the same way: the ids that failed
 * stay selected and a retry does not repeat the requests that already landed.
 */
export function describeBulkResult(
  { succeeded, failed }: BulkIssueResult,
  action: BulkIssueAction,
): { type: "success" | "info" | "error"; message: string; keep: string[] } {
  if (failed.length === 0) {
    return {
      type: "success",
      message: bulkDone(action, succeeded.length),
      keep: [],
    };
  }
  const error = failed[0].error;
  let message = bulkFailed(action, error);
  if (succeeded.length > 0) {
    const landed = bulkPartial(
      action,
      succeeded.length,
      succeeded.length + failed.length,
    );
    message = plural(failed.length, {
      one: `${landed} — # failed: ${error}`,
      other: `${landed} — # failed: ${error}`,
    });
  }
  return {
    type: succeeded.length > 0 ? "info" : "error",
    message,
    keep: failed.map(({ id }) => id),
  };
}

/**
 * The rows of a selection that Want goes to. An issue you have and set to
 * Wanted is downloaded again, so it is left out next to one that is missing.
 * A selection of nothing but issues you have asks for just that, and gets it.
 */
export function rowsToWant<T>(rows: T[], isOwned: (row: T) => boolean): T[] {
  const missing = rows.filter((row) => !isOwned(row));
  return missing.length > 0 ? missing : rows;
}

/** The toast for a bulk outcome that left `owned` issues out of a Want. */
export function bulkToast(
  {
    type,
    message,
  }: Pick<ReturnType<typeof describeBulkResult>, "type" | "message">,
  owned: number,
) {
  if (owned === 0) return { type, message };
  return {
    type,
    title: message,
    description: plural(owned, {
      one: "# issue you already have was left as it is",
      other: "# issues you already have were left as they are",
    }),
  };
}

export async function applySequentially(
  issueIds: string[],
  action: (id: string) => Promise<unknown>,
): Promise<BulkIssueResult> {
  const result: BulkIssueResult = { succeeded: [], failed: [] };
  for (const id of issueIds) {
    try {
      await action(id);
      result.succeeded.push(id);
    } catch (err) {
      result.failed.push({
        id,
        error: err instanceof Error ? err.message : t`Unknown error`,
      });
    }
  }
  return result;
}

const PROGRESS_POLL_MS = 15_000;
const FIRST_PROGRESS_MS = 2_000;

/**
 * While something of the week is downloading, read the week again so that the
 * percentage moves. The server asks the download client in the background, so
 * the first answer has no percentage yet and the second look comes soon.
 */
export function progressInterval({
  data,
  dataUpdateCount,
}: {
  data?: UpcomingIssue[];
  dataUpdateCount: number;
}): number | false {
  const running = (data ?? []).filter(
    ({ download }) => download?.phase === "downloading",
  );
  if (running.length === 0) return false;
  const unknown = running.every(({ download }) => download?.percent == null);
  return unknown && dataUpdateCount < 2 ? FIRST_PROGRESS_MS : PROGRESS_POLL_MS;
}

/**
 * A list as it was read again, with every row that says the same kept as the
 * same object. React Query alone compares row by place, so one row that leaves
 * would make all rows below it new, and a table would render each of them.
 */
function keepRows<T extends { IssueID: string }>(
  before: T[] | undefined,
  after: T[],
): T[] {
  const known = new Map(before?.map((row) => [row.IssueID, row]));
  const rows = after.map((row): T =>
    replaceEqualDeep(known.get(row.IssueID), row),
  );
  return before?.length === rows.length &&
    rows.every((row, index) => row === before[index])
    ? before
    : rows;
}

export function useUpcoming(
  includeDownloaded = false,
  week: { week: string; year: string } | null = null,
): UseQueryResult<UpcomingIssue[]> {
  const params = new URLSearchParams();
  if (includeDownloaded) params.set("include_downloaded_issues", "true");
  if (week) {
    params.set("week", week.week);
    params.set("year", week.year);
  }
  const query = params.toString();
  return useQuery({
    queryKey: [
      "upcoming",
      includeDownloaded,
      week?.year ?? "current",
      week?.week ?? "current",
    ],
    queryFn: ({ signal }) =>
      apiGetWithTimeout<UpcomingIssue[]>(
        `/api/upcoming?${query ? `${query}&` : ""}${todayParam()}`,
        30_000,
        signal,
      ),
    structuralSharing: (before, after) =>
      keepRows(before as UpcomingIssue[] | undefined, after as UpcomingIssue[]),
    staleTime: 2 * 60 * 1000, // 2 minutes (more frequent than series)
    refetchInterval: ({ state }) => progressInterval(state),
  });
}

export function useWanted(
  limit = 50,
  offset = 0,
  q = "",
  options: { comicId?: string; enabled?: boolean } = {},
): UseQueryResult<WantedResponse> {
  const params = new URLSearchParams({
    limit: String(limit),
    offset: String(offset),
  });
  const search = q.trim();
  if (search) params.set("q", search);
  if (options.comicId) params.set("comic_id", options.comicId);
  return useQuery({
    queryKey: ["wanted", limit, offset, search, options.comicId ?? null],
    queryFn: () =>
      apiRequest<WantedResponse>("GET", `/api/wanted?${params.toString()}`),
    structuralSharing: (before, after) => {
      const page = after as WantedResponse;
      const old = before as WantedResponse | undefined;
      return { ...page, issues: keepRows(old?.issues, page.issues) };
    },
    staleTime: 2 * 60 * 1000,
    enabled: options.enabled ?? true,
  });
}

export interface WantedSeriesParams {
  limit: number;
  offset: number;
  q: string;
  state: "all" | WantedBucket;
  kind: "all" | "comic" | "manga";
  sort: "problems" | "missing" | "name";
}

/** Wanted folded by series (v2 Wanted page's default view). */
export function useWantedSeries(
  params: WantedSeriesParams,
  enabled = true,
): UseQueryResult<WantedSeriesResponse> {
  const search = new URLSearchParams({
    limit: String(params.limit),
    offset: String(params.offset),
    state: params.state,
    kind: params.kind,
    sort: params.sort,
  });
  const q = params.q.trim();
  if (q) search.set("q", q);
  return useQuery({
    // Shares the "wanted" prefix so search and skip invalidate it too.
    queryKey: ["wanted", "series", { ...params, q }],
    queryFn: () =>
      apiRequest<WantedSeriesResponse>(
        "GET",
        `/api/wanted/series?${search.toString()}`,
      ),
    staleTime: 2 * 60 * 1000,
    enabled,
  });
}

export function useForceSearch(): UseMutationResult<
  ForceSearchResult,
  Error,
  void
> {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () =>
      apiRequest<ForceSearchResult>("POST", "/api/search/force"),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["wanted"] });
      queryClient.invalidateQueries({ queryKey: ["upcoming"] });
    },
  });
}

export function useSearchWantedIssue(): UseMutationResult<
  SearchMissingResult,
  Error,
  string
> {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (issueId) => {
      const preview = await apiRequest<WantedSearchPreview>(
        "GET",
        `/api/series/issues/${issueId}/search-preview`,
      ).catch((err: unknown) => {
        if (err instanceof ApiError && err.body?.status === "series_paused") {
          throw new Error(
            t`This series is paused. Resume it to search for this issue.`,
          );
        }
        throw err;
      });
      return apiRequest<SearchMissingResult>(
        "POST",
        `/api/series/issues/${issueId}/search`,
        {
          preview_token: preview.preview_token,
          fingerprint: preview.fingerprint,
        },
      );
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["wanted"] });
      queryClient.invalidateQueries({ queryKey: ["upcoming"] });
    },
  });
}

export function useBulkQueueIssues(): UseMutationResult<
  BulkIssueResult,
  Error,
  string[]
> {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (issueIds: string[]) =>
      applySequentially(issueIds, (id) =>
        apiRequest("PUT", `/api/series/issues/${id}/queue`),
      ),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["wanted"] });
      queryClient.invalidateQueries({ queryKey: ["upcoming"] });
      queryClient.invalidateQueries({ queryKey: ["dashboard", "upcoming"] });
      queryClient.invalidateQueries({ queryKey: ["series"] });
    },
  });
}
