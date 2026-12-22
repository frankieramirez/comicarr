import type { ReactNode } from "react";
import { cn } from "@/lib/utils";

interface PageShellProps {
  header?: ReactNode;
  children: ReactNode;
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
 * the page picks its own scrolling here.
 */
export default function PageShell({
  header,
  children,
  scroll = "body",
  className,
}: PageShellProps) {
  return (
    <div
      data-testid="page-shell"
      className={cn(
        "page-transition flex h-full min-h-0 min-w-0 flex-col",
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
