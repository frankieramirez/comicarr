import { openCommandPalette } from "@/lib/commandPalette";
import { useEffect } from "react";

/**
 * Hook to set up global keyboard shortcuts
 * Uses native event listeners (no dependencies required)
 */
export function useKeyboardShortcuts(): void {
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      const activeElement = document.activeElement as HTMLElement | null;
      const isTyping =
        activeElement?.tagName === "INPUT" ||
        activeElement?.tagName === "TEXTAREA" ||
        activeElement?.isContentEditable;

      if (e.key === "/" && !isTyping && !e.ctrlKey && !e.metaKey && !e.altKey) {
        e.preventDefault();

        const searchInput =
          document.querySelector<HTMLInputElement>('input[type="search"]') ||
          document.querySelector<HTMLInputElement>(
            'input[placeholder*="Search"]',
          ) ||
          document.querySelector<HTMLInputElement>(
            'input[placeholder*="search"]',
          ) ||
          document.querySelector<HTMLInputElement>(
            'input[placeholder*="Filter"]',
          ) ||
          document.querySelector<HTMLInputElement>(
            'input[placeholder*="filter"]',
          );

        if (searchInput) {
          searchInput.focus();
        }
        return;
      }

      if (e.key === "Escape") {
        if (isTyping && activeElement) {
          activeElement.blur();
          return;
        }
      }

      if (
        (e.ctrlKey || e.metaKey) &&
        !e.shiftKey &&
        e.key.toLowerCase() === "k"
      ) {
        e.preventDefault();
        openCommandPalette();
        return;
      }
    };

    window.addEventListener("keydown", handleKeyDown);

    return () => {
      window.removeEventListener("keydown", handleKeyDown);
    };
  }, []);
}
