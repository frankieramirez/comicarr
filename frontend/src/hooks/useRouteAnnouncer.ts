import { useEffect, useRef } from "react";
import { useLocation } from "react-router-dom";

/** The id of the element that holds the page, on every layout. */
export const MAIN_ID = "main";
const APP_NAME = "Comicarr";

/**
 * Tells the browser and assistive tech that the page changed.
 *
 * The document title follows the page's `h1`, and after a navigation focus
 * moves to that `h1` so a screen reader reads it. The page loads lazily and
 * may rename its `h1` once its data arrives, so this watches `<main>` rather
 * than reading it once, and moves focus only once `RouteLoading` is gone. Focus
 * stays put when the page has already taken it, for example with an autofocused
 * field.
 */
export function useRouteAnnouncer() {
  const { pathname } = useLocation();
  const previousPath = useRef(pathname);
  const focusPending = useRef(false);

  useEffect(() => {
    const main = document.getElementById(MAIN_ID);
    if (!main) return;
    if (previousPath.current !== pathname) {
      previousPath.current = pathname;
      focusPending.current = true;
    }

    const announce = () => {
      const heading = main.querySelector("h1");
      const name = heading?.textContent?.trim();
      if (!heading || !name) return;
      const title = `${name} · ${APP_NAME}`;
      if (document.title !== title) document.title = title;
      if (!focusPending.current) return;
      // A loading page's heading is about to be replaced, and focus with it.
      if (heading.closest("[data-route-loading]")) return;
      focusPending.current = false;
      if (main.contains(document.activeElement)) return;
      heading.tabIndex = -1;
      heading.focus({ preventScroll: true });
    };

    announce();
    const observer = new MutationObserver(announce);
    observer.observe(main, {
      childList: true,
      subtree: true,
      characterData: true,
    });
    return () => observer.disconnect();
  }, [pathname]);

  useEffect(
    () => () => {
      document.title = APP_NAME;
    },
    [],
  );
}
