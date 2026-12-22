import { TONE_FILL, type Tone } from "@/lib/tone";
import { cn } from "@/lib/utils";

interface StatusDotProps {
  tone: Tone;
  /** Names the state when no visible text does. Without it the dot is decoration. */
  label?: string;
  className?: string;
}

/** The 6px status dot that sits before plain text. */
export function StatusDot({ tone, label, className }: StatusDotProps) {
  return (
    <span
      data-testid="status-dot"
      role={label ? "img" : undefined}
      aria-label={label}
      aria-hidden={label ? undefined : true}
      className={cn(
        "inline-block size-1.5 shrink-0 rounded-full",
        TONE_FILL[tone],
        className,
      )}
    />
  );
}
