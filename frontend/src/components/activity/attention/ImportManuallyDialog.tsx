import { t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
/**
 * Import manually: point Comicarr at a finished download it couldn't find.
 *
 * Starts from where Comicarr expected the file (the download's folder and
 * release name) so the common fix, a path the client and Comicarr see
 * differently, is one edit away. Submits a one-key `import` with an
 * `import_source` override; the post-processor does the rest.
 */

import { useState } from "react";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { useToast } from "@/components/ui/toast";
import { useImportSource, useManualImport } from "@/hooks/useIssueStoryDetails";
import { getErrorMessage } from "@/lib/api";

// The files that the server imports as the issue when a person names one.
const COMIC_FILE = /\.(cbz|cbr|cb7|pdf)$/i;

export function ImportManuallyDialog({
  releaseKey,
  label,
  onClose,
}: {
  releaseKey: string;
  label?: string;
  onClose: () => void;
}) {
  const source = useImportSource(releaseKey);
  const run = useManualImport();
  const { addToast } = useToast();
  // Until the user edits a field, it shows where Comicarr last looked.
  const [editedFolder, setFolder] = useState<string | null>(null);
  const [editedName, setName] = useState<string | null>(null);
  const folder = editedFolder ?? source.data?.nzb_folder ?? "";
  const name = editedName ?? source.data?.nzb_name ?? "";
  const file = name.trim();
  const filedAs = source.data?.filed_as;
  const files = source.data?.files ?? [];
  // A job can be called "….cbz" as well.
  const isFile =
    COMIC_FILE.test(file) && (files.length < 2 || files.includes(file));

  const submit = async () => {
    try {
      await run.mutateAsync({
        release_key: releaseKey,
        nzb_folder: folder.trim() || null,
        nzb_name: name.trim() || null,
      });
      const source = folder.trim();
      addToast({
        type: "success",
        message: label
          ? t`Importing ${label} from ${source}.`
          : t`Importing this issue from ${source}.`,
      });
      onClose();
    } catch (err) {
      addToast({ type: "error", message: getErrorMessage(err) });
    }
  };

  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle>
            {label ? (
              <Trans>Import {label}</Trans>
            ) : (
              <Trans>Import manually</Trans>
            )}
          </DialogTitle>
          <DialogDescription>
            <Trans>
              Tell Comicarr where the finished download is. It starts from where
              it last looked; change the folder if your download client saves
              somewhere Comicarr sees under a different path.
            </Trans>
          </DialogDescription>
        </DialogHeader>
        <form
          className="space-y-4"
          onSubmit={(event) => {
            event.preventDefault();
            void submit();
          }}
        >
          <div className="space-y-1.5">
            <Label htmlFor="manual-import-folder">
              <Trans>Folder</Trans>
            </Label>
            <Input
              id="manual-import-folder"
              value={folder}
              onChange={(event) => setFolder(event.target.value)}
              placeholder="/data/downloads/complete/comics"
              className="font-mono text-xs"
              autoComplete="off"
            />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="manual-import-name">
              <Trans>File or folder name</Trans>
            </Label>
            <Input
              id="manual-import-name"
              value={name}
              onChange={(event) => setName(event.target.value)}
              placeholder="Absolute.Flash.018.2026.Digital"
              className="font-mono text-xs"
              autoComplete="off"
            />
          </div>
          {filedAs && isFile ? (
            <p className="text-[13px] text-foreground-2 [overflow-wrap:anywhere]">
              <Trans>
                Comicarr will file{" "}
                <strong className="text-foreground">{file}</strong> as{" "}
                <strong className="text-foreground">{filedAs}</strong>, whatever
                the file name says.
              </Trans>
            </p>
          ) : (
            filedAs &&
            files.length > 1 && (
              <div className="space-y-1.5 text-[13px] text-foreground-2">
                <p>
                  <Trans>
                    This download holds more than one comic, and Comicarr goes
                    by their names. To file one of them as {filedAs}, enter its
                    file name.
                  </Trans>
                </p>
                <ul className="max-h-32 list-disc overflow-y-auto ps-5 font-mono text-xs [overflow-wrap:anywhere]">
                  {files.map((comic) => (
                    <li key={comic}>{comic}</li>
                  ))}
                </ul>
              </div>
            )
          )}
          {source.isError && (
            <p className="text-[13px] text-foreground-2">
              <Trans>
                Comicarr doesn&apos;t know where this download went. Enter the
                folder and name yourself.
              </Trans>
            </p>
          )}
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              onClick={onClose}
              disabled={run.isPending}
            >
              <Trans>Cancel</Trans>
            </Button>
            <Button
              type="submit"
              disabled={run.isPending || !folder.trim() || !name.trim()}
            >
              {run.isPending ? t`Starting…` : t`Import`}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
