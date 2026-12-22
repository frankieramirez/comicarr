import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import PageShell from "@/components/layout/PageShell";
import { buttonVariants } from "@/components/ui/button";
import ErrorDisplay from "@/components/ui/ErrorDisplay";

/**
 * What a page shows before, or instead of, its content. Each one keeps the
 * page's gutter and its single h1, so the page does not jump when data arrives
 * and a screen reader always has a heading to land on.
 */

/** `title` names the page; `children` is its skeleton. */
export function RouteLoading({
  title,
  children,
}: {
  title: string;
  children: ReactNode;
}) {
  return (
    <PageShell>
      <div
        className="space-y-5 px-8 pt-5"
        aria-busy="true"
        // useRouteAnnouncer waits for this to go before it moves focus.
        data-route-loading
      >
        <h1 className="sr-only">{title}</h1>
        {children}
      </div>
    </PageShell>
  );
}

/** `title` names the page; `message` says what could not be loaded. */
export function RouteError({
  title,
  message,
  error,
  onRetry,
  isRetrying,
}: {
  title: string;
  message: string;
  error: unknown;
  onRetry: () => void;
  isRetrying: boolean;
}) {
  return (
    <PageShell>
      <div className="px-8 pt-5">
        <h1 className="sr-only">{title}</h1>
        <ErrorDisplay
          error={error}
          title={message}
          onRetry={onRetry}
          isRetrying={isRetrying}
        />
      </div>
    </PageShell>
  );
}

/** The first link is the one most people want. */
export function RouteNotFound({
  title,
  description,
  links,
}: {
  title: string;
  description: string;
  links: { label: string; to: string }[];
}) {
  return (
    <PageShell>
      <div className="mx-auto max-w-lg px-8 py-16 text-center">
        <h1 className="text-lg">{title}</h1>
        <p className="mt-2 text-sm text-foreground-2">{description}</p>
        <div className="mt-6 flex flex-wrap items-center justify-center gap-2">
          {links.map((link, index) => (
            <Link
              key={link.to}
              to={link.to}
              className={buttonVariants({
                variant: index === 0 ? "default" : "outline",
                size: "toolbar",
              })}
            >
              {link.label}
            </Link>
          ))}
        </div>
      </div>
    </PageShell>
  );
}
