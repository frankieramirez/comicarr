import { ph, plural, t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { Link } from "react-router-dom";
import { CheckCircle2, Circle, XCircle } from "lucide-react";
import { Button, buttonVariants } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { useToast } from "@/components/ui/toast";
import {
  actionLabel,
  reasonDetailLine,
  resolutionProblemText,
  sentenceFor,
  severityOf,
  type AttentionCause,
  type BandAction,
  type TimelineEvent,
} from "@/components/activity/timeline";
import {
  BandBatchError,
  useActivityTimeline,
  useBandBatchResolution,
} from "@/hooks/useActivity";
import { getErrorMessage } from "@/lib/api";
import { ImportManuallyDialog } from "@/components/activity/attention/ImportManuallyDialog";
import { useState } from "react";
import {
  rejectionBreakdown,
  type SearchHistory,
} from "@/hooks/useIssueStoryDetails";
import { formatDate } from "@/lib/intl";

/** Actions the issue page can take in one click; the rest need a dialog. */
const ONE_CLICK: BandAction[] = ["retry", "search_again"];

const WHEN: Intl.DateTimeFormatOptions = {
  month: "short",
  day: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
};

function searchSummary(search: SearchHistory): string {
  const rejected = search.rejected_count;
  const accepted = search.accepted_count;
  return plural(search.total, {
    one: `# result, ${rejected} rejected, ${accepted} acceptable.`,
    other: `# results, ${rejected} rejected, ${accepted} acceptable.`,
  });
}

function when(iso: string): string {
  const date = new Date(iso.includes("T") ? iso : iso.replace(" ", "T"));
  return Number.isNaN(date.getTime()) ? iso : formatDate(date, WHEN);
}

function StepIcon({ event }: { event: TimelineEvent }) {
  if (
    severityOf(event.status) === "action_required" ||
    event.status === "failed"
  )
    return (
      <XCircle
        aria-label={t`Failed`}
        className="size-4 shrink-0"
        style={{ color: "var(--status-error)" }}
      />
    );
  if (event.status === "succeeded")
    return (
      <CheckCircle2
        aria-label={t`Done`}
        className="size-4 shrink-0"
        style={{ color: "var(--status-downloaded)" }}
      />
    );
  return (
    <Circle
      aria-label={event.status}
      className="size-4 shrink-0 text-muted-foreground"
    />
  );
}

export function IssueCauseActions({
  cause,
  label,
}: {
  cause: AttentionCause;
  label?: string;
}) {
  const resolve = useBandBatchResolution();
  const { addToast } = useToast();
  const [importing, setImporting] = useState(false);
  const canImport =
    cause.available_actions.includes("import") &&
    cause.release_keys.length === 1;
  const actions = ONE_CLICK.filter((action) =>
    cause.available_actions.includes(action),
  );
  return (
    <>
      {canImport && (
        <Button
          type="button"
          size="toolbar"
          variant="default"
          onClick={() => setImporting(true)}
        >
          <Trans>Import manually</Trans>
        </Button>
      )}
      {importing && (
        <ImportManuallyDialog
          releaseKey={cause.release_keys[0]}
          label={label}
          onClose={() => setImporting(false)}
        />
      )}
      {actions.map((action, index) => (
        <Button
          key={action}
          type="button"
          size="toolbar"
          variant={index === 0 && !canImport ? "default" : "outline"}
          disabled={resolve.isPending}
          onClick={async () => {
            try {
              await resolve.mutateAsync({
                releaseKeys: cause.release_keys,
                action,
              });
              addToast({
                type: "success",
                message:
                  action === "retry"
                    ? t`Retrying this issue.`
                    : t`Searching for this issue again.`,
              });
            } catch (err) {
              addToast({
                type: "error",
                message:
                  err instanceof BandBatchError && err.result.results[0]
                    ? resolutionProblemText(err.result.results[0])
                    : getErrorMessage(err),
              });
            }
          }}
        >
          {actionLabel(action)}
        </Button>
      ))}
    </>
  );
}

/**
 * "What happened" for one issue (v2 design 07): its activity, oldest
 * first, each step with a plain sentence, then the likely cause when the
 * issue is in Needs you.
 */
export default function IssueStory({
  issueId,
  cause,
  search,
}: {
  issueId: string;
  cause: AttentionCause | null;
  search?: SearchHistory | null;
}) {
  const timeline = useActivityTimeline({
    scope_type: "issue",
    scope_id: issueId,
  });
  const events = (timeline.data?.pages ?? [])
    .flatMap((page) => page.results)
    .slice()
    .reverse();
  const lastSearch = events.reduce<TimelineEvent["event_id"] | null>(
    (found, event) => (event.activity === "search" ? event.event_id : found),
    null,
  );
  const breakdown = rejectionBreakdown(search);

  return (
    <section aria-labelledby="issue-story" className="min-w-0">
      <h2
        id="issue-story"
        className="pb-4 text-[15px] font-semibold text-foreground"
      >
        <Trans>What happened</Trans>
      </h2>
      {timeline.isPending ? (
        <div className="space-y-3">
          <Skeleton className="h-10" />
          <Skeleton className="h-10" />
        </div>
      ) : events.length === 0 ? (
        <p className="text-[13px] text-muted-foreground">
          <Trans>
            Nothing has happened to this issue yet. Searches, downloads and
            imports show up here as they run.
          </Trans>
        </p>
      ) : (
        <ol className="space-y-5">
          {events.map((event) => {
            const line = reasonDetailLine(
              event.reason_code,
              event.reason_detail,
            );
            // The timeline lexicon is short; the server's attention copy
            // names this issue's own failure better than "something went
            // wrong".
            const summarised = event.event_id === lastSearch && !!search;
            const detail = summarised
              ? { ...line, detail: "" }
              : line.rawCode && cause?.base_reason === line.rawCode
                ? { ...line, phrase: cause.reason_phrase }
                : line;
            return (
              <li
                key={event.event_id}
                data-testid="issue-story-step"
                className="grid grid-cols-[16px_minmax(0,1fr)_auto] gap-x-3 gap-y-1"
              >
                <span className="pt-0.5">
                  <StepIcon event={event} />
                </span>
                <span className="text-sm text-foreground">
                  {sentenceFor(event)}
                </span>
                <time
                  dateTime={event.created_at}
                  className="font-mono text-xs whitespace-nowrap text-muted-foreground"
                >
                  {when(event.created_at)}
                </time>
                {summarised && search && (
                  <span
                    data-testid="issue-search-summary"
                    className="col-start-2 col-span-2 text-[13px] text-foreground-2"
                  >
                    <span className="block">{searchSummary(search)}</span>
                    {breakdown && (
                      <span className="block font-mono text-xs text-muted-foreground">
                        {breakdown}
                      </span>
                    )}
                  </span>
                )}
                {(detail.phrase || detail.detail) && (
                  <span className="col-start-2 col-span-2 text-[13px] text-foreground-2">
                    {detail.phrase && (
                      <span className="block">
                        {detail.phrase.charAt(0).toUpperCase() +
                          detail.phrase.slice(1)}
                        .
                      </span>
                    )}
                    {detail.detail && (
                      <span className="block break-all font-mono text-xs text-muted-foreground">
                        {detail.detail}
                      </span>
                    )}
                  </span>
                )}
              </li>
            );
          })}
        </ol>
      )}

      {cause && (
        <div
          data-testid="issue-likely-cause"
          className="mt-5 rounded-lg border border-border-strong bg-surface-1 p-4 sm:ms-7"
        >
          <div className="flex items-center gap-2 text-sm font-medium text-foreground">
            <span
              aria-hidden="true"
              className="size-1.5 rounded-full"
              style={{ background: "var(--status-error)" }}
            />
            {t`Likely cause: ${ph({ cause: cause.headline })}`}
          </div>
          {cause.hint && (
            <p className="mt-1.5 text-[13px] text-foreground-2">{cause.hint}</p>
          )}
          <div className="mt-3 flex flex-wrap gap-2">
            {cause.fix && (
              <Link
                to={cause.fix.href}
                className={buttonVariants({
                  variant: "outline",
                  size: "toolbar",
                })}
              >
                {cause.fix.label}
              </Link>
            )}
            <Link
              to="/activity/attention"
              className={buttonVariants({ variant: "ghost", size: "toolbar" })}
            >
              <Trans>More options in Needs you</Trans>
            </Link>
          </div>
        </div>
      )}
    </section>
  );
}
