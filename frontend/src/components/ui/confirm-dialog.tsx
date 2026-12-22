import { Trans } from "@lingui/react/macro";
import * as React from "react";
import { AlertDialog } from "@base-ui/react/alert-dialog";
import { Button } from "@/components/ui/button";

export interface ConfirmOptions {
  /** The question, e.g. "Delete this series?". */
  title: string;
  /** What happens on yes, in a sentence. */
  description?: string;
  /** The verb on the button, e.g. "Delete". */
  confirmLabel: string;
  /** `destructive` for anything that cannot be undone. */
  tone?: "default" | "destructive";
}

type Confirm = (options: ConfirmOptions) => Promise<boolean>;

const ConfirmContext = React.createContext<Confirm | null>(null);

/** Hosts the one confirmation dialog that `useConfirm` opens. */
export function ConfirmProvider({ children }: { children: React.ReactNode }) {
  const [open, setOpen] = React.useState(false);
  const [options, setOptions] = React.useState<ConfirmOptions | null>(null);
  const answer = React.useRef<((confirmed: boolean) => void) | null>(null);

  const settle = React.useCallback((confirmed: boolean) => {
    answer.current?.(confirmed);
    answer.current = null;
    setOpen(false);
  }, []);

  const confirm = React.useCallback<Confirm>((next) => {
    // A second question replaces the first, which counts as a no.
    answer.current?.(false);
    setOptions(next);
    setOpen(true);
    return new Promise((resolve) => {
      answer.current = resolve;
    });
  }, []);

  return (
    <ConfirmContext.Provider value={confirm}>
      {children}
      <AlertDialog.Root
        open={open}
        onOpenChange={(next) => {
          if (!next) settle(false);
        }}
      >
        <AlertDialog.Portal>
          <AlertDialog.Backdrop className="fixed inset-0 z-50 bg-black/80 transition-opacity data-starting-style:opacity-0 data-ending-style:opacity-0" />
          <AlertDialog.Popup className="fixed left-[50%] top-[50%] z-50 w-[calc(100%-2rem)] max-w-md translate-x-[-50%] translate-y-[-50%] rounded-lg border border-border bg-background p-5 shadow-lg transition-opacity duration-150 data-starting-style:opacity-0 data-ending-style:opacity-0">
            <AlertDialog.Title className="text-[15px] font-semibold text-foreground">
              {options?.title}
            </AlertDialog.Title>
            {options?.description ? (
              <AlertDialog.Description className="mt-2 text-[13px] text-foreground-2">
                {options.description}
              </AlertDialog.Description>
            ) : null}
            <div className="mt-5 flex justify-end gap-2">
              <Button
                type="button"
                variant="outline"
                size="toolbar"
                onClick={() => settle(false)}
              >
                <Trans>Cancel</Trans>
              </Button>
              <Button
                type="button"
                variant={options?.tone ?? "default"}
                size="toolbar"
                onClick={() => settle(true)}
              >
                {options?.confirmLabel}
              </Button>
            </div>
          </AlertDialog.Popup>
        </AlertDialog.Portal>
      </AlertDialog.Root>
    </ConfirmContext.Provider>
  );
}

/**
 * Ask before an action: `if (!(await confirm({ ... }))) return;`. Use this in
 * place of `window.confirm`, which ignores the theme and text direction.
 */
export function useConfirm(): Confirm {
  const confirm = React.useContext(ConfirmContext);
  if (!confirm) {
    throw new Error("useConfirm must be used within a ConfirmProvider");
  }
  return confirm;
}
