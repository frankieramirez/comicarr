import { ph, t } from "@lingui/core/macro";
import { errorText } from "@/lib/api";
import { Trans } from "@lingui/react/macro";
import { Inbox, RefreshCw, FolderOpen } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useRefreshImport } from "@/hooks/useImport";
import { Link } from "react-router-dom";
import { useConfig } from "@/hooks/useConfig";
import { inboxScanStarted } from "@/lib/inboxScan";
import { SETTINGS_FOLDERS } from "@/lib/libraryFolders";
import { useToast } from "@/components/ui/toast";

export default function ImportInboxSection() {
  const { data: appConfig } = useConfig();
  const importDir = appConfig?.import_dir as string | undefined;
  const refreshImportMutation = useRefreshImport();
  const { addToast } = useToast();

  const handleScanNow = async () => {
    try {
      const scan = await refreshImportMutation.mutateAsync();
      addToast({ type: "info", message: inboxScanStarted(scan.arriving) });
    } catch (err) {
      addToast({
        type: "error",
        message: t`Failed to start inbox scan: ${ph({ error: errorText(err) })}`,
      });
    }
  };

  const configured = !!importDir;
  const busy = refreshImportMutation.isPending;

  return (
    <div className="rounded-lg border border-border-subtle bg-surface-1 px-3.5 py-3">
      <div className="flex items-center gap-3">
        <div
          className="w-7 h-7 rounded-control grid place-items-center shrink-0"
          style={{
            background: "var(--secondary)",
            color: "var(--muted-foreground)",
          }}
        >
          <Inbox className="w-3.5 h-3.5" strokeWidth={1.75} />
        </div>

        <div className="flex-1 min-w-0">
          <div className="text-[13px] font-medium leading-tight">
            <Trans>Import directory</Trans>
          </div>
          {configured ? (
            <div className="flex items-center gap-1.5 mt-0.5 truncate mono-meta">
              <FolderOpen className="w-3 h-3 shrink-0" strokeWidth={1.75} />
              <span className="truncate">{importDir}</span>
            </div>
          ) : (
            <Link
              to={SETTINGS_FOLDERS}
              className="block text-[11px] text-muted-foreground mt-0.5 underline-offset-2 hover:text-foreground hover:underline"
            >
              <Trans>
                Choose an import folder in Settings to import new files
                automatically.
              </Trans>
            </Link>
          )}
        </div>

        {configured ? (
          <Button
            type="button"
            variant="outline"
            size="compact"
            onClick={handleScanNow}
            disabled={busy}
            className="shrink-0"
          >
            <RefreshCw
              className={busy ? "animate-spin" : ""}
              style={{
                color: busy ? "var(--primary)" : "var(--muted-foreground)",
              }}
              strokeWidth={2}
            />
            <span>{busy ? t`scanning` : t`scan now`}</span>
          </Button>
        ) : (
          <Button
            type="button"
            variant="outline"
            size="compact"
            mono
            disabled
            className="shrink-0 text-muted-foreground"
          >
            <span>
              <Trans>not set</Trans>
            </span>
          </Button>
        )}
      </div>
    </div>
  );
}
