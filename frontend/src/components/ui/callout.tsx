import * as React from "react";
import { cn } from "@/lib/utils";

const TONE = {
  error: {
    role: "alert" as const,
    className:
      "bg-status-error-bg border-status-error/30 [&_svg]:text-status-error",
  },
  warning: {
    role: "alert" as const,
    className:
      "bg-status-paused-bg border-status-paused/30 [&_svg]:text-status-paused",
  },
  success: {
    role: "status" as const,
    className:
      "bg-status-active-bg border-status-active/30 [&_svg]:text-status-active",
  },
  info: {
    role: "status" as const,
    className:
      "bg-status-wanted-bg border-status-wanted/30 [&_svg]:text-status-wanted",
  },
} as const;

export type CalloutTone = keyof typeof TONE;

export interface CalloutProps extends React.HTMLAttributes<HTMLDivElement> {
  tone?: CalloutTone;
}

/**
 * Status-coloured banner. Tone applies to fill, border, and icon; body copy
 * stays foreground. Error and warning are `role="alert"`.
 */
const Callout = React.forwardRef<HTMLDivElement, CalloutProps>(
  ({ tone = "info", className, ...props }, ref) => {
    const spec = TONE[tone];
    return (
      <div
        ref={ref}
        role={spec.role}
        className={cn(
          "rounded-lg border p-4 text-foreground",
          spec.className,
          className,
        )}
        {...props}
      />
    );
  },
);
Callout.displayName = "Callout";

export { Callout };
