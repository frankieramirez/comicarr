import { t } from "@lingui/core/macro";
import { isInFlightStatus, isOwnedStatus } from "@/lib/issueStatus";
import type { Issue, ReleaseReviewIssue } from "@/types";

function getIssueStatus(issue: Issue): string {
  return issue.displayState ?? issue.status ?? issue.Status ?? t`Unknown`;
}

export function isIssueOwned(issue: Issue): boolean {
  if (typeof issue.owned === "boolean") return issue.owned;
  return isOwnedStatus(getIssueStatus(issue));
}

export function isIssueInFlight(issue: Issue): boolean {
  if (typeof issue.inFlight === "boolean") return issue.inFlight;
  return isInFlightStatus(getIssueStatus(issue));
}

function isIssueMissing(issue: Issue): boolean {
  if (typeof issue.missing === "boolean") return issue.missing;
  return !isIssueOwned(issue) && !isIssueInFlight(issue);
}

function isIssueMonitored(issue: Issue): boolean {
  if (typeof issue.monitored === "boolean") return issue.monitored;
  const intent = issue.acquisitionIntent?.toLowerCase();
  return intent !== "skipped" && intent !== "ignored";
}

/** Missing, and auto-search goes after it: what the Wanted page lists. */
export function isIssueWanted(issue: Issue): boolean {
  return isIssueMissing(issue) && isIssueMonitored(issue);
}

/** Missing, but skipped or ignored: auto-search leaves it alone. */
export function isIssueNotWanted(issue: Issue): boolean {
  return isIssueMissing(issue) && !isIssueMonitored(issue);
}

/**
 * The ledger's word for an issue. "Missing" is the projection's name for a
 * wanted issue with no explicit intent; on screen it is simply Wanted, the
 * word the chips, Wanted page and dashboard use.
 */
export function issueLabel(issue: Issue): string {
  const status = getIssueStatus(issue);
  return status === "Missing" ? t`Wanted` : status;
}

type LedgerKind = "annual" | "chapter" | "volume";

function hasLedgerNumber(value?: string | number | null): boolean {
  return value !== null && value !== undefined && String(value).trim() !== "";
}

/**
 * What a ledger row actually is, read off the row rather than the series.
 *
 * Chapter wins over volume because a chapter number is the more specific
 * claim: a MangaDex chapter row also carries the volume that contains it,
 * while a volume row has no chapter number to offer.
 *
 * A ComicVine manga writes neither: it models the English volumes as the
 * series' issues, so the volume lands in Issue_Number and VolumeNumber stays
 * null. On a manga ledger a bare number is therefore a volume, which is why
 * this needs the content kind — on a comic ledger the same row is an issue.
 */
export function getLedgerKind(
  issue: Issue,
  isManga: boolean,
): LedgerKind | null {
  if (issue.annual) return "annual";
  if (hasLedgerNumber(issue.chapterNumber)) return "chapter";
  if (hasLedgerNumber(issue.volumeNumber)) return "volume";
  if (isManga && hasLedgerNumber(issue.number ?? issue.Issue_Number)) {
    return "volume";
  }
  return null;
}

export const LEDGER_KIND_LABEL = (): Record<LedgerKind, string> => ({
  annual: t`Annual`,
  chapter: t`Chapter`,
  volume: t`Volume`,
});

export function getSeparateIntent(issue: Issue): string | null {
  const intent = issue.acquisitionIntent?.toLowerCase();
  if (!intent || intent === "policy" || issue.intentExplicit === false) {
    return null;
  }
  return getIssueStatus(issue).toLowerCase() === intent ? null : intent;
}

/** "Issue 12" / "Annual 3", or just the kind when there is no number. */
export function issueFallbackLabel(
  issue: Issue,
  number?: string | null,
): string {
  if (!number) return issue.annual ? t`Annual` : t`Issue`;
  return issue.annual ? t`Annual ${number}` : t`Issue ${number}`;
}

// The list's own width picks the columns, not the viewport's: the sidebar and
// browser zoom both narrow it. All eight need 952px with their gutters. From
// 640px the type and arc columns go, and below that only the phone columns stay.
export const ISSUE_GRID_COLS =
  "grid-cols-[42px_minmax(0,1fr)_auto_36px] @max-[640px]:group-data-selecting/issues:grid-cols-[28px_42px_minmax(0,1fr)_auto_0px] @[640px]:grid-cols-[28px_42px_minmax(0,1fr)_80px_190px_36px] @[952px]:grid-cols-[28px_72px_42px_minmax(0,1fr)_130px_110px_190px_36px]";
export const MID_COL = "@max-[640px]:hidden";
/** The tick boxes: a narrow list shows them once Select is pressed. */
export const SELECT_COL =
  "flex items-center @max-[640px]:not-group-data-selecting/issues:hidden";
/** The release search makes room for them there, and keeps the row's height. */
export const SEARCH_COL = "@max-[640px]:group-data-selecting/issues:invisible";
export const WIDE_COL = "@max-[952px]:hidden";

export function issueRowKey(
  issue: Partial<Pick<Issue, "annual" | "id" | "IssueID">>,
): string {
  return `${issue.annual ? "annual" : "issue"}:${issue.id ?? issue.IssueID}`;
}

export function toReleaseReviewIssue(
  issue: Issue,
  seriesName: string,
): ReleaseReviewIssue {
  return {
    IssueNumber: issue.number ?? issue.Issue_Number,
    Issue_Number: issue.Issue_Number,
    ComicName: issue.ComicName ?? issue.comicName ?? seriesName,
    Status: issue.Status ?? issue.status,
    annual: Boolean(issue.annual),
  };
}

export function interactiveSearchLabel(issue: Issue): string {
  const issueName = issue.name ?? issue.IssueName;
  const issueNumber = issue.number ?? issue.Issue_Number;
  const name = issueName || issueFallbackLabel(issue, issueNumber);
  return t`Interactive Search for ${name}`;
}
