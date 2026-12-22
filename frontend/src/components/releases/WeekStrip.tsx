import { t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { cn } from "@/lib/utils";
import { TONE_FILL } from "@/lib/tone";
import type { UpcomingIssue } from "@/types";
import { releaseDay, releaseState } from "@/lib/releaseState";
import { isoDay, parseDay, weekDays } from "@/lib/releaseWeek";
import { formatDate } from "@/lib/intl";

/**
 * Seven days of the shown week with a count and one dash per release,
 * colored by where that release stands. A glance answers "what lands when".
 */

const MAX_DASHES = 8;
const WEEKDAY: Intl.DateTimeFormatOptions = { weekday: "short" };

export default function WeekStrip({
  issues,
  start,
  today = new Date(),
  searchPaused = null,
}: {
  issues: UpcomingIssue[];
  /** ISO Sunday that opens the shown week. */
  start: string;
  today?: Date;
  /** The setup gap that stops every search, so dashes match the rows. */
  searchPaused?: string | null;
}) {
  const todayKey = isoDay(today);

  return (
    <div
      className="grid grid-cols-7 gap-1 rounded-lg border border-border-subtle bg-surface-1 p-1"
      aria-label={t`Releases by day this week`}
      role="group"
    >
      {weekDays(start).map((key) => {
        const date = parseDay(key);
        const landing = issues.filter((issue) => releaseDay(issue) === key);
        const isToday = key === todayKey;
        return (
          <div
            key={key}
            className={`min-w-0 rounded-md px-3 py-2.5 max-sm:px-1.5 ${
              isToday ? "border border-border-strong bg-surface-2" : ""
            }`}
          >
            <div className="flex items-baseline justify-between gap-2 text-[13px]">
              <span
                className={isToday ? "text-foreground" : "text-foreground-2"}
              >
                {formatDate(date, WEEKDAY)}{" "}
                <span className="font-mono text-xs text-muted-foreground">
                  {date.getDate()}
                </span>
              </span>
              {isToday ? (
                <span className="text-[11px] text-foreground-2 max-md:hidden">
                  <Trans>Today</Trans>
                </span>
              ) : landing.length > 0 ? (
                <span className="font-mono text-xs text-muted-foreground max-md:hidden">
                  {landing.length}
                </span>
              ) : null}
            </div>
            <div className="mt-2 flex h-1 gap-1" aria-hidden="true">
              {landing.slice(0, MAX_DASHES).map((issue) => (
                <span
                  key={issue.IssueID}
                  className={cn(
                    "h-1 w-3 rounded-full",
                    TONE_FILL[
                      releaseState(issue, todayKey, today, searchPaused).tone
                    ],
                  )}
                />
              ))}
            </div>
          </div>
        );
      })}
    </div>
  );
}
