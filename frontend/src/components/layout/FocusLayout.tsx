import { MAIN_ID, useRouteAnnouncer } from "@/hooks/useRouteAnnouncer";

interface FocusLayoutProps {
  children: React.ReactNode;
}

/** A viewport-sized shell for protected workspaces that need the app chrome hidden. */
export default function FocusLayout({ children }: FocusLayoutProps) {
  useRouteAnnouncer();
  return (
    <main
      id={MAIN_ID}
      tabIndex={-1}
      className="h-dvh w-screen overflow-hidden bg-background outline-none"
    >
      {children}
    </main>
  );
}
