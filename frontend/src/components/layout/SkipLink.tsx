import { Trans } from "@lingui/react/macro";
import { MAIN_ID } from "@/hooks/useRouteAnnouncer";

/** First stop for the Tab key: jumps past the sidebar to the page. */
export default function SkipLink() {
  return (
    <a
      href={`#${MAIN_ID}`}
      className="sr-only focus:not-sr-only focus:fixed focus:start-4 focus:top-4 focus:z-[100] focus:rounded-md focus:border focus:border-border focus:bg-card focus:px-4 focus:py-2 focus:text-sm focus:text-foreground"
      onClick={(event) => {
        // Focus directly: a hash in the URL would add a history entry.
        event.preventDefault();
        document.getElementById(MAIN_ID)?.focus();
      }}
    >
      <Trans>Skip to content</Trans>
    </a>
  );
}
