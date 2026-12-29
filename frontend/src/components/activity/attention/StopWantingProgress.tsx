import { t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { Button } from "@/components/ui/button";
import { Callout } from "@/components/ui/callout";
import type { BandBatchProgress } from "@/hooks/useActivity";
import { cn } from "@/lib/utils";

/** How far a stop-wanting run over many issues is. */
export function StopWantingProgress({
  progress,
  onStop,
  className,
}: {
  progress: BandBatchProgress;
  onStop: () => void;
  className?: string;
}) {
  const { done, total, stopping } = progress;
  return (
    <Callout
      // The count changes several times a second; the toast announces the end.
      aria-live="off"
      className={cn("px-3.5 py-3 text-[13px]", className)}
      data-testid="stop-wanting-progress"
    >
      <div className="flex items-center justify-between gap-3">
        <p>
          <Trans>
            Stop wanting: {done} of {total} issues done. You can leave this
            page, but keep this tab open.
          </Trans>
        </p>
        <Button
          variant="outline"
          size="compact"
          type="button"
          disabled={stopping}
          onClick={onStop}
        >
          <Trans>Stop</Trans>
        </Button>
      </div>
      <div
        role="progressbar"
        aria-label={t`Stop wanting`}
        aria-valuemin={0}
        aria-valuemax={total}
        aria-valuenow={done}
        className="mt-2 h-1 overflow-hidden rounded-full bg-surface-3"
      >
        <div
          className="h-full rounded-full bg-in-flight"
          style={{ width: `${Math.max(2, Math.round((done / total) * 100))}%` }}
        />
      </div>
    </Callout>
  );
}
