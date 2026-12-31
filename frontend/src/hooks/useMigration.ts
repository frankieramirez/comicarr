import {
  useQuery,
  useMutation,
  type UseQueryResult,
  type UseMutationResult,
} from "@tanstack/react-query";
import { apiRequest } from "@/lib/api";

/** Preview/validation response from previewMigration API */
export interface PreviewMigrationResponse {
  valid: boolean;
  version: string;
  series_count: number;
  issue_count: number;
  tables: MigrationTableSummary[];
  config_categories: string[];
  path_warnings: string[];
  error?: string;
}

export interface MigrationTableSummary {
  name: string;
  row_count: number;
}

/** Progress response from getMigrationProgress API */
export interface MigrationProgressResponse {
  status: MigrationStatus;
  current_table: string;
  tables_complete: number;
  tables_total: number;
  error?: string;
  /** Kept in the database, unlike `status`, which a restart forgets. */
  reconciliation?: { state?: string };
}

export type MigrationStatus =
  | "idle"
  | "validating"
  | "waiting_for_quiescence"
  | "migrating"
  | "blocked"
  | "complete"
  | "error";

/** How an import ended, or null while it runs. */
export function migrationOutcome(
  progress: MigrationProgressResponse | undefined,
): "complete" | "failed" | null {
  switch (progress?.status) {
    case "complete":
      return "complete";
    case "error":
    case "blocked":
      return "failed";
    case "idle":
      // Comicarr restarted after the import ended and before this page heard.
      if (progress.reconciliation?.state === "pending_preview")
        return "complete";
      if (progress.reconciliation?.state === "failed") return "failed";
      return null;
    default:
      return null;
  }
}

/** Validates a Mylar3 source path and returns preview data. */
export function usePreviewMigration(): UseMutationResult<
  PreviewMigrationResponse,
  Error,
  string
> {
  return useMutation({
    mutationFn: (path: string) =>
      apiRequest<PreviewMigrationResponse>(
        "POST",
        "/api/system/migration/preview",
        { path },
      ),
  });
}

/** Starts a migration in a background thread. */
export function useStartMigration(): UseMutationResult<
  { status: string },
  Error,
  string
> {
  return useMutation({
    mutationFn: (path: string) =>
      apiRequest<{ status: string }>("POST", "/api/system/migration/start", {
        path,
      }),
  });
}

/** Polls migration progress. Stops polling when the import has ended. */
export function useMigrationProgress(
  enabled = true,
): UseQueryResult<MigrationProgressResponse> {
  return useQuery({
    queryKey: ["migrationProgress"],
    queryFn: () =>
      apiRequest<MigrationProgressResponse>(
        "GET",
        "/api/system/migration/progress",
      ),
    refetchInterval: (query) =>
      migrationOutcome(query.state.data) ? false : 1000,
    staleTime: 0,
    gcTime: 30 * 1000,
    enabled,
  });
}
