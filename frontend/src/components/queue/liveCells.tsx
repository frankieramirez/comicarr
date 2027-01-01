import type { ComponentProps } from "react";
import { Button } from "@/components/ui/button";
import { DropdownMenuItem } from "@/components/ui/dropdown-menu";
import { useClockText } from "@/hooks/useClockText";
import { useIsIssueSaving } from "@/hooks/useSeries";
import { landedLabel } from "@/lib/releaseState";

/**
 * The parts of a table row that change while the row itself does not. Each one
 * reads what it shows, so a new minute or a press on one row does not render
 * the whole list.
 */

/** "12m ago" for a download. */
export function LandedAgo({ at }: { at?: string | null }) {
  return useClockText((now) => landedLabel(at, now));
}

/** Skip or Want, off while that issue is being saved. */
export function IssueButton({
  issueId,
  ...props
}: ComponentProps<typeof Button> & { issueId: string }) {
  return <Button {...props} disabled={useIsIssueSaving(issueId)} />;
}

/** The same in a row menu. */
export function IssueMenuItem({
  issueId,
  ...props
}: ComponentProps<typeof DropdownMenuItem> & { issueId: string }) {
  return <DropdownMenuItem {...props} disabled={useIsIssueSaving(issueId)} />;
}
