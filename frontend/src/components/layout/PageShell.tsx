import type { ReactNode } from "react";
import { cn } from "@/lib/utils";

export type PageShellVariant = "full-bleed" | "centred";

interface PageShellProps {
  header?: ReactNode;
  children: ReactNode;
  variant?: PageShellVariant;
  /**
   * Who scrolls. `body` wraps the children in one scroller under the header.
   * `own` places them straight in the flex column, for a page whose table or
   * panes scroll inside themselves.
   */
  scroll?: "body" | "own";
  className?: string;
}

/**
 * The root of every routed page. Layout only gives a page a bounded slot, so
 * the page picks its own width and scrolling here. Full-bleed is the default;
 * `variant="centred"` insets the content in a padded column.
 */
export default function PageShell({
  header,
  children,
  variant = "full-bleed",
  scroll = "body",
  className,
}: PageShellProps) {
  return (
    <div
      data-testid="page-shell"
      data-variant={variant}
      className={cn(
        "page-transition flex h-full min-h-0 min-w-0 flex-col",
        variant === "centred" &&
          "mx-auto w-full max-w-7xl px-4 py-8 sm:px-6 lg:px-8",
        className,
      )}
    >
      {header != null ? (
        <div data-testid="page-shell-header" className="shrink-0">
          {header}
        </div>
      ) : null}
      {scroll === "own" ? (
        children
      ) : (
        <div
          data-testid="page-shell-body"
          className="min-h-0 min-w-0 flex-1 overflow-auto"
        >
          {children}
        </div>
      )}
    </div>
  );
}
