import { ph, t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { ChevronRight, Search } from "lucide-react";
import type { Tone } from "@/lib/tone";
import { StatusDot } from "@/components/ui/status-dot";
import { FILTER_CHIP } from "@/lib/segmented";
import KindBadge from "@/components/ui/KindBadge";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import ErrorDisplay from "@/components/ui/ErrorDisplay";
import RelativeTime from "@/components/ui/RelativeTime";
import FilterSelect from "@/components/ui/FilterSelect";
import { CoverCell } from "@/components/data-table/cells/CoverCell";
import { useToast } from "@/components/ui/toast";
import {
  useSearchWantedIssue,
  useWanted,
  useWantedSeries,
  type WantedSeriesParams,
} from "@/hooks/useQueue";
import { useHistoryScroll, useHistoryState } from "@/hooks/useHistoryPlace";
import { useUnqueueIssue } from "@/hooks/useSeries";
import { getErrorMessage } from "@/lib/api";
import {
  formatWantedAcquisitionAnnotation,
  wantedSeriesWhy as whyLabel,
} from "@/lib/wantedAnnotation";
import { cn } from "@/lib/utils";
import { approxDuration } from "@/lib/wantedPacing";
import WantedPacingBanner from "@/components/queue/WantedPacingBanner";
import SearchBlockedBanner from "@/components/releases/SearchBlockedBanner";
import { useSearchBlockers } from "@/hooks/useAcquisitionHealth";
import type { WantedBucket, WantedSeries } from "@/types";
import { formatNumber } from "@/lib/intl";

const PAGE_SIZE = 50;

const TABS = (): { value: WantedSeriesParams["state"]; label: string }[] => [
  { value: "all", label: t`All` },
  { value: "not_found", label: t`Not found` },
  { value: "searching", label: t`Searching` },
  { value: "queued", label: t`Queued` },
];

const KINDS = (): { value: WantedSeriesParams["kind"]; label: string }[] => [
  { value: "all", label: t`All` },
  { value: "comic", label: t`Comics` },
  { value: "manga", label: t`Manga` },
];

const SORTS = (): { value: WantedSeriesParams["sort"]; label: string }[] => [
  { value: "problems", label: t`Problems first` },
  { value: "missing", label: t`Most missing` },
  { value: "name", label: t`Name` },
];

const BUCKET_TONE: Record<WantedBucket, Tone> = {
  not_found: "paused",
  searching: "in-flight",
  queued: "muted",
};

function WhyCell({
  series,
  searchPaused,
}: {
  series: WantedSeries;
  /** The setup gap that stops every search; nothing is searching or queued. */
  searchPaused?: string | null;
}) {
  if (searchPaused && series.why !== "not_found") {
    return (
      <span className="inline-flex items-center gap-1.5 text-[13px]">
        <StatusDot tone="paused" />
        <span
          className="text-foreground"
          title={t`Search paused: ${searchPaused}`}
        >
          <Trans>Search paused</Trans>
        </span>
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1.5 text-[13px]">
      <StatusDot tone={BUCKET_TONE[series.why]} />
      <span
        className={
          series.why === "queued" ? "text-foreground-2" : "text-foreground"
        }
      >
        {whyLabel(series)}
        {series.why === "queued" && series.eta_hours != null && (
          <span className="text-muted-foreground">
            {" "}
            · {approxDuration(series.eta_hours)}
          </span>
        )}
      </span>
    </span>
  );
}

/** The issues behind one series row, fetched when the row opens. */
function SeriesIssues({ series }: { series: WantedSeries }) {
  const issues = useWanted(200, 0, "", { comicId: series.comicid });
  const searchOne = useSearchWantedIssue();
  const skip = useUnqueueIssue();
  const { addToast } = useToast();

  if (issues.isPending) {
    return (
      <div className="py-2 ps-12">
        <Skeleton className="h-8" />
      </div>
    );
  }
  if (issues.isError) {
    return (
      <p className="py-2 ps-12 text-[13px] text-foreground-2">
        <Trans>Couldn&apos;t load these issues.</Trans>
      </p>
    );
  }

  const rows = issues.data?.issues ?? [];
  return (
    <ul data-testid="wanted-series-issues">
      {rows.map((issue) => (
        <li
          key={issue.IssueID}
          className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-3 border-b border-border-subtle bg-surface-1 py-2 pe-2 ps-12 text-[13px] @3xl:grid-cols-[minmax(0,1fr)_120px_160px_auto]"
        >
          <span className="min-w-0 truncate">
            <span className="me-2 font-mono text-xs text-muted-foreground">
              #{issue.Issue_Number}
            </span>
            {issue.IssueName || `${issue.ComicName} #${issue.Issue_Number}`}
          </span>
          <span className="font-mono text-xs text-foreground-2 @max-3xl:hidden">
            {issue.ReleaseDate || issue.IssueDate || "—"}
          </span>
          <span className="text-foreground-2 @max-3xl:hidden">
            {formatWantedAcquisitionAnnotation(issue.acquisition)}
          </span>
          <span className="flex items-center gap-1">
            <Button
              type="button"
              size="compact"
              variant="ghost"
              aria-label={t`Search ${ph({ series: issue.ComicName ?? "" })} #${ph({ Issue_Number: issue.Issue_Number })}`}
              disabled={searchOne.isPending}
              onClick={() =>
                searchOne.mutate(issue.IssueID, {
                  onSuccess: (result) =>
                    addToast({
                      type: result.success ? "info" : "error",
                      message:
                        result.message ||
                        result.error ||
                        (result.success
                          ? t`Search accepted.`
                          : t`Unable to start this search.`),
                    }),
                  onError: (err) =>
                    addToast({ type: "error", message: getErrorMessage(err) }),
                })
              }
            >
              <Search />
              <Trans>Search</Trans>
            </Button>
            <Button
              type="button"
              size="compact"
              variant="ghost"
              disabled={skip.isPending}
              onClick={() =>
                skip.mutate(issue.IssueID, {
                  onError: (err) =>
                    addToast({ type: "error", message: getErrorMessage(err) }),
                })
              }
            >
              <Trans>Skip</Trans>
            </Button>
          </span>
        </li>
      ))}
    </ul>
  );
}

function SeriesRow({
  series,
  searchPaused,
}: {
  series: WantedSeries;
  searchPaused: string | null;
}) {
  const [open, setOpen] = useHistoryState(`open ${series.comicid}`, false);
  return (
    <li data-testid="wanted-series-row">
      <div className="grid grid-cols-[20px_32px_minmax(0,1fr)_auto] items-center gap-x-3 gap-y-0.5 border-b border-border-subtle py-2 pe-2 @3xl:py-1.5 @3xl:grid-cols-[20px_24px_minmax(0,1fr)_70px_200px_150px_110px]">
        <button
          type="button"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          aria-label={
            open
              ? t`Hide issues for ${ph({ series: series.comic_name })}`
              : t`Show issues for ${ph({ series: series.comic_name })}`
          }
          className="flex size-5 items-center justify-center rounded-sm text-muted-foreground hover:text-foreground"
        >
          <ChevronRight
            className={cn(
              "size-4 transition-transform",
              open && "rotate-90 rtl:-rotate-90",
            )}
          />
        </button>
        <div className="row-span-3 [&>div]:h-11 [&>div]:w-8 [&>div]:rounded-[3px] @3xl:row-span-1 @3xl:[&>div]:h-8 @3xl:[&>div]:w-[22px]">
          <CoverCell comicId={series.comicid} />
        </div>
        <div className="flex min-w-0 items-center gap-2">
          <Link
            to={`/library/${series.comicid}`}
            className="truncate text-sm font-medium text-foreground hover:underline underline-offset-2"
          >
            {series.comic_name}
          </Link>
          <KindBadge kind={series.kind} className="shrink-0 @max-3xl:hidden" />
        </div>
        <span className="text-end font-mono text-sm text-foreground">
          {formatNumber(series.missing)}
        </span>
        {/* Narrow lists put which and why on their own lines under the name. */}
        <span className="col-start-3 truncate font-mono text-xs text-foreground-2 @3xl:col-start-auto">
          {series.which}
        </span>
        <span className="col-start-3 @3xl:col-start-auto">
          <WhyCell series={series} searchPaused={searchPaused} />
        </span>
        <span className="@max-3xl:hidden">
          <RelativeTime value={series.last_searched_at} compact />
        </span>
      </div>
      {open && <SeriesIssues series={series} />}
    </li>
  );
}

/**
 * Wanted, one row per series (v2 Wanted design): how many issues are
 * missing, which ones, and why, with tabs that filter by reason. A row opens
 * to its issues. The server folds rows into series; this only lays them out.
 */
export default function WantedBySeries({
  search,
  onTotals,
  onSearchNow,
  searching,
}: {
  search: string;
  /** Starts a search of everything Wanted, from the pacing banner. */
  onSearchNow?: () => void;
  searching?: boolean;
  /** Reports issue and series totals for the page header. */
  onTotals?: (totals: { issues: number; series: number }) => void;
}) {
  const { blockers, pausedReason } = useSearchBlockers();
  const [state, setState] = useHistoryState<WantedSeriesParams["state"]>(
    "state",
    "all",
  );
  const [kind, setKind] = useHistoryState<WantedSeriesParams["kind"]>(
    "kind",
    "all",
  );
  const [sort, setSort] = useHistoryState<WantedSeriesParams["sort"]>(
    "sort",
    "problems",
  );
  const [offset, setOffset] = useHistoryState("offset", 0);
  const [searched, setSearched] = useState(search);
  if (searched !== search) {
    setSearched(search);
    setOffset(0);
  }
  const query = useWantedSeries({
    limit: PAGE_SIZE,
    offset,
    q: search,
    state,
    kind,
    sort,
  });

  const data = query.data;
  const keepScroll = useHistoryScroll("list", !query.isPending);
  const counts = data?.counts;
  const pagination = data?.pagination;
  // Back can return to a page whose series are no longer wanted.
  if (pagination && offset > 0 && offset >= pagination.total) {
    const pages = Math.ceil(pagination.total / PAGE_SIZE);
    setOffset(Math.max(0, pages - 1) * PAGE_SIZE);
  }
  const allIssues = state === "all" ? data?.counts.all : undefined;
  const allSeries = state === "all" ? data?.pagination.total : undefined;
  useEffect(() => {
    if (onTotals && allIssues != null && allSeries != null) {
      onTotals({ issues: allIssues, series: allSeries });
    }
  }, [onTotals, allIssues, allSeries]);

  const choose =
    <T,>(set: (v: T) => void) =>
    (value: T) => {
      set(value);
      setOffset(0);
    };

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      {blockers[0] ? (
        <SearchBlockedBanner
          blocker={blockers[0]}
          className="mx-4 mb-3 md:mx-8"
        />
      ) : (
        data?.pacing && (
          <WantedPacingBanner
            pacing={data.pacing}
            onSearchNow={onSearchNow}
            searching={searching}
          />
        )
      )}
      <div className="flex shrink-0 flex-wrap items-center gap-2 px-4 pb-3 md:px-8">
        <div
          role="group"
          aria-label={t`Why it's missing`}
          className="-mx-4 flex gap-2 overflow-x-auto px-4 md:mx-0 md:px-0"
        >
          {TABS().map((tab) => (
            <button
              key={tab.value}
              type="button"
              aria-pressed={state === tab.value}
              onClick={() => choose(setState)(tab.value)}
              className={FILTER_CHIP}
            >
              {tab.label}
              <span className="font-mono text-xs text-muted-foreground">
                {formatNumber(counts?.[tab.value] ?? 0)}
              </span>
            </button>
          ))}
        </div>
        <div className="ms-auto flex items-center gap-2 max-md:hidden">
          <FilterSelect
            label={t`Kind`}
            value={kind}
            options={KINDS()}
            onChange={choose(setKind)}
          />
          <FilterSelect
            label={t`Sort`}
            value={sort}
            options={SORTS()}
            onChange={choose(setSort)}
          />
        </div>
      </div>

      {/* The rows pick their columns by the width in here, not by the window:
          on a tablet the menu takes 224px of it. */}
      <div
        ref={keepScroll}
        className="@container min-h-0 flex-1 overflow-y-auto px-4 sideways:min-h-56 md:px-8"
      >
        <div className="grid grid-cols-[20px_24px_minmax(0,1fr)_70px_200px_150px_110px] gap-x-3 border-b border-border-subtle pb-2 text-[11px] font-semibold uppercase tracking-[0.06em] text-muted-foreground @max-3xl:hidden">
          <span className="col-span-3">
            <Trans>Series</Trans>
          </span>
          <span className="text-end">
            <Trans>Missing</Trans>
          </span>
          <span>
            <Trans>Which</Trans>
          </span>
          <span>
            <Trans>Why</Trans>
          </span>
          <span>
            <Trans>Last searched</Trans>
          </span>
        </div>

        {query.isPending && (
          <div className="space-y-2 py-3">
            <Skeleton className="h-12" />
            <Skeleton className="h-12" />
            <Skeleton className="h-12" />
          </div>
        )}
        {query.isError && (
          <div className="py-4">
            <ErrorDisplay
              error={query.error}
              title={t`Unable to load wanted series`}
              onRetry={() => void query.refetch()}
              isRetrying={query.isFetching}
            />
          </div>
        )}
        {data && data.series.length === 0 && (
          <p className="py-6 text-sm text-foreground-2">
            {search.trim() || state !== "all" || kind !== "all"
              ? t`No wanted series match.`
              : t`Nothing is wanted.`}
          </p>
        )}
        {data && data.series.length > 0 && (
          <ul aria-label={t`Wanted series`}>
            {data.series.map((series) => (
              <SeriesRow
                key={series.comicid}
                series={series}
                searchPaused={pausedReason}
              />
            ))}
          </ul>
        )}
      </div>

      {pagination && pagination.total > PAGE_SIZE && (
        <div className="flex shrink-0 items-center justify-between border-t border-border-subtle px-4 py-2 md:px-8">
          <span className="mono-meta">
            {t`${ph({ first: offset + 1 })}–${ph({ last: Math.min(offset + PAGE_SIZE, pagination.total) })} of ${ph({ total: pagination.total })} series`}
          </span>
          <span className="flex gap-2">
            <Button
              type="button"
              size="compact"
              variant="outline"
              disabled={offset === 0}
              onClick={() => {
                keepScroll.toTop();
                setOffset(Math.max(0, offset - PAGE_SIZE));
              }}
            >
              <Trans>Previous</Trans>
            </Button>
            <Button
              type="button"
              size="compact"
              variant="outline"
              disabled={!pagination.has_more}
              onClick={() => {
                keepScroll.toTop();
                setOffset(offset + PAGE_SIZE);
              }}
            >
              <Trans>Next</Trans>
            </Button>
          </span>
        </div>
      )}
    </div>
  );
}
