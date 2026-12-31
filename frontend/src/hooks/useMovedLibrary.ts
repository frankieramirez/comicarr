import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { apiRequest } from "@/lib/api";

export const MOVED_LIBRARY = ["library", "moved-folders"];

/** The answer of `GET /api/library/moved-folders`. */
export interface MovedLibrary {
  /** The server still looks at the disk; the counts are not known yet. */
  looking: boolean;
  /** Series whose stored folder is an old one and that can be changed. */
  count: number;
  /** Those of them whose files are out of reach today. */
  lost: number;
  /** More series that were not found, or have files only in the old folder. */
  left: number;
  examples: { old: string; new: string }[];
}

/** `fresh` asks the server to look at the disk again when its last look is over a minute old. */
export function useMovedLibrary(fresh: boolean) {
  return useQuery({
    queryKey: [...MOVED_LIBRARY, { fresh }],
    queryFn: () =>
      apiRequest<MovedLibrary>(
        "GET",
        `/api/library/moved-folders${fresh ? "?fresh=true" : ""}`,
      ),
    ...(fresh ? { staleTime: 0 } : {}),
    refetchInterval: (query) => (query.state.data?.looking ? 1000 : false),
  });
}

export function useFollowMovedLibrary() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () =>
      apiRequest<{ changed: number }>("POST", "/api/library/moved-folders"),
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: ["series"] });
      // The button stays off until the new count is there.
      return queryClient.invalidateQueries({ queryKey: MOVED_LIBRARY });
    },
  });
}
