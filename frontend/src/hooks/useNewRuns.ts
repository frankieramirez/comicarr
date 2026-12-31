import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { apiRequest } from "@/lib/api";

/** A later run of a followed series, from the pull lists, that is not in the library. */
export interface NewRun {
  key: string;
  /** Null when the pull source gives no ComicVine id. */
  comic_id: string | null;
  name: string;
  year: string;
  /** Its first release on the pull lists, and the day of it. */
  issue: string;
  date: string;
  follows: { comic_id: string; name: string; year: string };
}

export interface NewRuns {
  runs: NewRun[];
  /** Whether the issues of a run that is added become Wanted. */
  wants: boolean;
}

const ROOT = "new-runs";

/** New runs for Releases, or those of one series. */
export function useNewRuns(seriesId?: string, enabled = true) {
  return useQuery({
    queryKey: [ROOT, seriesId ?? null],
    queryFn: () =>
      apiRequest<NewRuns>(
        "GET",
        seriesId
          ? `/api/weekly/new-runs?series=${encodeURIComponent(seriesId)}`
          : "/api/weekly/new-runs",
      ),
    enabled,
    staleTime: 0,
  });
}

/** Answer a new run. Its line goes away once the server has taken the answer. */
export function useAnswerNewRun(answer: "add" | "hide") {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (key: string) =>
      apiRequest<{ success: boolean; want_queued?: boolean }>(
        "POST",
        `/api/weekly/new-runs/${answer}`,
        { key },
      ),
    onSuccess: (_result, key) => {
      queryClient.setQueriesData<NewRuns>(
        { queryKey: [ROOT] },
        (current) =>
          current && {
            ...current,
            runs: current.runs.filter((run) => run.key !== key),
          },
      );
    },
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: [ROOT] });
      if (answer === "add") {
        queryClient.invalidateQueries({ queryKey: ["series"] });
      }
    },
  });
}
