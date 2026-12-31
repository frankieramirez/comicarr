import { ph, plural, t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { FolderCheck, LoaderCircle, Search, TriangleAlert } from "lucide-react";
import type { ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { Callout } from "@/components/ui/callout";
import {
  useResumeAfterImport,
  useSeriesFolders,
  useWantedPacing,
  type SeriesFolders,
} from "@/hooks/useImportPause";
import { formatNumber } from "@/lib/intl";
import { everyLabel } from "@/lib/wantedPacing";
import type { WantedPacing } from "@/types";

function wantedLine(pacing: WantedPacing | null | undefined): string {
  if (!pacing) {
    return t`Comicarr will search for your Wanted issues, a few at a time.`;
  }
  if (pacing.total === 0) {
    return t`No issues are Wanted, so nothing will be searched for.`;
  }
  return plural(pacing.total, {
    one: "Comicarr will search for # Wanted issue.",
    other: "Comicarr will search for up to # Wanted issues.",
  });
}

function paceLine(pacing: WantedPacing): string {
  const days = pacing.new_issue_days;
  const every = everyLabel(pacing.search_interval_minutes);
  return plural(pacing.older_search_days, {
    one: `Not all at once: issues added in the last ${days} days get a search ${every}. Older ones take turns, each about once a day.`,
    other: `Not all at once: issues added in the last ${days} days get a search ${every}. Older ones take turns, each about every # days.`,
  });
}

function FoldersLine({
  folders,
  checking,
}: {
  folders: SeriesFolders | undefined;
  checking: boolean;
}) {
  if (checking) {
    return (
      <p className="flex items-start gap-2" role="status">
        <LoaderCircle className="mt-0.5 size-3.5 shrink-0 animate-spin" />
        <Trans>Looking for your series folders…</Trans>
      </p>
    );
  }
  if (folders && folders.missing > 0) {
    return (
      <Callout
        tone="warning"
        className="flex items-start gap-2 rounded-md p-2.5 text-xs"
      >
        <TriangleAlert className="mt-0.5 size-3.5 shrink-0" />
        <div className="min-w-0 space-y-1">
          <p className="font-medium">
            {plural(folders.total, {
              one: `${ph({ missing: formatNumber(folders.missing) })} of # series folder is not visible to Comicarr.`,
              other: `${ph({ missing: formatNumber(folders.missing) })} of # series folders are not visible to Comicarr.`,
            })}
          </p>
          {folders.example && (
            <p className="font-mono text-[11px] break-all">{folders.example}</p>
          )}
          <p>
            <Trans>
              Their comics can count as missing and be downloaded again. First
              mount your comics at the path they had in Mylar3 and restart
              Comicarr.
            </Trans>
          </p>
        </div>
      </Callout>
    );
  }
  if (!folders || folders.checked < folders.total) {
    return (
      <Callout
        tone="warning"
        className="flex items-start gap-2 rounded-md p-2.5 text-xs"
      >
        <TriangleAlert className="mt-0.5 size-3.5 shrink-0" />
        <p>
          <Trans>
            Comicarr could not check your series folders. Make sure your comics
            are at the path they had in Mylar3. Otherwise they can count as
            missing and be downloaded again.
          </Trans>
        </p>
      </Callout>
    );
  }
  if (folders.total === 0) return null;
  return (
    <p className="flex items-start gap-2">
      <FolderCheck className="mt-0.5 size-3.5 shrink-0 text-status-active" />
      {plural(folders.total, {
        one: "The series folder with your comics was found.",
        other: "All # series folders with comics were found.",
      })}
    </p>
  );
}

/**
 * What happens after a Mylar3 import once automatic work resumes, and the
 * button that resumes it. The import pauses that work so that a person sees
 * this first; the wizard's last page and Settings > Acquisition both show it.
 */
export default function ImportPauseReview({
  place,
  onResumed,
  secondary,
}: {
  place: "wizard" | "settings";
  onResumed: () => void;
  /** What stands beside the button, such as "Not now". */
  secondary?: ReactNode;
}) {
  const wanted = useWantedPacing();
  const folders = useSeriesFolders();
  const { resume, isPending, done, error } = useResumeAfterImport(
    place,
    onResumed,
  );
  const looking = wanted.isPending || folders.isFetching;

  return (
    <div className="flex flex-col gap-3" data-testid="import-pause-review">
      <div className="flex flex-col gap-2.5 text-xs leading-relaxed text-foreground-2">
        {!wanted.isPending && (
          <div className="flex items-start gap-2">
            <Search
              aria-hidden="true"
              className="mt-0.5 size-3.5 shrink-0 text-muted-foreground"
            />
            <div>
              <p className="text-foreground">{wantedLine(wanted.data)}</p>
              {wanted.data && wanted.data.total > 0 && (
                <>
                  <p>{paceLine(wanted.data)}</p>
                  <p>
                    <Trans>
                      With RSS on, all of them are also compared with the new
                      releases of your indexers.
                    </Trans>
                  </p>
                </>
              )}
            </div>
          </div>
        )}
        <FoldersLine folders={folders.data} checking={folders.isFetching} />
      </div>
      {error && (
        <Callout tone="error" className="rounded-md p-2.5 text-xs">
          {error.message}
        </Callout>
      )}
      <div className="flex flex-wrap items-center justify-between gap-2 border-t pt-3">
        {secondary ?? <span />}
        <Button
          type="button"
          size="toolbar"
          className="px-3.5 font-semibold"
          onClick={resume}
          disabled={looking || isPending || done}
        >
          {isPending && <LoaderCircle className="animate-spin" />}
          {folders.data && folders.data.missing > 0 ? (
            <Trans>Resume anyway</Trans>
          ) : (
            <Trans>Resume</Trans>
          )}
        </Button>
      </div>
    </div>
  );
}
