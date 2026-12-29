import { t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
/**
 * Consequence confirmation for multi-member stop-wanting (#525).
 *
 * Stop-wanting is the one band exit that changes the library rather than
 * re-driving the pipeline, and one confirmation can reach hundreds of issues. The dialog names the series, the count, and what actually happens —
 * there is no timed undo, so the sentence has to carry the weight.
 */

import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { stopWantingConsequence } from "@/components/activity/timeline";
import { BAND_BATCH_CAP } from "@/hooks/useActivity";

export function StopWantingDialog({
  count,
  seriesLabel,
  busy,
  onConfirm,
  onCancel,
}: {
  count: number;
  seriesLabel?: string;
  busy: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  return (
    <Dialog open onOpenChange={(open) => !open && onCancel()}>
      <DialogContent className="max-w-md">
        <DialogHeader>
          <DialogTitle>
            <Trans>Stop wanting {count} issues?</Trans>
          </DialogTitle>
          <DialogDescription>
            {stopWantingConsequence(count, seriesLabel)}
          </DialogDescription>
          {count > BAND_BATCH_CAP && (
            <p className="text-sm text-muted-foreground">
              <Trans>
                You can leave this page while it runs, but keep this tab open
                until it is done.
              </Trans>
            </p>
          )}
        </DialogHeader>

        <DialogFooter>
          <Button variant="outline" onClick={onCancel} disabled={busy}>
            <Trans>Cancel</Trans>
          </Button>
          <Button onClick={onConfirm} disabled={busy}>
            {busy ? t`Stopping…` : t`Stop wanting`}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
