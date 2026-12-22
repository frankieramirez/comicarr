import * as React from "react";
import { cn } from "@/lib/utils";

type BadgeVariant =
  | "default"
  | "secondary"
  | "outline"
  | "active"
  | "paused"
  | "ended"
  | "error"
  | "wanted"
  | "downloaded"
  | "skipped";

export interface BadgeProps extends React.HTMLAttributes<HTMLSpanElement> {
  variant?: BadgeVariant;
}

const Badge = React.forwardRef<HTMLSpanElement, BadgeProps>(
  ({ className, variant = "default", ...props }, ref) => {
    const variants: Record<BadgeVariant, string> = {
      default: "border border-border-strong text-muted-foreground",
      secondary: "bg-secondary text-secondary-foreground",
      outline: "border border-input bg-background text-foreground",
      active: "bg-[var(--status-active-bg)] text-foreground",
      paused: "bg-[var(--status-paused-bg)] text-foreground",
      ended: "bg-[var(--status-ended-bg)] text-foreground",
      error: "bg-[var(--status-error-bg)] text-foreground",
      wanted: "bg-[var(--status-wanted-bg)] text-foreground",
      downloaded: "bg-[var(--status-downloaded-bg)] text-foreground",
      skipped: "bg-[var(--status-skipped-bg)] text-foreground",
    };

    return (
      <span
        ref={ref}
        className={cn(
          "inline-flex items-center rounded-md px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-[0.04em]",
          variants[variant],
          className,
        )}
        {...props}
      />
    );
  },
);
Badge.displayName = "Badge";

export { Badge };
