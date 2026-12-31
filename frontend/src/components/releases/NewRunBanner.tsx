import { useState } from "react";
import { ph, plural, t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { Plus } from "lucide-react";
import { Link } from "react-router-dom";
import { Button, buttonVariants } from "@/components/ui/button";
import { useToast } from "@/components/ui/toast";
import { useIsMobile } from "@/hooks/use-mobile";
import { useAnswerNewRun, useNewRuns, type NewRun } from "@/hooks/useNewRuns";
import { getErrorMessage } from "@/lib/api";
import { formatDay } from "@/lib/releaseWeek";
import { cn } from "@/lib/utils";

/** So many of several runs show at first. A phone shows how many there are, so the list below keeps its room. */
const SHOWN = 2;
const SHOWN_ON_PHONE = 0;

/**
 * New runs of followed series. A restart with a new #1 is another series on
 * ComicVine, so the followed run gets no more issues. This tells about it and
 * offers it; nothing is added until someone presses Add.
 */
export default function NewRunBanner({
  seriesId,
  enabled = true,
  className,
}: {
  /** On the page of the followed series: only its new runs. */
  seriesId?: string;
  enabled?: boolean;
  className?: string;
}) {
  const [all, setAll] = useState(false);
  const { data } = useNewRuns(seriesId, enabled);
  const add = useAnswerNewRun("add");
  const hide = useAnswerNewRun("hide");
  const isMobile = useIsMobile();
  const { addToast } = useToast();
  const runs = enabled ? (data?.runs ?? []) : [];
  if (runs.length === 0) return null;

  const only = runs.length === 1;
  const atFirst = only ? 1 : isMobile ? SHOWN_ON_PHONE : SHOWN;
  const shown = all ? runs : runs.slice(0, atFirst);
  const busy = add.isPending || hide.isPending;
  const wants = data?.wants && runs.some((run) => run.comic_id);

  const answer = async (run: NewRun, title: string, kind: "add" | "hide") => {
    try {
      const result = await (kind === "add" ? add : hide).mutateAsync(run.key);
      addToast(
        kind === "hide"
          ? {
              type: "success",
              title: t`${title} is hidden`,
              description: t`Search still finds it if you change your mind.`,
            }
          : {
              type: "success",
              title: t`Adding ${ph({ COMIC: title })}`,
              description: result.want_queued
                ? t`Its issues will be marked Wanted once the series is added.`
                : t`The series is being added to your library.`,
            },
      );
    } catch (error) {
      addToast({ type: "error", message: getErrorMessage(error) });
    }
  };

  return (
    <section
      aria-label={t`New runs`}
      data-testid="new-runs"
      className={cn(
        "flex flex-col rounded-lg border border-border-subtle bg-surface-1",
        className,
      )}
    >
      {!only && (
        <div className="flex shrink-0 items-center gap-4 px-4 py-2.5">
          <div className="min-w-0 flex-1">
            <p className="text-sm text-foreground">
              {plural(runs.length, {
                one: "# new run of series you follow",
                other: "# new runs of series you follow",
              })}
            </p>
            {shown.length > 0 && (
              <p className="mt-0.5 text-[13px] text-foreground-2">
                <Trans>The runs in your library do not get their issues.</Trans>{" "}
                {wants && <Trans>Add marks them all Wanted.</Trans>}
              </p>
            )}
          </div>
          {runs.length > atFirst && (
            <Button
              type="button"
              variant="ghost"
              size="compact"
              aria-expanded={all}
              onClick={() => setAll(!all)}
            >
              {all ? t`Show fewer` : t`Show all`}
            </Button>
          )}
        </div>
      )}
      <ul
        className={cn(
          "min-h-0",
          !only && "divide-y divide-border-subtle overflow-y-auto",
          !only && shown.length > 0 && "border-t border-border-subtle",
        )}
      >
        {shown.map((run) => {
          const title = `${run.name} (${run.year})`;
          const followed = `${run.follows.name} (${run.follows.year})`;
          const first = `#${run.issue} · ${formatDay(run.date, true)}`;
          return (
            <li
              key={run.key}
              className={cn(
                "flex items-center gap-x-4 gap-y-2 px-4",
                only ? "flex-wrap py-3" : "py-2",
              )}
            >
              <div className={cn("min-w-0 flex-1", only && "basis-64")}>
                <p
                  className={
                    only
                      ? "text-sm text-foreground"
                      : "truncate text-[13px] text-foreground"
                  }
                >
                  {only
                    ? t`${title} is a new run of a series you follow`
                    : title}
                </p>
                <p
                  className={cn(
                    "mt-0.5 text-[13px] text-foreground-2",
                    !only && "truncate",
                  )}
                >
                  {only ? (
                    <>
                      {first}.{" "}
                      {seriesId ? (
                        <Trans>This series does not get its issues.</Trans>
                      ) : (
                        <Trans>
                          <Link
                            to={`/library/${run.follows.comic_id}`}
                            className="text-foreground hover:underline"
                          >
                            {followed}
                          </Link>{" "}
                          does not get its issues.
                        </Trans>
                      )}{" "}
                      {wants && <Trans>Add marks them all Wanted.</Trans>}
                    </>
                  ) : (
                    first
                  )}
                </p>
              </div>
              <div className="ms-auto flex shrink-0 items-center gap-2">
                <Button
                  type="button"
                  variant="ghost"
                  size="compact"
                  aria-label={t`Hide ${title}`}
                  disabled={busy}
                  onClick={() => void answer(run, title, "hide")}
                >
                  <Trans>Hide</Trans>
                </Button>
                {run.comic_id ? (
                  <Button
                    type="button"
                    variant="outline"
                    size="compact"
                    aria-label={t`Add ${ph({ COMIC: title })}`}
                    disabled={busy}
                    onClick={() => void answer(run, title, "add")}
                  >
                    <Plus />
                    <Trans>Add</Trans>
                  </Button>
                ) : (
                  // The source gave no ComicVine id (Metron never does), so
                  // the series has to be picked from a search.
                  <Link
                    to={`/search?${new URLSearchParams({ q: run.name, type: "comic" })}`}
                    aria-label={t`Add ${ph({ COMIC: title })}`}
                    className={cn(
                      buttonVariants({ variant: "outline", size: "compact" }),
                    )}
                  >
                    <Plus />
                    <Trans>Add</Trans>
                  </Link>
                )}
              </div>
            </li>
          );
        })}
      </ul>
    </section>
  );
}
