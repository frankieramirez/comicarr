import { plural, t } from "@lingui/core/macro";

/** What "Scan now" did. `arriving` files are still being copied, so the scan left them alone. */
export function inboxScanStarted(arriving = 0): string {
  if (!arriving) return t`Import inbox scan started.`;
  return plural(arriving, {
    one: "Import inbox scan started. # file is still being copied and waits for a later scan.",
    other:
      "Import inbox scan started. # files are still being copied and wait for a later scan.",
  });
}
