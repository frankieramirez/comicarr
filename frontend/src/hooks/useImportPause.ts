import { t } from "@lingui/core/macro";
import { useRef } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, apiGetWithTimeout, apiRequest } from "@/lib/api";
import type { AcquisitionHealthResponse } from "@/hooks/useAcquisitionHealth";
import type { WantedPacing, WantedSeriesResponse } from "@/types";

/** The series folders that have comics, and how many of them are not here. */
export interface SeriesFolders {
  total: number;
  /** Below `total` when the disk did not answer in time. */
  checked: number;
  missing: number;
  example: string | null;
}

/** Nobody can resume while an answer is still awaited, so do not wait long. */
const ANSWER_MS = 15_000;

/** What a resume starts: how much is Wanted, how fast it is searched for. */
export function useWantedPacing() {
  return useQuery<WantedPacing | null>({
    queryKey: ["wanted", "pacing"],
    queryFn: async ({ signal }) =>
      (
        await apiGetWithTimeout<WantedSeriesResponse>(
          "/api/wanted/series?limit=1",
          ANSWER_MS,
          signal,
        )
      ).pacing ?? null,
    staleTime: 0,
    retry: false,
  });
}

export function useSeriesFolders() {
  return useQuery<SeriesFolders>({
    queryKey: ["system", "series-folders"],
    queryFn: ({ signal }) =>
      apiGetWithTimeout<SeriesFolders>(
        "/api/system/migration/series-folders",
        ANSWER_MS,
        signal,
      ),
    staleTime: 0,
    retry: false,
  });
}

function resumeError(error: unknown): Error {
  if (!(error instanceof ApiError)) {
    return new Error(
      t`Comicarr did not answer. Check that it is running, then try again.`,
    );
  }
  if (error.status === 423) {
    return new Error(
      t`Another operation still holds automatic work, such as a repair. Resume when it has finished.`,
    );
  }
  if (error.status === 409) {
    return new Error(t`The import is still running. Resume when it is done.`);
  }
  return error;
}

/** Ends the pause that follows a Mylar3 import. */
export function useResumeAfterImport(
  place: "wizard" | "settings",
  onResumed: () => void,
) {
  const queryClient = useQueryClient();
  // The second of two quick clicks can come before `isPending` is rendered.
  const sent = useRef(false);
  const mutation = useMutation({
    mutationFn: async () => {
      try {
        await apiRequest(
          "POST",
          "/api/system/acquisition/reconciliation/ready",
          // Kept with the resume in the maintenance record.
          { reason: `mylar3_import_reviewed_in_${place}` },
        );
      } catch (error) {
        // The answer can get lost after the server did it, and another tab can
        // be faster. Then there is nothing left to resume.
        const health = await apiGetWithTimeout<AcquisitionHealthResponse>(
          "/api/search/health",
          ANSWER_MS,
        ).catch(() => null);
        if (health?.maintenance?.blocked === false) return;
        throw resumeError(error);
      }
    },
    onSuccess: () => {
      // Every page said "paused" until now.
      void queryClient.invalidateQueries();
      onResumed();
    },
    onError: () => {
      sent.current = false;
    },
  });
  return {
    resume: () => {
      if (sent.current) return;
      sent.current = true;
      mutation.mutate();
    },
    isPending: mutation.isPending,
    /** The page may show the pause a moment longer, until health is read again. */
    done: mutation.isSuccess,
    error: mutation.error,
  };
}
