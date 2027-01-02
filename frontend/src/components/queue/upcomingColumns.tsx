import { ph, t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { useMemo } from "react";
import { createColumnHelper } from "@tanstack/react-table";
import {
  CircleDot,
  Download,
  FileText,
  MoreHorizontal,
  Wrench,
  X,
} from "lucide-react";
import { StatusDot } from "@/components/ui/status-dot";
import KindBadge from "@/components/ui/KindBadge";
import { Button, buttonVariants } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { cn } from "@/lib/utils";
import { Checkbox } from "@/components/ui/checkbox";
import { Link } from "react-router-dom";
import { CoverCell } from "@/components/data-table/cells/CoverCell";
import {
  type ComicarrTableFeatures,
  getIsAllSelected,
  toggleAllSelected,
} from "@/components/data-table/useTableState";
import {
  IssueButton,
  IssueMenuItem,
  LandedAgo,
} from "@/components/queue/liveCells";
import { useToast } from "@/components/ui/toast";
import { useQueueIssue, useUnqueueIssue } from "@/hooks/useSeries";
import { getErrorMessage } from "@/lib/api";
import { releaseNumber, releaseState } from "@/lib/releaseState";
import { isoDay } from "@/lib/releaseWeek";
import type { UpcomingIssue } from "@/types";

const columnHelper = createColumnHelper<ComicarrTableFeatures, UpcomingIssue>();

/**
 * Columns for the Upcoming table. The table instance itself lives in
 * `ReleasesPage`'s `MyReleasesView`, which owns selection because it renders
 * `BulkActionBar` as a sibling; the columns live here so the page and the
 * selection tests drive the same select column (#395).
 */
export function useUpcomingColumns(
  onReview?: (issue: UpcomingIssue) => void,
  today: string = isoDay(new Date()),
  /** Needs attention base reason to the one place that fixes it. */
  fixes?: Readonly<Record<string, { label: string; href: string }>>,
  /** The setup gap that stops every search ("no indexer"), if there is one. */
  searchPaused: string | null = null,
) {
  // New columns render every row again, so only what seldom changes may make
  // them. What moves with the clock or a press is read in its own cell.
  const { mutateAsync: queueIssue } = useQueueIssue();
  const { mutateAsync: unqueueIssue } = useUnqueueIssue();
  const { addToast } = useToast();

  return useMemo(() => {
    return columnHelper.columns([
      columnHelper.display({
        id: "select",
        header: ({ table }) => (
          <Checkbox
            aria-label={t`Select all rows`}
            checked={getIsAllSelected(table)}
            onCheckedChange={(value) => toggleAllSelected(table, !!value)}
          />
        ),
        cell: ({ row }) => (
          <Checkbox
            aria-label={t`Select ${ph({ series: row.original.ComicName ?? "" })}`}
            checked={row.getIsSelected()}
            onCheckedChange={(value) => row.toggleSelected(!!value)}
            onClick={(e) => e.stopPropagation()}
          />
        ),
        size: 40,
      }),
      columnHelper.display({
        id: "cover",
        header: "",
        cell: ({ row }) => (
          <div className="[&>div]:h-9 [&>div]:w-[26px] [&>div]:rounded-[3px]">
            <CoverCell comicId={row.original.ComicID} />
          </div>
        ),
        size: 44,
        enableSorting: false,
      }),
      columnHelper.accessor("ComicName", {
        header: t`Series`,
        cell: ({ row }) => (
          // On phones the zero width keeps a long name from widening the
          // table past the screen and pushing the row menu off it, so the
          // name truncates in whatever space is left.
          <div className="flex min-w-0 items-center gap-2 max-md:w-0 max-md:min-w-full">
            <Link
              to={`/library/${row.original.ComicID}`}
              className="truncate text-sm font-medium text-foreground hover:underline underline-offset-2"
              onClick={(event) => event.stopPropagation()}
            >
              {row.original.ComicName}
            </Link>
            {row.original.ContentType && (
              <KindBadge
                kind={row.original.ContentType}
                className="shrink-0 max-md:hidden"
              />
            )}
          </div>
        ),
        enableSorting: false,
        // With the zero-width name above, the full width sends every spare
        // pixel to the name instead of spreading it across the columns.
        meta: { cellClassName: "max-md:w-full" },
      }),
      columnHelper.display({
        id: "IssueNumber",
        header: t`Issue`,
        cell: ({ row }) => (
          <span className="whitespace-nowrap font-mono text-[13px] text-foreground">
            {releaseNumber(row.original)}
          </span>
        ),
        size: 90,
      }),
      columnHelper.accessor((row) => row.Publisher ?? "", {
        id: "Publisher",
        header: t`Publisher`,
        cell: ({ getValue }) => (
          <span className="block max-w-[180px] truncate text-[13px] text-foreground-2">
            {getValue() || "—"}
          </span>
        ),
        enableSorting: false,
      }),
      columnHelper.display({
        id: "Status",
        header: () => (
          <span className="max-md:sr-only">
            <Trans>Status</Trans>
          </span>
        ),
        cell: ({ row }) => {
          const state = releaseState(
            row.original,
            today,
            undefined,
            searchPaused,
          );
          return (
            <span className="inline-flex min-w-0 items-center gap-2 whitespace-nowrap text-[13px]">
              <StatusDot tone={state.tone} />
              {/* Phones keep only the dot; the label stays for screen readers. */}
              <span className="text-foreground max-md:sr-only">
                {state.label}
              </span>
              {state.progress != null && (
                <span
                  role="progressbar"
                  aria-label={`${state.label} ${state.progress}%`}
                  aria-valuemin={0}
                  aria-valuemax={100}
                  aria-valuenow={state.progress}
                  className="inline-flex items-center gap-2 max-md:hidden"
                >
                  <span className="h-1 w-14 overflow-hidden rounded-full bg-surface-3">
                    <span
                      className="block h-full rounded-full bg-in-flight"
                      style={{
                        width: `${Math.max(2, state.progress)}%`,
                      }}
                    />
                  </span>
                  <span className="font-mono text-xs text-muted-foreground">
                    {state.progress}%
                  </span>
                </span>
              )}
              {state.bucket === "needs_you" && !state.setupBlocked ? (
                <Link
                  to={`/library/${row.original.ComicID}/issue/${row.original.IssueID}`}
                  className="text-muted-foreground hover:text-foreground hover:underline underline-offset-2 max-md:hidden"
                  onClick={(event) => event.stopPropagation()}
                >
                  <Trans>· see why</Trans>
                </Link>
              ) : state.detail ? (
                <span className="font-mono text-xs text-muted-foreground max-md:hidden">
                  {state.bucket === "downloaded" ? (
                    <LandedAgo at={row.original.downloaded_at} />
                  ) : (
                    state.detail
                  )}
                </span>
              ) : null}
            </span>
          );
        },
      }),
      columnHelper.display({
        id: "actions",
        header: () => (
          <span className="sr-only">
            <Trans>Actions</Trans>
          </span>
        ),
        cell: ({ row }) => {
          const issue = row.original;
          const status = issue.Status?.toLowerCase();
          const issueId = issue.IssueID;
          const fix =
            issue.attention && issue.attention_reason
              ? fixes?.[issue.attention_reason]
              : undefined;
          // A pull-list row can arrive before the series refresh creates its
          // issue; without an IssueID there is nothing to search, and the
          // button used to do nothing at all.
          const canReview =
            status === "wanted" && !!onReview && !!issueId && !searchPaused;
          const canSkip = status === "wanted";
          const canWant =
            status === "skipped" ||
            (status !== "wanted" &&
              status !== "downloaded" &&
              status !== "snatched");
          const review = () => onReview?.(issue);
          // Names the issue: several can be on their way, and the answer may
          // come when another page is open.
          const reportMutationError = (err: unknown) => {
            addToast({
              type: "error",
              title: `${issue.ComicName ?? ""} ${releaseNumber(issue)}`,
              message: getErrorMessage(err),
            });
          };
          const skip = () =>
            unqueueIssue(issueId).then(
              () => addToast({ type: "success", message: t`1 issue skipped` }),
              reportMutationError,
            );
          const want = () =>
            queueIssue(issueId).then(
              () => addToast({ type: "success", message: t`1 issue queued` }),
              reportMutationError,
            );
          const issueHref = issueId
            ? `/library/${issue.ComicID}/issue/${issueId}`
            : null;

          return (
            <div className="flex items-center justify-end gap-1">
              {/* Desktop: the actions sit on the row, brightening on hover. */}
              <div className="flex items-center justify-end gap-1 opacity-70 transition-opacity group-hover/row:opacity-100 focus-within:opacity-100 max-md:hidden">
                {fix && (
                  <Button
                    size="compact"
                    variant="outline"
                    asChild
                    className="opacity-100"
                  >
                    <Link
                      to={fix.href}
                      onClick={(event) => event.stopPropagation()}
                    >
                      {fix.label}
                    </Link>
                  </Button>
                )}
                {canReview && (
                  <Button
                    size="compact"
                    variant="ghost"
                    onClick={(event) => {
                      event.stopPropagation();
                      review();
                    }}
                    className="text-foreground-2"
                  >
                    <CircleDot />
                    <Trans>Review releases</Trans>
                  </Button>
                )}
                {canSkip && (
                  <IssueButton
                    issueId={issueId}
                    size="compact"
                    variant="ghost"
                    onClick={(event) => {
                      event.stopPropagation();
                      skip();
                    }}
                    className="text-foreground-2"
                  >
                    <X />
                    <Trans>Skip</Trans>
                  </IssueButton>
                )}
                {canWant && (
                  <IssueButton
                    issueId={issueId}
                    size="compact"
                    variant="ghost"
                    onClick={(event) => {
                      event.stopPropagation();
                      want();
                    }}
                    className="text-foreground-2"
                  >
                    <Download />
                    <Trans>Want</Trans>
                  </IssueButton>
                )}
              </div>
              {/* Phones have no room for a row of buttons, so the same
                  actions, plus a way into the issue, live in one menu (#1508). */}
              <DropdownMenu>
                <DropdownMenuTrigger
                  aria-label={t`Actions for ${ph({ series: issue.ComicName ?? "" })} ${ph({ release: releaseNumber(issue) })}`}
                  className={cn(
                    buttonVariants({ variant: "ghost", size: "icon" }),
                    "text-foreground-2 md:hidden",
                  )}
                >
                  <MoreHorizontal />
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end">
                  {fix && (
                    <DropdownMenuItem render={<Link to={fix.href} />}>
                      <Wrench />
                      {fix.label}
                    </DropdownMenuItem>
                  )}
                  {canReview && (
                    <DropdownMenuItem onClick={review}>
                      <CircleDot />
                      <Trans>Review releases</Trans>
                    </DropdownMenuItem>
                  )}
                  {canWant && (
                    <IssueMenuItem issueId={issueId} onClick={want}>
                      <Download />
                      <Trans>Want</Trans>
                    </IssueMenuItem>
                  )}
                  {canSkip && (
                    <IssueMenuItem issueId={issueId} onClick={skip}>
                      <X />
                      <Trans>Skip</Trans>
                    </IssueMenuItem>
                  )}
                  {issueHref && (
                    <DropdownMenuItem render={<Link to={issueHref} />}>
                      <FileText />
                      <Trans>Open issue</Trans>
                    </DropdownMenuItem>
                  )}
                </DropdownMenuContent>
              </DropdownMenu>
            </div>
          );
        },
      }),
    ]);
  }, [
    addToast,
    fixes,
    onReview,
    queueIssue,
    searchPaused,
    today,
    unqueueIssue,
  ]);
}
