import { t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { Navigate, useLocation } from "react-router-dom";
import { useAuth } from "@/contexts/AuthContext";
import OnboardingDialog from "@/components/onboarding/OnboardingDialog";

interface ProtectedRouteProps {
  children: React.ReactNode;
}

export default function ProtectedRoute({ children }: ProtectedRouteProps) {
  const { isAuthenticated, isLoading, needsMigration, dismissMigration } =
    useAuth();
  const location = useLocation();

  if (isLoading) {
    return (
      <div className="min-h-screen flex items-center justify-center bg-background text-foreground">
        <div className="inline-flex items-center gap-2 mono-meta">
          <span
            className="inline-block h-3 w-3 animate-spin rounded-full border-[1.5px] border-solid border-current border-e-transparent"
            role="status"
            aria-label={t`Loading`}
          />
          <Trans>checking session…</Trans>
        </div>
      </div>
    );
  }

  if (!isAuthenticated) {
    return <Navigate to="/login" replace state={{ from: location }} />;
  }

  return (
    <>
      {children}
      <OnboardingDialog open={needsMigration} onFinish={dismissMigration} />
    </>
  );
}
