import { t } from "@lingui/core/macro";
import { cn } from "@/lib/utils";
interface ConfidenceBadgeProps {
  confidence: number | null;
  showLabel?: boolean;
}

/**
 * Match confidence as a short meter plus its number. The bar carries the
 * reading; color only separates a strong guess from one worth checking.
 */
export default function ConfidenceBadge({
  confidence,
  showLabel = true,
}: ConfidenceBadgeProps) {
  if (confidence === null || confidence === undefined) {
    return <span className="mono-meta">{showLabel ? t`Unknown` : "?"}</span>;
  }

  const pct = Math.max(0, Math.min(100, confidence));
  const fill =
    pct >= 80
      ? "bg-status-active"
      : pct >= 50
        ? "bg-foreground-2"
        : "bg-status-paused";

  return (
    <span
      className="inline-flex items-center gap-2"
      title={t`${pct}% match confidence`}
    >
      <span
        aria-hidden="true"
        className="relative h-1 w-10 overflow-hidden rounded-full bg-surface-3"
      >
        <span
          className={cn("absolute inset-y-0 start-0 rounded-full", fill)}
          style={{ width: `${pct}%` }}
        />
      </span>
      <span className="font-mono text-[11px] tabular-nums text-foreground-2">
        {showLabel ? `${confidence}%` : confidence}
      </span>
    </span>
  );
}
