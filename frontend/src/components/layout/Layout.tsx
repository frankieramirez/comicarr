import { t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { useState } from "react";
import { SidebarProvider, SidebarTrigger } from "@/components/ui/sidebar";
import CommandPalette from "@/components/layout/CommandPalette";
import AppSidebar from "@/components/layout/AppSidebar";
import AppStatusBar from "@/components/layout/AppStatusBar";
import SkipLink from "@/components/layout/SkipLink";
import MobileTabBar from "@/components/layout/MobileTabBar";
import { useAiStatus } from "@/hooks/useAiStatus";
import { useLazyModule } from "@/hooks/useLazyModule";
import { MAIN_ID, useRouteAnnouncer } from "@/hooks/useRouteAnnouncer";
import { useVersionInfo } from "@/hooks/useVersion";
import { Bell } from "lucide-react";
import { isMockEnabled } from "@/lib/mockMode";

interface LayoutProps {
  children: React.ReactNode;
}

type ActivityFeedDrawerComponent =
  typeof import("@/components/ai/ActivityFeedDrawer").ActivityFeedDrawer;
type WhatsNewModalComponent =
  typeof import("@/components/whats-new/WhatsNewModal").default;

const loadActivityFeedDrawer = (): Promise<ActivityFeedDrawerComponent> =>
  import("@/components/ai/ActivityFeedDrawer").then(
    (module) => module.ActivityFeedDrawer,
  );

const loadWhatsNewModal = (): Promise<WhatsNewModalComponent> =>
  import("@/components/whats-new/WhatsNewModal").then(
    (module) => module.default,
  );

interface ActivityFeedDrawerSlotProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  load?: () => Promise<ActivityFeedDrawerComponent>;
}

export function ActivityFeedDrawerSlot({
  open,
  onOpenChange,
  load = loadActivityFeedDrawer,
}: ActivityFeedDrawerSlotProps) {
  const { module: Drawer, error } = useLazyModule(
    open,
    load,
    t`AI activity failed to load`,
  );

  if (Drawer) return <Drawer open={open} onOpenChange={onOpenChange} />;
  return open ? (
    <LazyDrawerPlaceholder
      error={error}
      onDismiss={() => onOpenChange(false)}
    />
  ) : null;
}

function LazyDrawerPlaceholder({
  error,
  onDismiss,
}: {
  error: Error | null;
  onDismiss: () => void;
}) {
  const card = `fixed end-4 top-4 z-[100] rounded-md border border-border bg-card px-4 py-3 text-sm shadow-lg`;
  if (error) {
    return (
      <div className={card}>
        <p>
          <Trans>
            AI activity failed to load. Reload the page if this persists.
          </Trans>
        </p>
        <button
          type="button"
          className="mt-2 text-xs text-primary underline"
          onClick={onDismiss}
        >
          <Trans>Dismiss</Trans>
        </button>
      </div>
    );
  }
  return (
    <div className={card} role="status" aria-live="polite">
      <Trans>Loading AI activity…</Trans>
    </div>
  );
}

interface WhatsNewGateProps {
  load?: () => Promise<WhatsNewModalComponent>;
}

export function WhatsNewGate({ load = loadWhatsNewModal }: WhatsNewGateProps) {
  const { status, data } = useVersionInfo();
  const shouldLoadModal =
    status === "success" && Boolean(data?.pending_whats_new);
  const { module: Modal } = useLazyModule(
    shouldLoadModal,
    load,
    t`What's New failed to load`,
  );

  return Modal ? <Modal /> : null;
}

export default function Layout({ children }: LayoutProps) {
  const { data: aiStatus } = useAiStatus();
  const [activityOpen, setActivityOpen] = useState(false);
  useRouteAnnouncer();

  const showAiBell = aiStatus?.configured === true;
  const mock = isMockEnabled();

  return (
    <SidebarProvider className="h-svh overflow-hidden">
      <SkipLink />
      <AppSidebar />
      <CommandPalette />
      {/* No height of its own: as a flex item it stretches to the shell's
          height, so the column below is bounded by the viewport. */}
      <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        {/* Desktop omni status bar */}
        <div className="hidden md:flex h-10 shrink-0 items-center gap-3 border-b border-border-subtle bg-background px-4 mono-meta">
          <SidebarTrigger />
          <AppStatusBar />
          <div className="ms-auto flex items-center gap-3">
            {mock && (
              <span
                className="px-1.5 py-0.5 rounded-sm border font-mono text-[10px] tracking-wider uppercase"
                style={{
                  borderColor: "var(--primary)",
                  color: "var(--primary)",
                  background:
                    "color-mix(in oklab, var(--primary) 12%, transparent)",
                }}
                title={t`Mock data — disable with ?mock=0`}
              >
                <Trans>mock</Trans>
              </span>
            )}
            {showAiBell && (
              <button
                onClick={() => setActivityOpen(true)}
                className="rounded-sm p-1 text-muted-foreground hover:text-foreground hover:bg-secondary transition-colors"
                aria-label={t`AI Activity`}
              >
                <Bell className="h-3.5 w-3.5" />
              </button>
            )}
          </div>
        </div>

        {/* A bounded slot. Each page scrolls itself: see PageShell. */}
        <main
          id={MAIN_ID}
          tabIndex={-1}
          className="min-h-0 min-w-0 flex-1 overflow-hidden outline-none"
        >
          {children}
        </main>
        <MobileTabBar />
      </div>

      <ActivityFeedDrawerSlot
        open={activityOpen}
        onOpenChange={setActivityOpen}
      />
      <WhatsNewGate />
    </SidebarProvider>
  );
}
