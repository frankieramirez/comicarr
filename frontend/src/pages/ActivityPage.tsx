import { ph, t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { StatusDot } from "@/components/ui/status-dot";
import { useConfirm } from "@/components/ui/confirm-dialog";
import HealthView from "@/components/activity/health/HealthView";
import { useCallback, useMemo } from "react";
import { Link, useSearchParams } from "react-router-dom";
import {
  createColumnHelper,
  type SortingState,
  type RowData,
} from "@tanstack/react-table";
import { RefreshCw } from "lucide-react";
import {
  useCancelInFlight,
  useDownloadHistory,
  useDownloadQueue,
  useInFlightItems,
  useRequeueDownload,
  useRetryPostProcess,
  type HistoryItem,
  type InFlightItem,
  type QueueItem,
} from "@/hooks/useActivity";
import { useHistoryScroll, useHistoryState } from "@/hooks/useHistoryPlace";
import { useDebounce } from "@/hooks/use-debounce";
import { TimelineView } from "@/components/activity/timeline";
import { Button } from "@/components/ui/button";
import { DataTable } from "@/components/data-table/DataTable";
import {
  useTableState,
  type ComicarrTable,
  type ComicarrTableFeatures,
} from "@/components/data-table/useTableState";
import { useServerPage } from "@/components/data-table/useServerPage";
import { encodeRowId } from "@/components/data-table/rowId";
import { DataTableServerPagination } from "@/components/data-table/DataTableServerPagination";
import { DataTableSortHeader } from "@/components/data-table/DataTableSortHeader";
import { Skeleton } from "@/components/ui/skeleton";
import ErrorDisplay from "@/components/ui/ErrorDisplay";
import EmptyState from "@/components/ui/EmptyState";
import FilterField from "@/components/ui/FilterField";
import RelativeTime from "@/components/ui/RelativeTime";
import PageHeader from "@/components/layout/PageHeader";
import PageShell from "@/components/layout/PageShell";
import {
  ActivityTabs,
  type ActivityTab,
} from "@/components/activity/ActivityTabs";
import StatusBadge from "@/components/StatusBadge";
import { useToast } from "@/components/ui/toast";
import { ApiError } from "@/lib/api";
import type { PaginationMeta } from "@/types";

// Column ids (data keys), not visible text.
const PROVIDER_COLUMN = "Provider";
const STATUS_COLUMN = "Status";

type ActivityView = ActivityTab;
const PAGE_SIZE = 25;

const ACTIVITY_STATUS_TITLES = (): Record<string, string> => ({
  failed: t`Terminal download failure.`,
  unknown: t`Manual review required; it will not retry automatically.`,
  "manual review": t`Requires attention and will not retry automatically.`,
  snatched: t`Active download.`,
  active: t`Active download.`,
  queued: t`Waiting for a worker.`,
  pending: t`Waiting for a worker.`,
  wanted: t`Waiting for a worker.`,
  completed: t`Active download.`,
  done: t`Active download.`,
});

function activityStatusLabel(status: string): string {
  return status.replace(/_/g, " ");
}

function activityStatusTitle(status: string): string {
  const key = status.trim().toLowerCase().replace(/_/g, " ");
  if (ACTIVITY_STATUS_TITLES()[key]) return ACTIVITY_STATUS_TITLES()[key];
  if (key.includes("fail") || key.includes("error")) {
    return ACTIVITY_STATUS_TITLES().failed;
  }
  if (key.includes("manual") || key.includes("review")) {
    return ACTIVITY_STATUS_TITLES()["manual review"];
  }
  if (key.includes("snatch") || key.includes("down")) {
    return t`Active download.`;
  }
  if (key.includes("queue") || key.includes("pend")) {
    return t`Waiting for a worker.`;
  }
  return t`Download state reported by the provider.`;
}

function ActivityStatusBadge({ status }: { status: string }) {
  return (
    <StatusBadge
      variant="dot"
      status={status}
      label={activityStatusLabel(status)}
      title={activityStatusTitle(status)}
    />
  );
}

export default function ActivityPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const rawView = searchParams.get("view");
  const currentView: ActivityView =
    searchParams.get("state") === "in_flight"
      ? "in_flight"
      : rawView === "history" || rawView === "queue" || rawView === "health"
        ? rawView
        : "timeline";

  const scope_type = searchParams.get("scope_type");
  const scope_id = searchParams.get("scope_id");

  const setView = (view: ActivityView) => {
    setSearchParams((current) => {
      const next = new URLSearchParams(current);
      if (view === "in_flight") {
        next.delete("view");
        next.set("state", "in_flight");
      } else {
        next.delete("state");
        if (view === "timeline") next.delete("view");
        else next.set("view", view);
      }
      return next;
    });
  };

  const meta =
    currentView === "timeline"
      ? t`Everything Comicarr did, and what went wrong`
      : currentView === "in_flight"
        ? t`Searches running now and downloads on their way in`
        : currentView === "queue"
          ? t`Direct downloads, live`
          : currentView === "health"
            ? t`Background jobs and connections, and whether each one is working`
            : t`Every download, newest first`;

  return (
    <PageShell scroll="own">
      <PageHeader title={t`Activity`} meta={meta} />

      <ActivityTabs active={currentView} onSelect={setView} />

      <div className="flex-1 min-h-0 flex flex-col">
        {currentView === "health" && <HealthView />}
        {currentView === "timeline" && (
          <TimelineView scope_type={scope_type} scope_id={scope_id} />
        )}
        {currentView === "in_flight" && <InFlightView />}
        {currentView === "queue" && <QueueView />}
        {currentView === "history" && <HistoryView />}
      </div>
    </PageShell>
  );
}

function inFlightRowId(item: InFlightItem): string {
  return item.kind === "run"
    ? `run:${item.item_id}`
    : `journal:${item.release_key}`;
}

function inFlightHref(item: InFlightItem): string | null {
  // The series page does not exist until the add has run.
  if (item.kind === "run" && item.command_kind === "add") return null;
  if (item.comicid && item.issueid) {
    return `/library/${encodeURIComponent(item.comicid)}/issue/${encodeURIComponent(item.issueid)}`;
  }
  if (item.comicid) {
    return `/library/${encodeURIComponent(item.comicid)}`;
  }
  return null;
}

function inFlightKindLabel(item: InFlightItem): string {
  if (item.kind === "run") {
    const command = (item.command_kind || "").toLowerCase();
    if (command.includes("refresh")) return t`Refreshing`;
    if (command === "add") return t`Adding`;
    return t`Searching`;
  }
  switch (item.stage) {
    case "reserved":
      return t`Reserved`;
    case "snatched":
      return t`Snatched`;
    case "downloaded":
      return t`Downloaded`;
    case "post_processing":
      return "Post-processing";
    case "moved":
      return t`Moving`;
    default:
      return item.stage || t`In flight`;
  }
}

function inFlightStateLabel(item: InFlightItem): string {
  if (item.kind === "run") return item.state;
  return (item.stage || "").replace(/_/g, " ");
}

function InFlightView() {
  const inflight = useInFlightItems();

  return (
    <>
      <div className="shrink-0 px-8 pt-1 pb-3 flex items-center justify-end">
        <RefreshButton
          isRefreshing={inflight.isFetching}
          onRefresh={() => void inflight.refetch()}
        />
      </div>
      <div className="flex-1 min-h-0 overflow-auto">
        {inflight.error && (
          <div className="px-8 py-4">
            <ErrorDisplay
              error={inflight.error}
              title={t`Unable to load in-flight work`}
              onRetry={() => void inflight.refetch()}
              isRetrying={inflight.isFetching}
            />
          </div>
        )}
        <InFlightList inflight={inflight} />
      </div>
    </>
  );
}

function InFlightList({
  inflight,
}: {
  inflight: ReturnType<typeof useInFlightItems>;
}) {
  const cancelInFlight = useCancelInFlight();
  const retryPostProcess = useRetryPostProcess();
  const { addToast } = useToast();
  const items = inflight.data?.results ?? [];

  const handleCancel = async (item: InFlightItem) => {
    try {
      if (item.kind === "run") {
        await cancelInFlight.mutateAsync({
          kind: "run",
          item_id: item.item_id,
        });
      } else {
        await cancelInFlight.mutateAsync({
          kind: "journal",
          release_key: item.release_key,
        });
      }
    } catch (error) {
      addToast({
        type: "error",
        title: t`Could not stop this item`,
        message: error instanceof Error ? error.message : t`Try again.`,
      });
    }
  };

  const handleRetryPostProcess = async (item: InFlightItem) => {
    if (item.kind !== "journal") return;
    try {
      await retryPostProcess.mutateAsync(item.release_key);
      addToast({
        type: "success",
        title: t`Post-processing queued`,
        message: item.label,
      });
    } catch (error) {
      addToast({
        type: "error",
        title: t`Could not retry post-processing`,
        message: error instanceof Error ? error.message : t`Try again.`,
      });
    }
  };

  if (inflight.isLoading && !inflight.data) {
    return <LoadingRows />;
  }

  // InFlightView shows the error.
  if (!inflight.data) return null;

  if (items.length === 0) {
    return (
      <div className="px-8 py-10">
        <EmptyState
          variant="custom"
          eyebrow={t`IN FLIGHT · EMPTY`}
          title={t`Nothing in flight`}
          description={t`Running searches and open download or post-processing rows appear here — the same items the status bar counts.`}
          action={{ label: t`Back to timeline`, to: "/activity" }}
        />
      </div>
    );
  }

  return (
    <ul aria-label={t`In-flight items`}>
      {items.map((item) => {
        const href = inFlightHref(item);
        return (
          <li
            key={inFlightRowId(item)}
            className="mx-8 flex items-start gap-3 border-b border-border-subtle px-2 py-2"
            data-kind={item.kind}
            data-item-id={
              item.kind === "run" ? String(item.item_id) : item.release_key
            }
          >
            <StatusDot tone="active" className="mt-[7px]" />
            <div className="min-w-0 flex-1">
              <div className="text-[13px]">
                {href ? (
                  <Link
                    to={href}
                    className="font-medium underline-offset-2 hover:underline"
                  >
                    {item.label}
                  </Link>
                ) : (
                  <span className="font-medium">{item.label}</span>
                )}
              </div>
              <div className="mono-meta">
                {inFlightKindLabel(item)}
                <span className="mx-1.5">·</span>
                {inFlightStateLabel(item)}
                {item.kind === "journal" && item.provider ? (
                  <>
                    <span className="mx-1.5">·</span>
                    {item.provider}
                  </>
                ) : null}
              </div>
            </div>
            <div className="flex shrink-0 items-center gap-2">
              <RelativeTime value={item.updated_at} />
              {item.kind === "journal" && item.retry_postprocess ? (
                <Button
                  type="button"
                  variant="outline"
                  size="compact"
                  mono
                  aria-label={t`Retry post-processing ${ph({ label: item.label })}`}
                  disabled={
                    retryPostProcess.isPending || cancelInFlight.isPending
                  }
                  onClick={() => void handleRetryPostProcess(item)}
                >
                  <Trans>Retry post-processing</Trans>
                </Button>
              ) : null}
              <Button
                type="button"
                variant="outline"
                size="compact"
                mono
                aria-label={t`Stop ${ph({ label: item.label })}`}
                disabled={
                  cancelInFlight.isPending || retryPostProcess.isPending
                }
                onClick={() => void handleCancel(item)}
              >
                <Trans>Stop</Trans>
              </Button>
            </div>
          </li>
        );
      })}
    </ul>
  );
}

function RefreshButton({
  isRefreshing,
  onRefresh,
}: {
  isRefreshing: boolean;
  onRefresh: () => void;
}) {
  return (
    <Button
      type="button"
      variant="ghost"
      size="icon-sm"
      onClick={onRefresh}
      disabled={isRefreshing}
      aria-label={t`Refresh`}
      title={t`Refresh`}
    >
      <RefreshCw className={isRefreshing ? "animate-spin" : ""} />
    </Button>
  );
}

function ActivityToolbar({
  value,
  onChange,
  label,
  placeholder,
  isRefreshing,
  onRefresh,
}: {
  value: string;
  onChange: (value: string) => void;
  label: string;
  placeholder: string;
  isRefreshing: boolean;
  onRefresh: () => void;
}) {
  return (
    <div className="shrink-0 px-8 pt-1 pb-3 flex items-center gap-3">
      <div className="flex-1 max-w-lg">
        <FilterField
          placeholder={placeholder}
          aria-label={label}
          value={value}
          onChange={(event) => onChange(event.target.value)}
          shortcut="/"
        />
      </div>
      <RefreshButton isRefreshing={isRefreshing} onRefresh={onRefresh} />
    </div>
  );
}

function LoadingRows() {
  return (
    <div className="px-8 py-4 space-y-2">
      {[0, 1, 2].map((index) => (
        <Skeleton key={index} className="h-11" />
      ))}
    </div>
  );
}

/**
 * Both activity tables are server-driven: the sort and the search are inputs to
 * the query that produces `data`, so both have to be readable *before* the
 * table exists. That is what #377's `store` adapter is for — `useTableState`
 * owns the sorting slice, the caller owns where it is kept. Here that is plain
 * React state which also resets the server page, because under
 * `manualPagination` TanStack's `autoResetPageIndex` is inert and the
 * reset-on-change rule has no other owner (#360).
 */
function useActivityTable(defaultSortId: string) {
  const { page, limit, offset, nextPage, prevPage, resetPage } = useServerPage(
    PAGE_SIZE,
    { keepOnBack: true },
  );
  const [search, setSearchState] = useHistoryState("search", "");
  const debouncedSearch = useDebounce(search, 400);
  const [sorting, setSorting] = useHistoryState<SortingState>("sorting", [
    { id: defaultSortId, desc: true },
  ]);
  const activeSort = sorting[0] ?? { id: defaultSortId, desc: true };

  const setSearch = useCallback(
    (value: string) => {
      setSearchState(value);
      resetPage();
    },
    [resetPage, setSearchState],
  );

  const store = useMemo(
    () => ({
      state: { sorting, globalFilter: "", pageIndex: page },
      setState: (patch: { sorting?: SortingState }) => {
        if (!("sorting" in patch) || !patch.sorting) return;
        setSorting(patch.sorting);
        resetPage();
      },
    }),
    [sorting, page, resetPage, setSorting],
  );

  return {
    limit,
    offset,
    search,
    setSearch,
    debouncedSearch,
    activeSort,
    store,
    nextPage,
    prevPage,
  };
}

function ActivityTableView<TData extends RowData>({
  table,
  rows,
  pagination,
  search,
  onSearchChange,
  filterLabel,
  filterPlaceholder,
  isLoading,
  isFetching,
  error,
  errorTitle,
  emptyEyebrow,
  emptyTitle,
  emptyDescription,
  filteredTitle,
  onRefresh,
  onNextPage,
  onPrevPage,
}: {
  table: ComicarrTable<TData>;
  rows: TData[];
  pagination?: PaginationMeta;
  search: string;
  onSearchChange: (value: string) => void;
  filterLabel: string;
  filterPlaceholder: string;
  isLoading: boolean;
  isFetching: boolean;
  error: Error | null;
  errorTitle: string;
  emptyEyebrow: string;
  emptyTitle: string;
  emptyDescription: string;
  filteredTitle: string;
  onRefresh: () => void;
  onNextPage: () => void;
  onPrevPage: () => void;
}) {
  const keepScroll = useHistoryScroll("list");
  return (
    <>
      <ActivityToolbar
        value={search}
        onChange={onSearchChange}
        label={filterLabel}
        placeholder={filterPlaceholder}
        isRefreshing={isFetching}
        onRefresh={onRefresh}
      />
      {isLoading && <LoadingRows />}
      {error && (
        <div className="px-8 py-4">
          <ErrorDisplay
            error={error}
            title={errorTitle}
            onRetry={onRefresh}
            isRetrying={isFetching}
          />
        </div>
      )}
      {!isLoading && !error && rows.length === 0 && (
        <div className="px-8 py-4">
          <EmptyState
            variant="custom"
            eyebrow={
              search
                ? t`${emptyEyebrow} · FILTERED`
                : t`${emptyEyebrow} · EMPTY`
            }
            title={search ? filteredTitle : emptyTitle}
            description={search ? t`Try a different filter.` : emptyDescription}
            action={
              pagination && pagination.offset > 0
                ? {
                    label: t`Previous`,
                    onClick: onPrevPage,
                    variant: "outline",
                  }
                : undefined
            }
          />
        </div>
      )}
      {!isLoading && !error && pagination && rows.length > 0 && (
        <div className="flex-1 min-h-0 flex flex-col">
          <div ref={keepScroll} className="flex-1 min-h-0 overflow-auto">
            <DataTable table={table} />
          </div>
          <DataTableServerPagination
            pagination={pagination}
            onNextPage={() => {
              keepScroll.toTop();
              onNextPage();
            }}
            onPrevPage={() => {
              keepScroll.toTop();
              onPrevPage();
            }}
          />
        </div>
      )}
    </>
  );
}

const queueColumnHelper = createColumnHelper<
  ComicarrTableFeatures,
  QueueItem
>();

function QueueView() {
  const {
    limit,
    offset,
    search,
    setSearch,
    debouncedSearch,
    activeSort,
    store,
    nextPage,
    prevPage,
  } = useActivityTable("updated");
  const { data, isLoading, isFetching, error, refetch } = useDownloadQueue({
    limit,
    offset,
    q: debouncedSearch,
    sort: activeSort.id,
    order: activeSort.desc ? "desc" : "asc",
  });
  const queue = data?.queue ?? [];
  const {
    mutateAsync: requeueDownload,
    isPending: isRequeuePending,
    variables: requeueItemId,
  } = useRequeueDownload();
  const { addToast } = useToast();
  const confirm = useConfirm();

  const handleRequeue = useCallback(
    async (item: QueueItem) => {
      if (
        !(await confirm({
          title: t`Requeue this failed direct download?`,
          description: t`Comicarr tries the download again.`,
          confirmLabel: t`Requeue`,
        }))
      ) {
        return;
      }

      try {
        await requeueDownload(item.ID);
        addToast({
          type: "success",
          message: t`Direct download requeued.`,
        });
      } catch (err) {
        addToast({
          type: "error",
          message:
            err instanceof ApiError && err.body?.code === "direct_downloads_off"
              ? t`Direct downloads are off. Turn them on in Settings to try this download again.`
              : err instanceof Error
                ? t`Unable to requeue direct download: ${ph({ error: err.message })}`
                : t`Unable to requeue direct download: Unknown error`,
        });
      }
    },
    [addToast, confirm, requeueDownload],
  );

  const columns = useMemo(
    () =>
      queueColumnHelper.columns([
        queueColumnHelper.accessor("series", {
          header: ({ column }) => (
            <DataTableSortHeader column={column} title={t`Series`} />
          ),
          cell: ({ row }) => {
            const content = (
              <>
                {row.original.series || "—"}
                {row.original.year && (
                  <span className="text-muted-foreground">
                    {" "}
                    ({row.original.year})
                  </span>
                )}
              </>
            );
            return row.original.comicid ? (
              <Link
                to={`/library/${row.original.comicid}`}
                className="font-medium underline-offset-2 hover:underline"
              >
                {content}
              </Link>
            ) : (
              <span className="font-medium">{content}</span>
            );
          },
        }),
        queueColumnHelper.accessor("filename", {
          id: "file",
          header: ({ column }) => (
            <DataTableSortHeader column={column} title={t`File`} />
          ),
          cell: ({ getValue }) => (
            <span className="mono-meta">{getValue() || "—"}</span>
          ),
        }),
        queueColumnHelper.accessor("site", {
          header: ({ column }) => (
            <DataTableSortHeader column={column} title={t`Site`} />
          ),
          cell: ({ getValue }) => (
            <span className="text-muted-foreground">{getValue() || "—"}</span>
          ),
        }),
        queueColumnHelper.accessor("status", {
          header: ({ column }) => (
            <DataTableSortHeader column={column} title={t`Status`} />
          ),
          cell: ({ getValue }) => <ActivityStatusBadge status={getValue()} />,
        }),
        queueColumnHelper.accessor("updated_date", {
          id: "updated",
          header: ({ column }) => (
            <DataTableSortHeader column={column} title={t`Updated`} />
          ),
          cell: ({ getValue }) => <RelativeTime value={getValue()} />,
        }),
        queueColumnHelper.display({
          id: "actions",
          header: t`Actions`,
          cell: ({ row }) => {
            const item = row.original;
            const isFailed = item.status.trim().toLowerCase() === "failed";
            if (!isFailed) return null;

            const isRequeueing = isRequeuePending && requeueItemId === item.ID;
            return (
              <Button
                variant="outline"
                size="compact"
                type="button"
                onClick={() => void handleRequeue(item)}
                disabled={isRequeueing}
                aria-label={
                  item.series || item.filename
                    ? t`Requeue ${ph({ name: item.series || item.filename })}`
                    : t`Requeue failed direct download`
                }
                title={t`Requeue this failed direct download after confirmation`}
              >
                {isRequeueing ? t`requeueing…` : t`requeue`}
              </Button>
            );
          },
        }),
      ]),
    [handleRequeue, isRequeuePending, requeueItemId],
  );

  const { table } = useTableState({
    data: queue,
    columns,
    store,
    manualSorting: true,
    enableSortingRemoval: false,
    getRowId: (row) => row.ID,
  });

  return (
    <ActivityTableView
      table={table}
      rows={queue}
      pagination={data?.pagination}
      search={search}
      onSearchChange={setSearch}
      filterLabel={t`Filter queue activity`}
      filterPlaceholder={t`Filter by series, file, site, or status…`}
      isLoading={isLoading}
      isFetching={isFetching}
      error={error}
      errorTitle={t`Unable to load download queue`}
      emptyEyebrow="QUEUE"
      emptyTitle={t`No active downloads`}
      emptyDescription={t`Queued and downloading direct downloads will appear here; failures stay visible for review.`}
      filteredTitle={t`No matching queue items`}
      onRefresh={() => void refetch()}
      onNextPage={nextPage}
      onPrevPage={prevPage}
    />
  );
}

const historyColumnHelper = createColumnHelper<
  ComicarrTableFeatures,
  HistoryItem
>();

function HistoryView() {
  const {
    limit,
    offset,
    search,
    setSearch,
    debouncedSearch,
    activeSort,
    store,
    nextPage,
    prevPage,
  } = useActivityTable("date");
  const { data, isLoading, isFetching, error, refetch } = useDownloadHistory({
    limit,
    offset,
    q: debouncedSearch,
    sort: activeSort.id,
    order: activeSort.desc ? "desc" : "asc",
  });
  const history = data?.history ?? [];

  const columns = useMemo(
    () =>
      historyColumnHelper.columns([
        historyColumnHelper.accessor("ComicName", {
          id: "series",
          header: ({ column }) => (
            <DataTableSortHeader column={column} title={t`Series`} />
          ),
          cell: ({ row }) =>
            row.original.ComicID ? (
              <Link
                to={`/library/${row.original.ComicID}`}
                className="font-medium underline-offset-2 hover:underline"
              >
                {row.original.ComicName || "—"}
              </Link>
            ) : (
              <span className="font-medium">
                {row.original.ComicName || "—"}
              </span>
            ),
        }),
        historyColumnHelper.accessor("Issue_Number", {
          id: "issue",
          header: ({ column }) => (
            <DataTableSortHeader column={column} title={t`Issue`} />
          ),
          cell: ({ getValue }) => (
            <span className="mono-meta">
              {getValue() ? `#${getValue()}` : "—"}
            </span>
          ),
        }),
        historyColumnHelper.accessor(PROVIDER_COLUMN, {
          id: "provider",
          header: ({ column }) => (
            <DataTableSortHeader column={column} title={t`Provider`} />
          ),
          cell: ({ getValue }) => (
            <span className="text-muted-foreground">{getValue() || "—"}</span>
          ),
        }),
        historyColumnHelper.accessor(STATUS_COLUMN, {
          id: "status",
          header: ({ column }) => (
            <DataTableSortHeader column={column} title={t`Status`} />
          ),
          cell: ({ getValue }) => <ActivityStatusBadge status={getValue()} />,
        }),
        historyColumnHelper.accessor("DateAdded", {
          id: "date",
          header: ({ column }) => (
            <DataTableSortHeader column={column} title={t`Date`} />
          ),
          cell: ({ getValue }) => <RelativeTime value={getValue()} />,
        }),
      ]),
    [],
  );

  const { table } = useTableState({
    data: history,
    columns,
    store,
    manualSorting: true,
    enableSortingRemoval: false,
    getRowId: (row) => encodeRowId([row.IssueID, row.Status, row.Provider]),
  });

  return (
    <ActivityTableView
      table={table}
      rows={history}
      pagination={data?.pagination}
      search={search}
      onSearchChange={setSearch}
      filterLabel={t`Filter download history`}
      filterPlaceholder={t`Filter by series, issue, provider, status, or file…`}
      isLoading={isLoading}
      isFetching={isFetching}
      error={error}
      errorTitle={t`Unable to load download history`}
      emptyEyebrow="HISTORY"
      emptyTitle={t`No download history`}
      emptyDescription={t`Download events will appear here.`}
      filteredTitle={t`No matching history`}
      onRefresh={() => void refetch()}
      onNextPage={nextPage}
      onPrevPage={prevPage}
    />
  );
}
