import { ph, plural, t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { useEffect, useState } from "react";
import {
  ArrowRight,
  Check,
  FolderDown,
  FolderOpen,
  Loader2,
  TriangleAlert,
  SearchCheck,
  Sparkles,
  Database,
  Download,
  ChevronLeft,
} from "lucide-react";
import { Dialog as DialogPrimitive } from "@base-ui/react/dialog";
import {
  usePreviewMigration,
  useStartMigration,
  useMigrationProgress,
  migrationOutcome,
} from "@/hooks/useMigration";
import { useQueryClient } from "@tanstack/react-query";
import ImportPauseReview from "@/components/onboarding/ImportPauseReview";
import { Button } from "@/components/ui/button";
import { Callout } from "@/components/ui/callout";
import { Kbd } from "@/components/ui/kbd";
import Logo from "@/components/Logo";
import { formatAppVersion } from "@/lib/version";
import { formatNumber } from "@/lib/intl";
import { ApiError } from "@/lib/api";

type Step = "welcome" | "migrate" | "fresh" | "running" | "done";

interface OnboardingDialogProps {
  open: boolean;
  onFinish: () => void;
}

function MonoLabel({ children }: { children: React.ReactNode }) {
  return (
    <div className="font-mono text-[10px] tracking-[0.1em] uppercase text-muted-foreground">
      {children}
    </div>
  );
}

function PrimaryButton({
  children,
  onClick,
  disabled,
  type = "button",
  endKbd,
}: {
  children: React.ReactNode;
  onClick?: () => void;
  disabled?: boolean;
  type?: "button" | "submit";
  endKbd?: string;
}) {
  return (
    <Button
      type={type}
      size="toolbar"
      onClick={onClick}
      disabled={disabled}
      className="px-3.5 font-semibold"
    >
      {children}
      {endKbd && (
        <Kbd className="border-act-foreground/25 bg-act-foreground/15 text-act-foreground">
          {endKbd}
        </Kbd>
      )}
    </Button>
  );
}

function GhostButton({
  children,
  onClick,
}: {
  children: React.ReactNode;
  onClick?: () => void;
}) {
  return (
    <Button type="button" variant="outline" size="toolbar" onClick={onClick}>
      {children}
    </Button>
  );
}

function Stat({ label, value }: { label: string; value: string | number }) {
  return (
    <div
      className="px-3 py-2 rounded-control border"
      style={{ borderColor: "var(--border)", background: "var(--background)" }}
    >
      <MonoLabel>{label}</MonoLabel>
      <div className="text-[18px] font-semibold tracking-tight mt-0.5">
        {typeof value === "number" ? formatNumber(value) : value}
      </div>
    </div>
  );
}

export default function OnboardingDialog({
  open,
  onFinish,
}: OnboardingDialogProps) {
  const [step, setStep] = useState<Step>("welcome");
  const [path, setPath] = useState("/mylar3");

  const preview = usePreviewMigration();
  const start = useStartMigration();
  const progress = useMigrationProgress(step === "running");

  const terminal =
    step === "running" && Boolean(migrationOutcome(progress.data));
  const visibleStep: Step = terminal ? "done" : step;
  const migrating = visibleStep === "running";

  useEffect(() => {
    if (!migrating) return;
    const handler = (e: BeforeUnloadEvent) => {
      e.preventDefault();
      e.returnValue = "";
    };
    window.addEventListener("beforeunload", handler);
    return () => window.removeEventListener("beforeunload", handler);
  }, [migrating]);

  const startMigration = () => {
    start.mutate(path.trim(), {
      onSuccess: () => setStep("running"),
    });
  };

  return (
    <DialogPrimitive.Root open={open} modal disablePointerDismissal>
      <DialogPrimitive.Portal>
        <DialogPrimitive.Backdrop className="fixed inset-0 z-50 bg-black/70 backdrop-blur-sm data-[state=open]:animate-in data-[state=open]:fade-in-0" />
        <DialogPrimitive.Popup className="fixed left-1/2 top-1/2 z-50 -translate-x-1/2 -translate-y-1/2 w-[min(560px,calc(100vw-32px))] flex flex-col max-h-[min(640px,calc(100vh-32px))] overflow-hidden rounded-xl border bg-card shadow-[0_30px_80px_rgba(0,0,0,0.5)] transition-[opacity,transform] data-starting-style:opacity-0 data-starting-style:scale-95">
          <DialogPrimitive.Title className="sr-only">
            <Trans>Comicarr onboarding</Trans>
          </DialogPrimitive.Title>
          <DialogPrimitive.Description className="sr-only">
            <Trans>
              Guided setup to migrate from Mylar3 or start with a fresh library.
            </Trans>
          </DialogPrimitive.Description>
          {/* Header */}
          <div className="flex items-center gap-2 px-5 py-3 border-b">
            <Logo className="h-3.5 w-auto text-foreground" />
            <span className="font-mono text-[10px] text-muted-foreground px-1.5 py-0.5 border border-border rounded-sm">
              <Trans>onboarding</Trans>
            </span>
            <div className="ms-auto flex items-center gap-2 font-mono text-[10px] text-muted-foreground">
              <StepDots step={visibleStep} />
            </div>
          </div>

          {/* Body */}
          <div className="min-h-0 overflow-y-auto px-5 py-5">
            {visibleStep === "welcome" && (
              <WelcomeStep
                onMigrate={() => setStep("migrate")}
                onFresh={() => setStep("fresh")}
              />
            )}

            {visibleStep === "migrate" && (
              <MigrateStep
                path={path}
                setPath={setPath}
                preview={preview}
                start={start}
                onBack={() => setStep("welcome")}
                onStart={startMigration}
              />
            )}

            {visibleStep === "fresh" && <FreshStep onFinish={onFinish} />}

            {visibleStep === "running" && (
              <RunningStep progress={progress.data} />
            )}

            {visibleStep === "done" && (
              <DoneStep
                failed={migrationOutcome(progress.data) === "failed"}
                error={progress.data?.error}
                onFinish={onFinish}
                onRetry={() => setStep("migrate")}
              />
            )}
          </div>
        </DialogPrimitive.Popup>
      </DialogPrimitive.Portal>
    </DialogPrimitive.Root>
  );
}

function StepDots({ step }: { step: Step }) {
  const order: Step[] = ["welcome", "migrate", "running", "done"];
  const index = step === "fresh" ? 1 : Math.max(0, order.indexOf(step as Step));
  return (
    <div className="flex items-center gap-1.5">
      {[0, 1, 2, 3].map((i) => (
        <span
          key={i}
          className="w-1.5 h-1.5 rounded-full"
          style={{
            background: i <= index ? "var(--primary)" : "var(--border)",
          }}
        />
      ))}
    </div>
  );
}

function WelcomeStep({
  onMigrate,
  onFresh,
}: {
  onMigrate: () => void;
  onFresh: () => void;
}) {
  return (
    <div className="flex flex-col gap-4">
      <MonoLabel>
        {t`Welcome · ${ph({ version: formatAppVersion() })}`}
      </MonoLabel>
      <div className="text-[20px] font-semibold tracking-tight">
        <Trans>Let's get your library set up.</Trans>
      </div>
      <div className="text-[13px] text-muted-foreground leading-relaxed">
        <Trans>
          Comicarr can start fresh or pull your existing series, issues, and
          download history from a Mylar3 installation.
        </Trans>
      </div>

      <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 mt-2">
        <ChoiceCard
          icon={Database}
          eyebrow={t`Migrate`}
          title={t`I'm coming from Mylar3`}
          description={t`Import my library and settings.`}
          onClick={onMigrate}
        />
        <ChoiceCard
          icon={Sparkles}
          eyebrow={t`Start fresh`}
          title={t`I'm new to Comicarr`}
          description={t`Begin with an empty library.`}
          onClick={onFresh}
        />
      </div>
    </div>
  );
}

function ChoiceCard({
  icon: Icon,
  eyebrow,
  title,
  description,
  onClick,
}: {
  icon: typeof Database;
  eyebrow: string;
  title: string;
  description: string;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className="group text-start p-3.5 rounded-lg border bg-background hover:border-[var(--primary)] transition-colors"
    >
      <div className="flex items-center gap-2 mb-2">
        <Icon className="w-3.5 h-3.5 text-primary" strokeWidth={1.75} />
        <MonoLabel>{eyebrow}</MonoLabel>
      </div>
      <div className="text-[13px] font-semibold tracking-tight mb-0.5">
        {title}
      </div>
      <div className="text-xs text-muted-foreground leading-snug">
        {description}
      </div>
      <div className="mt-3 inline-flex items-center gap-1 font-mono text-[10px] text-muted-foreground group-hover:text-foreground">
        <Trans>choose</Trans> <ArrowRight className="w-3 h-3" />
      </div>
    </button>
  );
}

function MigrateStep({
  path,
  setPath,
  preview,
  start,
  onBack,
  onStart,
}: {
  path: string;
  setPath: (v: string) => void;
  preview: ReturnType<typeof usePreviewMigration>;
  start: ReturnType<typeof useStartMigration>;
  onBack: () => void;
  onStart: () => void;
}) {
  return (
    <div className="flex flex-col gap-4">
      <div className="flex items-center gap-2">
        <button
          type="button"
          onClick={onBack}
          className="inline-flex items-center gap-1 font-mono text-[10px] text-muted-foreground hover:text-foreground"
        >
          <ChevronLeft className="w-3 h-3" />
          <Trans>back</Trans>
        </button>
      </div>

      <MonoLabel>
        <Trans>Migrate from Mylar3</Trans>
      </MonoLabel>
      <div className="text-[18px] font-semibold tracking-tight">
        <Trans>Point us at your Mylar3 data directory.</Trans>
      </div>
      <div className="text-[12px] text-muted-foreground leading-relaxed">
        <Trans>
          Typically mounted into the container as a Docker volume. We'll read
          it, but won't modify anything.
        </Trans>
      </div>

      <div>
        <MonoLabel>
          <Trans>Mylar3 path</Trans>
        </MonoLabel>
        <div className="flex items-center gap-2 px-3 py-2 rounded-control border bg-background mt-1.5">
          <FolderOpen className="w-3.5 h-3.5 text-muted-foreground" />
          <input
            type="text"
            aria-label={t`Mylar3 data directory path`}
            value={path}
            onChange={(e) => setPath(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") preview.mutate(path.trim());
            }}
            placeholder="/mylar3"
            className="flex-1 bg-transparent outline-none text-[13px] font-mono placeholder:text-muted-foreground"
          />
          <Button
            variant="outline"
            size="compact"
            type="button"
            onClick={() => preview.mutate(path.trim())}
            disabled={preview.isPending || !path.trim()}
          >
            {preview.isPending ? (
              <Loader2 className="w-3 h-3 animate-spin" />
            ) : (
              <SearchCheck className="w-3 h-3" />
            )}
            <Trans>validate</Trans>
          </Button>
        </div>
      </div>

      {preview.isError && (
        <Callout
          tone="error"
          className="flex items-start gap-2 rounded-md p-2.5 text-[12px] font-mono"
        >
          <TriangleAlert className="w-3.5 h-3.5 mt-0.5 shrink-0" />
          <MigrationPathError error={preview.error} />
        </Callout>
      )}

      {preview.data && (
        <div className="flex flex-col gap-3">
          <div className="flex items-center gap-2">
            <MonoLabel>
              <Trans>Preview</Trans>
            </MonoLabel>
            <span className="font-mono text-[10px] text-muted-foreground">
              {t`mylar3 v${ph({ version: preview.data.version })}`}
            </span>
          </div>
          <div className="grid grid-cols-4 gap-2">
            <Stat label={t`series`} value={preview.data.series_count} />
            <Stat label={t`issues`} value={preview.data.issue_count} />
            <Stat
              label={t`config`}
              value={preview.data.config_categories.length}
            />
            <Stat label={t`tables`} value={preview.data.tables.length} />
          </div>
          {preview.data.path_warnings.length > 0 && (
            <Callout
              tone="warning"
              className="flex items-start gap-2 rounded-md p-2.5 text-xs"
            >
              <TriangleAlert className="w-3.5 h-3.5 mt-0.5 shrink-0" />
              <span>
                {plural(preview.data.path_warnings.length, {
                  one: "# path setting may need updating for Docker. Review it after migration.",
                  other:
                    "# path settings may need updating for Docker. Review them after migration.",
                })}
              </span>
            </Callout>
          )}
        </div>
      )}

      {start.isError && (
        <Callout tone="error" className="rounded-md p-2.5 text-xs">
          {start.error.message}
        </Callout>
      )}

      <div className="flex items-center justify-between pt-3 mt-1 border-t">
        <GhostButton onClick={onBack}>
          <Trans>Cancel</Trans>
        </GhostButton>
        {preview.data && (
          <PrimaryButton
            onClick={onStart}
            disabled={start.isPending}
            endKbd="↵"
          >
            {start.isPending ? (
              <>
                <Loader2 className="animate-spin" />
                <Trans>Starting…</Trans>
              </>
            ) : (
              <>
                <Trans>Start migration</Trans>
              </>
            )}
          </PrimaryButton>
        )}
      </div>
    </div>
  );
}

function FreshStep({ onFinish }: { onFinish: () => void }) {
  return (
    <div className="flex flex-col gap-4">
      <MonoLabel>
        <Trans>Start fresh</Trans>
      </MonoLabel>
      <div className="text-[18px] font-semibold tracking-tight">
        <Trans>Five steps to your first download</Trans>
      </div>
      <div className="text-[12px] text-muted-foreground leading-relaxed">
        <Trans>
          Your dashboard keeps this list under Needs you, with a button for each
          step, until they are all done.
        </Trans>
      </div>

      <div className="rounded-lg border divide-y">
        {[
          {
            label: t`Choose a library folder`,
            hint: t`Settings → Folders and naming`,
            icon: FolderOpen,
          },
          {
            label: t`Add your ComicVine API key`,
            hint: t`Settings → Sources and keys`,
            icon: Database,
          },
          {
            label: t`Add an indexer`,
            hint: t`Settings → Indexers and search`,
            icon: SearchCheck,
          },
          {
            label: t`Add a download client`,
            hint: t`Settings → Download clients`,
            icon: Download,
          },
          {
            label: t`Choose the completed downloads folder`,
            hint: t`Settings → Download clients. Not needed for direct downloads.`,
            icon: FolderDown,
          },
        ].map(({ label, hint, icon: Icon }) => (
          <div key={label} className="flex items-start gap-3 px-3.5 py-3">
            <Icon
              className="w-3.5 h-3.5 mt-0.5 shrink-0 text-primary"
              strokeWidth={1.75}
            />
            <div className="flex-1 min-w-0">
              <div className="text-[13px] font-medium">{label}</div>
              <div className="mt-0.5 mono-meta">{hint}</div>
            </div>
          </div>
        ))}
      </div>

      <div className="flex justify-end pt-3 border-t">
        <PrimaryButton onClick={onFinish} endKbd="↵">
          <Trans>Take me to the dashboard</Trans>
        </PrimaryButton>
      </div>
    </div>
  );
}

function RunningStep({
  progress,
}: {
  progress?: {
    current_table: string;
    tables_complete: number;
    tables_total: number;
  };
}) {
  const pct = progress?.tables_total
    ? Math.round((progress.tables_complete / progress.tables_total) * 100)
    : 0;
  return (
    <div className="flex flex-col gap-4">
      <MonoLabel>
        <Trans>Migrating · do not close this tab</Trans>
      </MonoLabel>
      <div className="text-[18px] font-semibold tracking-tight">
        <Trans>Importing your library…</Trans>
      </div>

      <div className="flex items-center gap-3">
        <Loader2 className="w-4 h-4 animate-spin text-primary" />
        <div className="flex-1 min-w-0">
          <div className="mono-meta truncate">
            <Trans>
              current:{" "}
              <span className="text-foreground">
                {ph({ table: progress?.current_table || "—" })}
              </span>
            </Trans>
          </div>
        </div>
        <div className="mono-meta">
          {progress?.tables_complete ?? 0} / {progress?.tables_total ?? 0}
        </div>
      </div>

      <div className="h-[3px] rounded-full overflow-hidden bg-secondary">
        <div
          className="h-full transition-all duration-500"
          style={{ width: `${pct}%`, background: "var(--primary)" }}
        />
      </div>

      <div className="font-mono text-[10px] text-muted-foreground text-end">
        {pct}%
      </div>
    </div>
  );
}

function DoneStep({
  failed,
  error,
  onFinish,
  onRetry,
}: {
  failed: boolean;
  error?: string;
  onFinish: () => void;
  onRetry: () => void;
}) {
  const queryClient = useQueryClient();
  const finish = () => {
    // The pages behind this dialog still show the empty library.
    void queryClient.invalidateQueries();
    onFinish();
  };

  if (failed) {
    return (
      <div className="flex flex-col gap-4">
        <MonoLabel>
          <Trans>Migration failed</Trans>
        </MonoLabel>
        <div className="text-[18px] font-semibold tracking-tight">
          <Trans>Something went wrong.</Trans>
        </div>
        <Callout tone="error" className="rounded-md p-3 font-mono text-xs">
          {error || t`Unknown error`}
        </Callout>
        <div className="text-xs text-muted-foreground leading-relaxed">
          <Trans>
            Searching and downloading are paused. If you skip the import, resume
            them from your dashboard under Needs you.
          </Trans>
        </div>
        <div className="flex justify-between pt-3 border-t">
          <GhostButton onClick={finish}>
            <Trans>Skip for now</Trans>
          </GhostButton>
          <PrimaryButton onClick={onRetry}>
            <Trans>Try again</Trans>
          </PrimaryButton>
        </div>
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-4">
      <MonoLabel>
        <Trans>Migration complete</Trans>
      </MonoLabel>
      <div className="flex items-center gap-2 text-[18px] font-semibold tracking-tight">
        <Check className="w-5 h-5 text-status-active" strokeWidth={2.25} />
        <Trans>Your library is ready.</Trans>
      </div>
      <div className="text-[12px] text-muted-foreground leading-relaxed">
        <Trans>
          Everything from Mylar3 has been imported. Searching, downloading,
          importing and refreshing are paused until you resume.
        </Trans>
      </div>
      <ImportPauseReview
        place="wizard"
        onResumed={onFinish}
        secondary={
          <GhostButton onClick={finish}>
            <Trans>Not now</Trans>
          </GhostButton>
        }
      />
    </div>
  );
}

const MIGRATION_DOCS =
  "https://comicarr.com/docs/migration/preparation#mount-mylardb-into-the-comicarr-container";

/**
 * Why a Mylar3 path was refused. "Path is not a directory" alone left Docker
 * users guessing; most simply have not mounted the Mylar3 folder (#1498).
 */
function MigrationPathError({ error }: { error: Error }) {
  const body = error instanceof ApiError ? error.body : undefined;
  const code = typeof body?.code === "string" ? body.code : null;
  const path = typeof body?.path === "string" ? body.path : "";
  const inContainer = body?.in_container === true;
  if (code === "not_a_directory") {
    return (
      <span className="flex flex-col gap-1">
        <span>
          {inContainer
            ? t`No folder at ${path} inside the Comicarr container.`
            : t`No folder at ${path}.`}
        </span>
        {inContainer && (
          <span className="font-sans">
            <Trans>
              Paths here are inside the container. Mount your Mylar3 data folder
              as a volume, then enter the path it has inside the container, such
              as /mylar3.{" "}
              <a
                href={MIGRATION_DOCS}
                target="_blank"
                rel="noreferrer"
                className="underline underline-offset-2"
              >
                See the volume example
              </a>
            </Trans>
          </span>
        )}
      </span>
    );
  }
  if (code === "no_database")
    return <span>{t`There is no mylar.db in ${path}.`}</span>;
  if (code === "no_config")
    return <span>{t`There is no config.ini in ${path}.`}</span>;
  return <span>{error.message}</span>;
}
