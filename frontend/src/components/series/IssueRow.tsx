import { memo } from "react";
import { t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { Search } from "lucide-react";
import { Link } from "react-router-dom";
import { Badge } from "@/components/ui/badge";
import { Checkbox } from "@/components/ui/checkbox";
import IssueStatusMenu from "@/components/series/IssueStatusMenu";
import { ShelfChip } from "@/components/shelf/ShelfChip";
import type { ShelfSheetTarget } from "@/components/shelf/ShelfSheet";
import type { StartInteractiveSearchInput } from "@/hooks/useInteractiveSearch";
import { displayComicDate, pickComicDate } from "@/lib/format";
import {
  getLedgerKind,
  getSeparateIntent,
  interactiveSearchLabel,
  isIssueNotWanted,
  issueFallbackLabel,
  issueLabel,
  issueRowKey,
  ISSUE_GRID_COLS,
  LEDGER_KIND_LABEL,
  MID_COL,
  SEARCH_COL,
  SELECT_COL,
  toReleaseReviewIssue,
  WIDE_COL,
} from "@/lib/issueLedger";
import type { Issue, ReleaseReviewIssue, SettableIssueStatus } from "@/types";

/** The volume a manga chapter is in; "~" marks an estimate. */
function MangaHoldingVolume({ issue }: { issue: Issue }) {
  if (!issue.holdingVolume) return <>—</>;
  return issue.holdingEstimated ? (
    <span title={t`Estimated: MangaDex doesn't list this volume's chapters`}>
      ~{issue.holdingVolume}
    </span>
  ) : (
    <>{issue.holdingVolume}</>
  );
}

/** What every row of one series shares. */
export interface IssueRowContext {
  comicId: string;
  seriesName: string;
  isManga: boolean;
  /** The manga view names each chapter's volume where a comic shows its arc. */
  showVolume: boolean;
  canSearch: boolean;
  bulkPending: boolean;
  onToggle: (rowKey: string) => void;
  onSetStatus: (issue: Issue, status: SettableIssueStatus) => void;
  onOpenShelf: (target: ShelfSheetTarget) => void;
  onReview: (
    issue: ReleaseReviewIssue,
    target: StartInteractiveSearchInput,
  ) => Promise<void>;
}

interface IssueRowProps extends IssueRowContext {
  issue: Issue;
  selected: boolean;
  /** The status being saved for this issue, shown before the answer is here. */
  pendingStatus: SettableIssueStatus | undefined;
  /** Print copies on the shelf; null when issues have no shelf control. */
  shelfCount: number | null;
}

/**
 * One issue of a series. Memoised, so its props must keep their identity
 * between renders of the page.
 */
const IssueRow = memo(function IssueRow({
  selected,
  onToggle,
  ...cells
}: IssueRowProps) {
  const { issue, bulkPending } = cells;
  const rowLabel =
    (issue.name ?? issue.IssueName) ||
    issueFallbackLabel(issue, issue.number ?? issue.Issue_Number);
  return (
    <div
      role="row"
      className={`group/row grid ${ISSUE_GRID_COLS} min-h-9 items-center gap-3 border-b border-border-subtle mx-8 px-2 py-1 text-[13px] transition-colors hover:bg-surface-1`}
    >
      <div role="cell" className={SELECT_COL}>
        <Checkbox
          checked={selected}
          onCheckedChange={() => onToggle(issueRowKey(issue))}
          aria-label={t`Select ${rowLabel}`}
          disabled={!(issue.id ?? issue.IssueID) || bulkPending}
        />
      </div>
      <IssueCells {...cells} />
    </div>
  );
});

/** The rest of the row, which ticking it leaves alone. */
const IssueCells = memo(function IssueCells({
  issue,
  shelfCount,
  comicId,
  seriesName,
  isManga,
  showVolume,
  canSearch,
  pendingStatus,
  bulkPending,
  onSetStatus,
  onOpenShelf,
  onReview,
}: Omit<IssueRowProps, "selected" | "onToggle">) {
  const issueId = issue.id ?? issue.IssueID;
  const issueNumber = issue.number ?? issue.Issue_Number;
  const issueName = issue.name ?? issue.IssueName;
  const issueDate = pickComicDate(
    issue.releaseDate,
    issue.ReleaseDate,
    issue.issueDate,
    issue.IssueDate,
  );
  const status = issueLabel(issue);
  const separateIntent = getSeparateIntent(issue);
  const ledgerKind = getLedgerKind(issue, isManga);
  const holdingVolume = issue.holdingVolume;
  const rowLabel = issueName || issueFallbackLabel(issue, issueNumber);
  return (
    <>
      <div role="cell" className={WIDE_COL}>
        {ledgerKind && <Badge>{LEDGER_KIND_LABEL()[ledgerKind]}</Badge>}
      </div>
      <div role="cell" className="font-mono text-muted-foreground">
        #{String(issueNumber ?? "").padStart(2, "0")}
      </div>
      <div role="cell" className="min-w-0 truncate" data-grid-title="">
        {ledgerKind ? (
          <Badge data-testid="phone-row-id" className="me-1.5 @[952px]:hidden">
            {LEDGER_KIND_LABEL()[ledgerKind]}
          </Badge>
        ) : null}
        <Link
          to={`/library/${comicId}/issue/${issueId}`}
          className="underline-offset-2 hover:underline"
        >
          {issueName || issueFallbackLabel(issue, issueNumber)}
        </Link>
      </div>
      <div
        role="cell"
        className={`text-muted-foreground ${WIDE_COL} truncate text-[11px]`}
      >
        {showVolume ? <MangaHoldingVolume issue={issue} /> : issue.Arc || "—"}
      </div>
      <div
        role="cell"
        className={`text-muted-foreground ${MID_COL} font-mono text-[10px]`}
      >
        {displayComicDate(issueDate)}
      </div>
      <div
        role="cell"
        className="flex min-w-0 flex-wrap items-center gap-1.5"
        data-grid-status=""
      >
        <IssueStatusMenu
          current={pendingStatus ?? status}
          label={t`Change status for ${rowLabel}`}
          disabled={!issueId || bulkPending}
          saving={pendingStatus !== undefined}
          onSelect={(next) => onSetStatus(issue, next)}
        />
        {shelfCount !== null && issueId ? (
          <ShelfChip
            count={shelfCount}
            label={rowLabel}
            onClick={() =>
              onOpenShelf({
                item: {
                  ComicID: comicId,
                  ItemID: String(issueId),
                },
                title: `${seriesName} #${issueNumber ?? ""}`,
              })
            }
          />
        ) : null}
        {isIssueNotWanted(issue) && !pendingStatus && issueId && (
          <button
            type="button"
            className="rounded-control px-1.5 text-[12px] text-foreground-2 underline-offset-2 opacity-0 transition-opacity hover:text-foreground hover:underline focus-visible:opacity-100 group-hover/row:opacity-100 max-md:opacity-100 pointer-coarse:opacity-100 @max-[640px]:group-data-selecting/issues:hidden"
            aria-label={t`Want ${rowLabel}`}
            disabled={bulkPending}
            onClick={(event) => {
              // This button goes away. The status menu beside it takes focus.
              event.currentTarget.parentElement
                ?.querySelector("button")
                ?.focus({ preventScroll: true });
              onSetStatus(issue, "Wanted");
            }}
          >
            <Trans>Want</Trans>
          </button>
        )}
        {issue.covered && holdingVolume && (
          <span
            className="text-[11px] text-foreground-2"
            data-testid="covered-by-volume"
          >
            <Trans>in vol {holdingVolume}</Trans>
          </span>
        )}
        {separateIntent && (
          <span className="font-mono text-[9px] lowercase text-muted-foreground">
            <Trans>intent: {separateIntent}</Trans>
          </span>
        )}
      </div>
      <div role="cell" className={`flex justify-end ${SEARCH_COL}`}>
        {canSearch && (
          <button
            type="button"
            className="inline-flex size-7 items-center justify-center rounded-control transition-colors hover:bg-secondary/50 text-muted-foreground"
            aria-label={interactiveSearchLabel(issue)}
            title={t`Interactive Search`}
            disabled={!issueId}
            onClick={() =>
              void onReview(toReleaseReviewIssue(issue, seriesName), {
                entityType: issue.annual ? "annual" : "issue",
                entityId: String(issueId ?? ""),
              })
            }
          >
            <Search className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        )}
      </div>
    </>
  );
});

export default IssueRow;
