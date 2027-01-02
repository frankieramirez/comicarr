import { ph, t } from "@lingui/core/macro";
import { FILTER_CHIP } from "@/lib/segmented";
import { errorText } from "@/lib/api";
import { nameSearch } from "@/lib/nameSearch";
import { Trans } from "@lingui/react/macro";
import {
  startTransition,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { RefreshCw, Search } from "lucide-react";
import {
  useForceSearch,
  useBulkQueueIssues,
  bulkToast,
  describeBulkResult,
  rowsToWant,
  type BulkIssueResult,
} from "@/hooks/useQueue";
import { useBulkSetIssueStatus, useRetrySearchRun } from "@/hooks/useSeries";
import { useConfirm } from "@/components/ui/confirm-dialog";
import { Button } from "@/components/ui/button";
import FilterField from "@/components/ui/FilterField";
import WeekStrip from "@/components/releases/WeekStrip";
import type { ReleaseFormat } from "@/components/releases/releaseFormat";
import { useToast } from "@/components/ui/toast";
import { Skeleton } from "@/components/ui/skeleton";
import { isOwnedStatus } from "@/lib/issueStatus";
import { DataTable } from "@/components/data-table/DataTable";
import { useUpcomingColumns } from "@/components/queue/upcomingColumns";
import BulkActionBar from "@/components/queue/BulkActionBar";
import { useTableState } from "@/components/data-table/useTableState";
import ErrorDisplay from "@/components/ui/ErrorDisplay";
import EmptyState from "@/components/ui/EmptyState";
import { ReleaseReviewSheet } from "@/components/releases/ReleaseReviewSheet";
import { useInteractiveReview } from "@/hooks/useInteractiveSearch";
import {
  isNewComicDay,
  releaseDay,
  releaseState,
  type ReleaseBucket,
} from "@/lib/releaseState";
import { dayHeading, isoDay, weekStart } from "@/lib/releaseWeek";
import { useIsMobile } from "@/hooks/use-mobile";
import { useClockText } from "@/hooks/useClockText";
import { useActivityBand } from "@/hooks/useActivity";
import { useSearchBlockers } from "@/hooks/useAcquisitionHealth";
import SearchBlockedBanner from "@/components/releases/SearchBlockedBanner";
import type { BandPage } from "@/components/activity/timeline/types";
import type { UpcomingIssue } from "@/types";

type StateTab = "all" | Exclude<ReleaseBucket, "other">;

const TABS = (): { value: StateTab; label: string }[] => [
  { value: "all", label: t`All` },
  { value: "needs_you", label: t`Needs you` },
  { value: "in_progress", label: t`In progress` },
  { value: "downloaded", label: t`Downloaded` },
  { value: "coming_up", label: t`Coming up` },
];

const byDayThenName = (a: UpcomingIssue, b: UpcomingIssue) =>
  releaseDay(a).localeCompare(releaseDay(b)) ||
  (a.ComicName || "").localeCompare(b.ComicName || "", undefined, {
    sensitivity: "base",
  });

const textMatcher = (text: string) => {
  const matchesName = nameSearch(text);
  return (issue: UpcomingIssue) =>
    matchesName(issue.ComicName) || matchesName(issue.Publisher);
};

/** Needs you causes carry the one place that clears them ("Fix command"). */
const fixesByReason = ({ causes }: BandPage) => {
  const fixes: Record<string, { label: string; href: string }> = {};
  for (const { base_reason, fix } of causes ?? [])
    if (base_reason && fix) fixes[base_reason] ??= fix;
  return fixes;
};

/**
 * The filter box. It owns its text, so a key press renders the box alone and
 * the letter shows before the list has caught up.
 */
function ReleaseFilter({ onFilter }: { onFilter: (text: string) => void }) {
  const [text, setText] = useState("");
  return (
    <FilterField
      aria-label={t`Filter releases`}
      placeholder={t`Filter series or publisher`}
      value={text}
      onChange={(event) => {
        setText(event.target.value);
        onFilter(event.target.value);
      }}
      widthCap="sm"
    />
  );
}

/**
 * Releases > Mine (v8 design): the shown week's issues and chapters from
 * followed series, grouped under a heading per release day, with tabs that
 * say where each one stands.
 */
export default function MyReleasesView({
  modeBar,
  format,
  issues,
  isLoading,
  isFetching,
  error,
  refetch,
  start,
  pullUnavailable = false,
  pullReason = null,
}: {
  /** The shared format chips and "Only my library" toggle. */
  modeBar: (counts?: Partial<Record<ReleaseFormat, number>>) => ReactNode;
  /** All, comics, or manga (the library cannot tell manhwa apart). */
  format: ReleaseFormat;
  issues: UpcomingIssue[];
  isLoading: boolean;
  isFetching: boolean;
  error: unknown;
  refetch: () => unknown;
  /** ISO Sunday that opens the shown week; the current week until known. */
  start?: string;
  /** No pull list could be read for the week, so only store dates show. */
  pullUnavailable?: boolean;
  /** Why no source filled the week, when the server said. */
  pullReason?: string | null;
}) {
  const today = useClockText(isoDay);
  const [tab, setTab] = useState<StateTab>("all");
  const [filter, setFilter] = useState("");
  // What the box says now. `filter` and the rows can still be behind it.
  const boxText = useRef("");
  const applyFilter = useCallback((text: string) => {
    boxText.current = text;
    startTransition(() => setFilter(text));
  }, []);
  const forceSearchMutation = useForceSearch();
  const retrySearchMutation = useRetrySearchRun();
  const [forceRunId, setForceRunId] = useState<string | null>(null);
  const bulkQueueMutation = useBulkQueueIssues();
  const bulkSetStatus = useBulkSetIssueStatus();
  const { addToast } = useToast();
  const confirm = useConfirm();
  const { startReview, reviewSheetProps } = useInteractiveReview();
  const { blockers, pausedReason } = useSearchBlockers();

  const startIssueReview = useCallback(
    (issue: UpcomingIssue) =>
      void startReview(issue, {
        entityType: issue.annual ? "annual" : "issue",
        entityId: issue.IssueID,
      }),
    [startReview],
  );

  const kindAndText = useMemo(() => {
    const matchesText = textMatcher(filter);
    return issues.filter(
      (issue) =>
        (format === "all" ||
          (format === "manga") === (issue.ContentType === "manga")) &&
        matchesText(issue),
    );
  }, [issues, format, filter]);

  const counts = useMemo(() => {
    const tally: Record<StateTab, number> = {
      all: kindAndText.length,
      needs_you: 0,
      in_progress: 0,
      downloaded: 0,
      coming_up: 0,
    };
    for (const issue of kindAndText) {
      const bucket = releaseState(issue, today, undefined, pausedReason).bucket;
      if (bucket !== "other") tally[bucket] += 1;
    }
    return tally;
  }, [kindAndText, today, pausedReason]);

  const rows = useMemo(
    () =>
      kindAndText
        .filter(
          (issue) =>
            tab === "all" ||
            releaseState(issue, today, undefined, pausedReason).bucket === tab,
        )
        .sort(byDayThenName),
    [kindAndText, tab, today, pausedReason],
  );

  const dayCounts = useMemo(() => {
    const tally = new Map<string, number>();
    for (const issue of rows) {
      const day = releaseDay(issue);
      tally.set(day, (tally.get(day) ?? 0) + 1);
    }
    return tally;
  }, [rows]);

  const { data: fixes } = useActivityBand({}, fixesByReason);
  const columns = useUpcomingColumns(
    startIssueReview,
    today,
    fixes,
    pausedReason,
  );
  const { table, selectedRows, clearSelection } = useTableState({
    data: rows,
    columns,
    getRowId: (row) => row.IssueID,
    selection: { scope: "filtered" },
  });

  // Phones keep cover, series, number, status, and a row menu that holds
  // the actions (#1508); selection and publisher are desktop-only.
  const isMobile = useIsMobile();
  useEffect(() => {
    table.setColumnVisibility(
      isMobile ? { select: false, Publisher: false } : {},
    );
  }, [isMobile, table]);

  /**
   * Runs a bulk action on the ticked rows that match the box as it reads now,
   * so a press right after a key press never touches a row being filtered out.
   */
  const actOnSelection = async (
    run: (ids: string[]) => Promise<BulkIssueResult>,
    action: "queue" | "skip",
  ) => {
    const shown = selectedRows.filter(textMatcher(boxText.current));
    const changing =
      action === "queue"
        ? rowsToWant(shown, (issue) => isOwnedStatus(issue.Status))
        : shown;
    if (changing.length === 0) return;
    reportBulkResult(
      await run(changing.map((issue) => issue.IssueID)),
      action,
      shown.length - changing.length,
    );
  };

  const reportBulkResult = (
    result: BulkIssueResult,
    action: "queue" | "skip",
    owned: number,
  ) => {
    const { keep, ...report } = describeBulkResult(result, action);
    addToast(bulkToast(report, owned));
    table.setRowSelection(
      Object.fromEntries(keep.map((id) => [id.replace(/^issue:/, ""), true])),
    );
  };

  const handleBulkQueue = async () => {
    try {
      await actOnSelection(bulkQueueMutation.mutateAsync, "queue");
    } catch (err) {
      addToast({
        type: "error",
        message: t`Failed to queue issues: ${ph({ error: errorText(err) })}`,
      });
    }
  };

  const handleBulkUnqueue = async () => {
    try {
      await actOnSelection(
        (ids) =>
          bulkSetStatus.mutateAsync({
            // A release the library has no issue for yet has no id. As text it
            // fails alone and the rest of the request still lands.
            targets: ids.map((id) => ({ issueId: String(id || null) })),
            status: "Skipped",
          }),
        "skip",
      );
    } catch (err) {
      addToast({
        type: "error",
        message: t`Failed to skip issues: ${ph({ error: errorText(err) })}`,
      });
    }
  };

  const handleForceSearch = async () => {
    if (
      await confirm({
        title: t`Search for every wanted issue now?`,
        description: t`This can take several minutes.`,
        confirmLabel: t`Search now`,
      })
    ) {
      try {
        const result = await forceSearchMutation.mutateAsync();
        setForceRunId(
          result.status === "partial" ? (result.run_id ?? null) : null,
        );
        addToast({
          type: result.success ? "info" : "error",
          message:
            result.message ||
            result.error ||
            t`Search did not start for the wanted issues`,
        });
      } catch (err) {
        addToast({
          type: "error",
          message: t`Failed to start search: ${ph({ error: errorText(err) })}`,
        });
      }
    }
  };

  const filtered = tab !== "all" || format !== "all" || filter.trim() !== "";

  const formatCounts = useMemo(() => {
    const manga = issues.filter(
      (issue) => issue.ContentType === "manga",
    ).length;
    return { all: issues.length, comics: issues.length - manga, manga };
  }, [issues]);

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="shrink-0 flex flex-wrap items-center gap-2 px-4 pt-3 md:px-8">
        {modeBar(formatCounts)}
      </div>
      {!isLoading && !error && (
        <div className="shrink-0 px-4 pt-3 md:px-8">
          <WeekStrip
            issues={issues}
            start={start ?? weekStart(new Date())}
            searchPaused={pausedReason}
          />
        </div>
      )}

      {blockers[0] && (
        <div className="shrink-0 px-4 pt-3 md:px-8">
          <SearchBlockedBanner blocker={blockers[0]} />
        </div>
      )}

      <div className="shrink-0 flex flex-wrap items-center gap-2 px-4 py-3 md:px-8">
        <div
          role="group"
          aria-label={t`Where it stands`}
          className="-mx-4 flex gap-2 overflow-x-auto px-4 md:mx-0 md:px-0"
        >
          {TABS().map((option) => (
            <button
              key={option.value}
              type="button"
              aria-pressed={tab === option.value}
              onClick={() => setTab(option.value)}
              className={FILTER_CHIP}
            >
              {option.label}
              <span className="font-mono text-xs text-muted-foreground">
                {counts[option.value]}
              </span>
            </button>
          ))}
        </div>
        <ReleaseFilter onFilter={applyFilter} />

        <div className="ms-auto flex items-center gap-2">
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            onClick={() => refetch()}
            disabled={isFetching}
            aria-label={t`Reload this list`}
            title={t`Reload this list`}
          >
            <RefreshCw className={isFetching ? "animate-spin" : ""} />
          </Button>
          {forceRunId && (
            <Button
              type="button"
              variant="outline"
              size="toolbar"
              onClick={async () => {
                try {
                  const result =
                    await retrySearchMutation.mutateAsync(forceRunId);
                  addToast({
                    type: result.success ? "info" : "error",
                    message: result.message || t`Queue handoff retry completed`,
                  });
                } catch (err) {
                  addToast({
                    type: "error",
                    message: t`Retry failed: ${ph({ error: errorText(err) })}`,
                  });
                }
              }}
              disabled={retrySearchMutation.isPending}
            >
              {retrySearchMutation.isPending
                ? t`Retrying…`
                : t`Retry queue handoff`}
            </Button>
          )}
          {/* With nothing to search with, the banner's fix is the action. */}
          {!pausedReason && (
            <Button
              type="button"
              variant="outline"
              size="toolbar"
              onClick={handleForceSearch}
              disabled={forceSearchMutation.isPending}
            >
              <Search />
              <span className="max-md:sr-only">
                <Trans>Force search</Trans>
              </span>
            </Button>
          )}
        </div>
      </div>

      {/* Only the release rows scroll; the filter bar above and the bulk bar
          below stay put. */}
      <div className="flex-1 min-h-0 overflow-auto sideways:min-h-56">
        {isLoading && (
          <div className="px-8 py-4 space-y-2">
            <Skeleton className="h-14" />
            <Skeleton className="h-14" />
            <Skeleton className="h-14" />
          </div>
        )}

        {Boolean(error) && (
          <div className="px-8 py-4">
            <ErrorDisplay
              error={error}
              title={t`Unable to load your releases`}
              onRetry={() => refetch()}
              isRetrying={isFetching}
            />
          </div>
        )}

        {!isLoading && !error && pullUnavailable && issues.length > 0 && (
          <p
            data-testid="pull-unavailable-note"
            className="px-8 pb-2 text-[13px] text-muted-foreground max-md:px-4"
          >
            <Trans>
              The comics pull list for this week isn&rsquo;t available yet, so
              this shows your series&rsquo; own release dates. Some comics may
              be missing until it is.
            </Trans>
            {pullReason && <> {pullReason}</>}
          </p>
        )}

        {!isLoading && !error && issues.length === 0 && pullUnavailable && (
          <EmptyState
            variant="custom"
            eyebrow={t`RELEASES · PULL LIST UNAVAILABLE`}
            title={t`This week's pull list isn't available yet`}
            description={
              pullReason
                ? [
                    pullReason,
                    t`None of your series has a release date this week. Try Refresh releases later, or turn off Only my library to see this week's manga.`,
                  ].join(" ")
                : t`The comics pull source hasn't published this week or can't be reached, and none of your series has a release date in it. Try Refresh releases later, or turn off Only my library to see this week's manga.`
            }
          />
        )}

        {!isLoading && !error && issues.length === 0 && !pullUnavailable && (
          <EmptyState variant="upcoming" />
        )}

        {!isLoading && !error && issues.length > 0 && rows.length === 0 && (
          <EmptyState
            variant="custom"
            eyebrow={t`RELEASES · FILTERED`}
            title={t`Nothing matches that filter`}
            description={
              filtered
                ? t`Pick All or clear the filter to see the whole week.`
                : t`Nothing to show for this week.`
            }
          />
        )}

        {!isLoading && !error && rows.length > 0 && (
          <DataTable
            table={table}
            longList
            className="max-md:px-4"
            renderGroupHeader={(row, index, colSpan) => {
              const day = releaseDay(row.original);
              const visible = table.getRowModel().rows;
              if (index > 0 && releaseDay(visible[index - 1].original) === day)
                return null;
              return (
                <tr
                  data-testid="release-day-group"
                  className="border-b border-border-subtle hover:bg-transparent"
                >
                  <td colSpan={colSpan} className="px-2 pt-4 pb-2">
                    <div className="flex items-baseline gap-2 text-[13px]">
                      <span className="font-semibold text-foreground">
                        {day ? dayHeading(day) : t`No release date`}
                      </span>
                      <span className="font-mono text-xs text-muted-foreground">
                        {dayCounts.get(day)}
                      </span>
                      {day && isNewComicDay(day) && (
                        <span className="ms-auto text-xs text-muted-foreground">
                          <Trans>New comic day</Trans>
                        </span>
                      )}
                    </div>
                  </td>
                </tr>
              );
            }}
          />
        )}
      </div>

      <BulkActionBar
        selectedCount={selectedRows.length}
        onMarkWanted={handleBulkQueue}
        onSkip={handleBulkUnqueue}
        onClear={clearSelection}
        isLoading={bulkQueueMutation.isPending || bulkSetStatus.isPending}
      />
      <ReleaseReviewSheet {...reviewSheetProps} />
    </div>
  );
}
