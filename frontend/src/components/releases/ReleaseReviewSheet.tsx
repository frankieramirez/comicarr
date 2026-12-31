import { ph, plural, t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { Component, createRef, useState, type ReactNode } from "react";
import {
  Ban,
  CheckCircle2,
  Download,
  LoaderCircle,
  RefreshCw,
  SearchX,
  ShieldAlert,
  TimerOff,
  TriangleAlert,
  XCircle,
} from "lucide-react";
import { cn } from "@/lib/utils";
import { TONE_FILL, TONE_TEXT, type Tone } from "@/lib/tone";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import {
  isInteractiveSessionExpired,
  isInteractiveSessionGone,
  useGrabInteractiveCandidate,
  useInteractiveSearch,
} from "@/hooks/useInteractiveSearch";
import { getErrorMessage } from "@/lib/api";
import { explainSearchError } from "@/lib/routeReasons";
import type {
  InteractiveGrabResult,
  InteractiveProviderFailure,
  InteractiveReleaseCandidate,
  InteractiveSatisfiedIssue,
  ReleaseReviewIssue,
} from "@/types";
import { formatBytes, formatDate } from "@/lib/intl";

interface ReleaseReviewSheetProps {
  issue: ReleaseReviewIssue | null;
  sessionId: string | null;
  startPending: boolean;
  startError: unknown;
  onRetry: () => void;
  onClose: () => void;
  onGrabbed: (result: InteractiveGrabResult) => void;
}

const FAILURE_LABELS = (): Record<string, string> => ({
  connection_error: t`Couldn't connect`,
  timeout: t`Timed out`,
  request_error: t`Provider error`,
  temporarily_blocked: t`Paused after recent failures`,
  unsupported_provider: t`Not supported here`,
  search_busy: t`Another search is running`,
  collection_failed: t`Search failed`,
});

interface ProviderFailureGroup {
  code: string;
  detail: string;
  providers: string[];
}

/**
 * One card per distinct problem, not per request. Providers that fail the
 * same way (every indexer behind one unreachable Prowlarr) share a card.
 */
function groupProviderFailures(
  failures: InteractiveProviderFailure[],
): ProviderFailureGroup[] {
  const groups = new Map<string, ProviderFailureGroup>();
  for (const failure of failures) {
    const key = `${failure.code}\u0000${failure.detail}`;
    const group = groups.get(key) ?? {
      code: failure.code,
      detail: failure.detail,
      providers: [],
    };
    if (!group.providers.includes(failure.provider)) {
      group.providers.push(failure.provider);
    }
    groups.set(key, group);
  }
  return [...groups.values()];
}

function providerList(providers: string[]) {
  if (providers.length <= 3) return providers.join(", ");
  const shown = providers.slice(0, 2).join(", ");
  return plural(providers.length - 2, {
    one: `${shown} and # more`,
    other: `${shown} and # more`,
  });
}

function verdictLabel(candidate: InteractiveReleaseCandidate) {
  if (candidate.verdict.accepted) return t`Ready`;
  if (candidate.verdict.overrideable) return t`Review needed`;
  if (candidate.verdict.status === "blocked") return t`Blocked`;
  if (candidate.verdict.status === "error") return t`Match failed`;
  return t`Not a match`;
}

function verdictTone(candidate: InteractiveReleaseCandidate): Tone {
  if (candidate.verdict.accepted) return "active";
  if (candidate.verdict.overrideable) return "paused";
  if (candidate.verdict.status === "blocked") return "error";
  return "muted";
}

function VerdictIcon({
  candidate,
}: {
  candidate: InteractiveReleaseCandidate;
}) {
  if (candidate.verdict.accepted)
    return <CheckCircle2 className="size-3" aria-hidden="true" />;
  if (candidate.verdict.overrideable)
    return <ShieldAlert className="size-3" aria-hidden="true" />;
  if (candidate.verdict.status === "blocked")
    return <Ban className="size-3" aria-hidden="true" />;
  return <XCircle className="size-3" aria-hidden="true" />;
}

function VerdictPill({
  candidate,
}: {
  candidate: InteractiveReleaseCandidate;
}) {
  return (
    <span className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-full border px-2 py-1 text-[11px] font-medium text-foreground-2">
      <span className={TONE_TEXT[verdictTone(candidate)]}>
        <VerdictIcon candidate={candidate} />
      </span>
      {verdictLabel(candidate)}
    </span>
  );
}

function formatSize(value: number | null) {
  if (!value || value < 1) return t`size unknown`;
  return formatBytes(value);
}

function formatPublished(value: string | null) {
  if (!value) return t`date unknown`;
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return t`date unknown`;
  return formatDate(date, {
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
}

function formatSatisfies(
  satisfies: InteractiveSatisfiedIssue[] | undefined,
): string | null {
  if (!satisfies?.length) return null;
  const numbers = satisfies
    .map((item) => String(item.issue_number ?? "").trim())
    .filter(Boolean);
  if (numbers.length === 0) return null;
  if (numbers.length === 1) return `#${numbers[0]}`;
  const numeric = numbers.map((value) => Number(value));
  const contiguous =
    numeric.every((value) => Number.isFinite(value)) &&
    numeric.every(
      (value, index) => index === 0 || value === numeric[index - 1] + 1,
    );
  if (contiguous) {
    return `#${numbers[0]}–#${numbers[numbers.length - 1]}`;
  }
  return numbers.map((value) => `#${value}`).join(", ");
}

function CandidateFacts({
  candidate,
}: {
  candidate: InteractiveReleaseCandidate;
}) {
  const metrics = Object.entries(candidate.candidate.metrics ?? {});
  const coverage = formatSatisfies(candidate.satisfies);
  return (
    <div className="flex flex-wrap gap-x-3 gap-y-1 font-mono text-[10px] tabular-nums text-muted-foreground">
      <span>{candidate.candidate.provider}</span>
      <span>{candidate.candidate.source_kind.toUpperCase()}</span>
      <span>{formatSize(candidate.candidate.size_bytes)}</span>
      <span>{formatPublished(candidate.candidate.published_at)}</span>
      {candidate.candidate.pack ? (
        <span>
          <Trans>pack</Trans>
        </span>
      ) : null}
      {coverage ? (
        <span>
          <Trans>covers {coverage}</Trans>
        </span>
      ) : null}
      {metrics.slice(0, 3).map(([key, value]) => (
        <span key={key}>
          {value} {key}
        </span>
      ))}
    </div>
  );
}

function CandidateReason({
  candidate,
}: {
  candidate: InteractiveReleaseCandidate;
}) {
  const reasons = candidate.verdict.reasons ?? [];
  return (
    <div className="mt-3 space-y-2 border-t border-border pt-3 text-xs leading-relaxed text-muted-foreground">
      {reasons.length > 0 ? (
        reasons.map((reason) => (
          <div key={reason.code}>
            <div className="text-foreground">{reason.message}</div>
            <div className="mt-0.5 font-mono text-[10px]">{reason.code}</div>
          </div>
        ))
      ) : (
        <div>
          <Trans>No matcher explanation was returned.</Trans>
        </div>
      )}
    </div>
  );
}

function IssueContext({
  issue,
  expiresAt,
}: {
  issue: ReleaseReviewIssue;
  expiresAt?: string;
}) {
  const isSeries = issue.scope === "series";
  const number = issue.IssueNumber ?? issue.Issue_Number ?? "—";
  const name = issue.ComicName ?? issue.ReleaseComicName ?? t`Tracked issue`;
  const missingCount = issue.missingCount ?? 0;
  const missingLabel = issue.unfiltered
    ? plural(missingCount, {
        one: "Unfiltered · # missing issue",
        other: "Unfiltered · # missing issues",
      })
    : plural(missingCount, {
        one: "# missing issue",
        other: "# missing issues",
      });
  const issueStatus = issue.Status ?? t`Tracked`;
  const until = expiresAt ? formatPublished(expiresAt) : null;
  return (
    <div className="flex min-w-0 items-center gap-3">
      <div
        className="grid size-12 shrink-0 place-items-center rounded-control border font-mono text-sm font-semibold"
        style={{
          borderColor: "var(--border)",
          background: "color-mix(in oklab, var(--primary) 9%, var(--card))",
          color: "var(--primary)",
        }}
        aria-hidden="true"
      >
        {isSeries ? t`Series` : `#${number}`}
      </div>
      <div className="min-w-0">
        <div className="truncate text-sm font-semibold">{name}</div>
        <div className="mt-1 truncate mono-label">
          {isSeries
            ? missingLabel
            : issue.annual
              ? t`Annual · ${issueStatus}`
              : t`Issue · ${issueStatus}`}
          {until ? t` · available until ${until}` : ""}
        </div>
      </div>
    </div>
  );
}

function ConfirmationDialog({
  candidate,
  sessionId,
  onClose,
  onGrabbed,
}: {
  candidate: InteractiveReleaseCandidate;
  sessionId: string;
  onClose: () => void;
  onGrabbed: (result: InteractiveGrabResult) => void;
}) {
  const [acknowledged, setAcknowledged] = useState(false);
  const grab = useGrabInteractiveCandidate();
  const needsOverride =
    candidate.verdict.overrideable && !candidate.verdict.accepted;
  const submit = async () => {
    try {
      const result = await grab.mutateAsync({
        sessionId,
        candidateId: candidate.candidate_id,
        override: needsOverride,
      });
      onGrabbed(result);
    } catch (ignored) {
      void ignored;
    }
  };
  return (
    <Dialog open onOpenChange={(open) => (!open ? onClose() : undefined)}>
      <DialogContent className="max-h-[90svh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>
            {needsOverride
              ? t`Override and grab this release?`
              : t`Grab this release?`}
          </DialogTitle>
          <DialogDescription>
            <Trans>
              Comicarr will re-check the item, provider, duplicate state, and
              download route before handoff.
            </Trans>
          </DialogDescription>
        </DialogHeader>
        <div className="rounded-md border border-border bg-secondary/30 p-3">
          <VerdictPill candidate={candidate} />
          <div className="mt-3 break-words text-sm font-semibold leading-snug">
            {candidate.candidate.title}
          </div>
          <div className="mt-2">
            <CandidateFacts candidate={candidate} />
          </div>
          <CandidateReason candidate={candidate} />
        </div>
        {needsOverride ? (
          <label className="flex cursor-pointer items-start gap-3 rounded-md border border-status-paused/45 p-3 text-sm">
            <input
              type="checkbox"
              checked={acknowledged}
              onChange={(event) => setAcknowledged(event.target.checked)}
              className="mt-0.5 accent-[var(--primary)]"
            />
            <span>
              <strong>
                <Trans>Override this match-policy rejection</Trans>
              </strong>
              <span className="mt-1 block text-xs text-muted-foreground">
                <Trans>
                  I reviewed the matcher explanation. Safety blocks still cannot
                  be overridden.
                </Trans>
              </span>
            </span>
          </label>
        ) : null}
        {grab.error ? (
          <div role="alert" className="text-sm text-status-error">
            {isInteractiveSessionExpired(grab.error)
              ? t`This search session has expired, so its results can no longer be grabbed. Close this dialog and start a new search.`
              : explainSearchError(getErrorMessage(grab.error))}
          </div>
        ) : null}
        <DialogFooter>
          <Button variant="outline" onClick={onClose} disabled={grab.isPending}>
            <Trans>Cancel</Trans>
          </Button>
          <Button
            onClick={() => void submit()}
            disabled={grab.isPending || (needsOverride && !acknowledged)}
          >
            {grab.isPending ? (
              <LoaderCircle className="animate-spin motion-reduce:animate-none" />
            ) : (
              <Download />
            )}
            {grab.isPending ? t`Checking and handing off…` : t`Confirm grab`}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** The p-4 of the scrolling results, in pixels. */
const LIST_PADDING = 16;

interface HeldRow {
  row: Element;
  top: number;
}

/**
 * The scrolling results. A provider that answers late can add rows above the
 * ones already shown, and a pack moves up when it covers one more issue. The
 * row under the pointer, the focused one, or else the first one in a scrolled
 * list stays where it was. Where the list is too short to scroll that far,
 * empty room fills the difference until the pointer leaves.
 */
class SteadyResults extends Component<{ children: ReactNode }> {
  root = createRef<HTMLDivElement>();

  getSnapshotBeforeUpdate(): HeldRow | null {
    const root = this.root.current;
    if (!root) return null;
    const view = root.getBoundingClientRect();
    const inView = (row: Element | null) => {
      const place = row?.getBoundingClientRect();
      return place && place.bottom >= view.top && place.top <= view.bottom;
    };
    const used =
      root.querySelector("button:hover") ?? root.querySelector("button:focus");
    const rows = root.scrollTop > 0 ? root.querySelectorAll("button") : [];
    const row = [used, ...rows].find(inView) ?? used;
    return row ? { row, top: row.getBoundingClientRect().top } : null;
  }

  componentDidUpdate(_props: unknown, _state: unknown, held: HeldRow | null) {
    const root = this.root.current;
    if (!root) return;
    this.clearRoom();
    if (!held || !root.contains(held.row)) return;
    const wanted =
      root.scrollTop + held.row.getBoundingClientRect().top - held.top;
    root.scrollTop = wanted;
    const missing = wanted - root.scrollTop;
    if (missing <= -1) {
      root.style.paddingTop = `${LIST_PADDING - missing}px`;
    } else if (missing >= 1) {
      const end = root.lastElementChild?.getBoundingClientRect().bottom ?? 0;
      const unused = root.getBoundingClientRect().bottom - LIST_PADDING - end;
      root.style.paddingBottom = `${LIST_PADDING + Math.max(0, unused) + missing}px`;
      root.scrollTop = wanted;
    }
  }

  clearRoom = () => {
    this.root.current?.style.removeProperty("padding-top");
    this.root.current?.style.removeProperty("padding-bottom");
  };

  render() {
    return (
      <div
        ref={this.root}
        onPointerLeave={this.clearRoom}
        className="min-h-0 flex-1 overflow-y-auto overscroll-contain p-4 [overflow-anchor:none]"
      >
        {this.props.children}
      </div>
    );
  }
}

export function ReleaseReviewSheet({
  issue,
  sessionId,
  startPending,
  startError,
  onRetry,
  onClose,
  onGrabbed,
}: ReleaseReviewSheetProps) {
  const session = useInteractiveSearch(sessionId);
  const data = session.data;
  const candidates = data?.candidates ?? [];
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [confirmation, setConfirmation] =
    useState<InteractiveReleaseCandidate | null>(null);

  const isSeries = issue?.scope === "series";
  // A later issue can bring a better release, so nothing is chosen for the
  // person until a series search is done.
  const suggested =
    isSeries && data?.state !== "complete"
      ? undefined
      : (candidates.find((candidate) => candidate.state === "available") ??
        candidates[0]);
  const selected =
    candidates.find((candidate) => candidate.candidate_id === selectedId) ??
    suggested ??
    null;
  // Later results can sort above this one: keep the choice that is on screen.
  if (selected?.state === "available" && selected.candidate_id !== selectedId) {
    setSelectedId(selected.candidate_id);
  }
  const expired = isInteractiveSessionExpired(session.error);
  const gone = isInteractiveSessionGone(session.error);
  const active =
    !gone &&
    (startPending || data?.state === "queued" || data?.state === "running");
  const displayError = startError ?? session.error;
  const canGrab = Boolean(
    !gone &&
    selected &&
    selected.state === "available" &&
    (selected.verdict.accepted || selected.verdict.overrideable),
  );

  const ended = expired || Boolean(displayError);
  const empty = candidates.length === 0;
  const endedClass = cn(
    "grid place-items-center text-center",
    empty ? "min-h-52" : "mb-4",
  );

  return (
    <>
      <Sheet
        open={Boolean(issue)}
        onOpenChange={(open, details) =>
          !open && issue && details.reason !== "none" ? onClose() : undefined
        }
      >
        <SheetContent className="flex h-full w-full flex-col gap-0 overflow-hidden p-0 sm:max-w-xl">
          <SheetHeader className="shrink-0 border-b border-border p-5 pe-12 text-start">
            <SheetTitle>
              <Trans>Review releases</Trans>
            </SheetTitle>
            <SheetDescription>
              {isSeries
                ? t`Choose a release for this series. A pack can cover several missing issues at once. Nothing downloads until you confirm.`
                : t`Choose one result for this issue. Nothing downloads until you confirm.`}
            </SheetDescription>
            {issue ? (
              <div className="pt-2">
                <IssueContext issue={issue} expiresAt={data?.expires_at} />
              </div>
            ) : null}
          </SheetHeader>

          <div
            className="flex min-h-9 shrink-0 items-center gap-2 border-b border-border bg-secondary/30 px-5 py-2 font-mono text-[10px] text-muted-foreground"
            role="status"
            aria-live="polite"
          >
            {active ? (
              <LoaderCircle
                className="size-3 animate-spin motion-reduce:animate-none"
                aria-hidden="true"
              />
            ) : data?.state === "failed" || displayError ? (
              <TriangleAlert
                className="size-3 text-status-error"
                aria-hidden="true"
              />
            ) : (
              <CheckCircle2
                className="size-3 text-status-active"
                aria-hidden="true"
              />
            )}
            {startPending
              ? t`Starting provider search…`
              : expired
                ? t`Search session expired`
                : active && data
                  ? isSeries
                    ? data.progress.current_provider
                      ? t`${ph({ done: data.progress.provider_completed })} of ${ph({ total: data.progress.provider_total })} searches done · asking ${ph({ provider: data.progress.current_provider })}`
                      : t`${ph({ done: data.progress.provider_completed })} of ${ph({ total: data.progress.provider_total })} searches done`
                    : data.progress.current_provider
                      ? t`${ph({ done: data.progress.provider_completed })} of ${ph({ total: data.progress.provider_total })} providers complete · ${ph({ provider: data.progress.current_provider })}`
                      : t`${ph({ done: data.progress.provider_completed })} of ${ph({ total: data.progress.provider_total })} providers complete`
                  : data?.state === "failed"
                    ? t`Provider search stopped before completion`
                    : data
                      ? isSeries
                        ? t`${ph({ done: data.progress.provider_completed })} searches done · ${ph({ candidate_count: data.candidate_count })} candidates`
                        : t`${ph({ provider_completed: data.progress.provider_completed })} providers checked · ${ph({ candidate_count: data.candidate_count })} candidates`
                      : displayError
                        ? t`Provider search could not start`
                        : t`Preparing search…`}
          </div>

          <SteadyResults>
            {expired ? (
              <div className={endedClass}>
                <div className="max-w-sm">
                  <TimerOff
                    className="mx-auto size-6 text-muted-foreground"
                    aria-hidden="true"
                  />
                  <h3 className="mt-3 text-sm font-semibold">
                    <Trans>Search timed out</Trans>
                  </h3>
                  <p
                    role="alert"
                    className="mt-1 text-sm text-muted-foreground"
                  >
                    {!empty
                      ? t`This search session expired. These are the results found until then, but they can no longer be grabbed. Start a new search to get fresh results.`
                      : isSeries
                        ? t`This search session expired before it finished. Start a new search, or search for a single issue instead — it completes faster.`
                        : t`This search session expired. Start a new search to get fresh results.`}
                  </p>
                  <Button className="mt-4" variant="outline" onClick={onRetry}>
                    <RefreshCw /> <Trans>Start a new search</Trans>
                  </Button>
                </div>
              </div>
            ) : displayError ? (
              <div className={endedClass}>
                <div className="max-w-sm">
                  <TriangleAlert
                    className="mx-auto size-6 text-status-error"
                    aria-hidden="true"
                  />
                  <h3 className="mt-3 text-sm font-semibold">
                    <Trans>Search unavailable</Trans>
                  </h3>
                  <p
                    role="alert"
                    className="mt-1 text-sm text-muted-foreground"
                  >
                    {explainSearchError(getErrorMessage(displayError))}
                  </p>
                  <Button className="mt-4" variant="outline" onClick={onRetry}>
                    <RefreshCw /> <Trans>Retry search</Trans>
                  </Button>
                </div>
              </div>
            ) : null}
            {empty && ended ? null : empty && active ? (
              <div className="space-y-2" aria-label={t`Searching providers`}>
                {[0, 1, 2].map((item) => (
                  <div
                    key={item}
                    className="h-20 animate-pulse rounded-md border border-border bg-secondary/30 motion-reduce:animate-none"
                  />
                ))}
              </div>
            ) : empty ? (
              <div className="grid min-h-52 place-items-center text-center">
                <div className="max-w-sm">
                  <SearchX
                    className="mx-auto size-6 text-muted-foreground"
                    aria-hidden="true"
                  />
                  <h3 className="mt-3 text-sm font-semibold">
                    <Trans>No release candidates found</Trans>
                  </h3>
                  <p className="mt-1 text-sm text-muted-foreground">
                    <Trans>
                      Try again later or review provider failures below.
                    </Trans>
                  </p>
                  <Button className="mt-4" variant="outline" onClick={onRetry}>
                    <RefreshCw /> <Trans>Search again</Trans>
                  </Button>
                </div>
              </div>
            ) : (
              <div className="space-y-2">
                {candidates.map((candidate) => {
                  const isSelected =
                    candidate.candidate_id === selected?.candidate_id;
                  return (
                    <button
                      key={candidate.candidate_id}
                      type="button"
                      onClick={() => setSelectedId(candidate.candidate_id)}
                      className="relative w-full overflow-hidden rounded-md border p-3 ps-5 text-start transition-colors hover:bg-secondary/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                      style={{
                        borderColor: isSelected
                          ? "var(--primary)"
                          : "var(--border)",
                      }}
                      aria-pressed={isSelected}
                    >
                      <span
                        className={cn(
                          "absolute inset-y-0 start-0 w-1",
                          TONE_FILL[verdictTone(candidate)],
                        )}
                      />
                      <span className="flex items-start gap-3">
                        <span className="min-w-0 flex-1">
                          <span className="block truncate text-sm font-medium">
                            {candidate.candidate.title}
                          </span>
                          <span className="mt-1 block">
                            <CandidateFacts candidate={candidate} />
                          </span>
                        </span>
                        <VerdictPill candidate={candidate} />
                      </span>
                      {isSelected ? (
                        <CandidateReason candidate={candidate} />
                      ) : null}
                    </button>
                  );
                })}
              </div>
            )}

            {data?.provider_failures.length ? (
              <section
                className="mt-5 border-t border-border pt-4"
                aria-labelledby="provider-failures-title"
              >
                <h3 id="provider-failures-title" className="mono-label">
                  <Trans>Provider failures</Trans>
                </h3>
                <div className="mt-2 space-y-2">
                  {groupProviderFailures(data.provider_failures).map(
                    (group) => (
                      <div
                        key={`${group.code}-${group.detail}`}
                        className="rounded-md border border-border p-3 text-xs"
                      >
                        <div className="flex items-center gap-2 font-medium">
                          <XCircle
                            className="size-3 shrink-0 text-status-error"
                            aria-hidden="true"
                          />
                          <span title={group.providers.join(", ")}>
                            {providerList(group.providers)}
                          </span>
                        </div>
                        <div className="mt-1 text-muted-foreground">
                          {group.detail}
                        </div>
                        <div className="mt-1 font-mono text-[10px] text-muted-foreground">
                          {FAILURE_LABELS()[group.code] ?? group.code}
                          {group.providers.length > 1
                            ? plural(group.providers.length, {
                                one: " · # provider",
                                other: " · # providers",
                              })
                            : null}
                        </div>
                      </div>
                    ),
                  )}
                </div>
              </section>
            ) : null}
          </SteadyResults>

          <div className="shrink-0 border-t border-border bg-card p-4">
            <Button
              className="w-full sm:w-auto"
              disabled={!canGrab}
              onClick={() => (selected ? setConfirmation(selected) : undefined)}
            >
              <Download aria-hidden="true" />
              {selected?.verdict.overrideable && !selected.verdict.accepted
                ? t`Review override`
                : t`Review grab`}
            </Button>
            {selected && !gone && !canGrab ? (
              <p className="mt-2 text-xs text-muted-foreground">
                <Trans>
                  This candidate cannot be grabbed. Select a ready or
                  overrideable result.
                </Trans>
              </p>
            ) : null}
          </div>
        </SheetContent>
      </Sheet>
      {confirmation && sessionId ? (
        <ConfirmationDialog
          candidate={confirmation}
          sessionId={sessionId}
          onClose={() => setConfirmation(null)}
          onGrabbed={(result) => {
            setConfirmation(null);
            onGrabbed(result);
          }}
        />
      ) : null}
    </>
  );
}
