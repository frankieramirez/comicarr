import { t } from "@lingui/core/macro";
import { useCallback, useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useToast } from "@/components/ui/toast";
import { ApiError, apiRequest, isNotFoundError } from "@/lib/api";
import type {
  InteractiveGrabResult,
  InteractiveSearchSession,
  ReleaseReviewIssue,
} from "@/types";

const INTERACTIVE_POLL_MS = 2_000;
const ACTIVE_STATES = new Set(["queued", "running"]);

export function isInteractiveSessionExpired(error: unknown): boolean {
  return error instanceof ApiError && error.status === 410;
}

/** Expired, or replaced by a newer search for the same item. */
export function isInteractiveSessionGone(error: unknown): boolean {
  return isInteractiveSessionExpired(error) || isNotFoundError(error);
}

/** Quick until something is found, and slower once a search takes a minute. */
function pollInterval(
  session: InteractiveSearchSession | undefined,
  polls: number,
) {
  if (!ACTIVE_STATES.has(session?.state ?? "")) return false;
  if (polls > 30) return 5_000;
  return polls <= 10 && !session?.candidates.length
    ? 1_000
    : INTERACTIVE_POLL_MS;
}

export interface StartInteractiveSearchInput {
  entityType: "issue" | "annual" | "story_arc_issue" | "series";
  entityId: string;
  /** Omitted = the default per-issue review search. */
  mode?: "unfiltered";
}

interface GrabInteractiveCandidateInput {
  sessionId: string;
  candidateId: string;
  override: boolean;
}

export function useStartInteractiveSearch() {
  return useMutation({
    mutationFn: ({ entityType, entityId, mode }: StartInteractiveSearchInput) =>
      apiRequest<InteractiveSearchSession>("POST", "/api/search/interactive", {
        entity_type: entityType,
        entity_id: entityId,
        ...(mode ? { mode } : {}),
      }),
  });
}

export function useInteractiveSearch(sessionId: string | null) {
  return useQuery({
    queryKey: ["interactive-search", sessionId],
    queryFn: () =>
      apiRequest<InteractiveSearchSession>(
        "GET",
        `/api/search/interactive/${encodeURIComponent(sessionId ?? "")}`,
      ),
    enabled: Boolean(sessionId),
    staleTime: 0,
    gcTime: 15 * 60 * 1_000,
    retry: (failureCount, error) =>
      !isInteractiveSessionGone(error) && failureCount < 1,
    refetchInterval: ({ state }) =>
      isInteractiveSessionGone(state.error)
        ? false
        : pollInterval(state.data, state.dataUpdateCount),
  });
}

export function useGrabInteractiveCandidate() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({
      sessionId,
      candidateId,
      override,
    }: GrabInteractiveCandidateInput) =>
      apiRequest<InteractiveGrabResult>(
        "POST",
        `/api/search/interactive/${encodeURIComponent(sessionId)}/candidates/${encodeURIComponent(candidateId)}/grab`,
        { override },
      ),
    onSuccess: async () => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["upcoming"] }),
        queryClient.invalidateQueries({ queryKey: ["wanted"] }),
        queryClient.invalidateQueries({ queryKey: ["activity"] }),
        queryClient.invalidateQueries({ queryKey: ["series"] }),
        queryClient.invalidateQueries({ queryKey: ["storyArcs"] }),
      ]);
    },
  });
}

/** A series search can ask providers for minutes. Closing its review ends that. */
function stopSeriesSearch(sessionId: string) {
  apiRequest(
    "DELETE",
    `/api/search/interactive/${encodeURIComponent(sessionId)}`,
    null,
    undefined,
    true,
  ).catch((ignored) => void ignored);
}

export function useInteractiveReview() {
  const startInteractiveSearch = useStartInteractiveSearch();
  const { addToast } = useToast();
  const [reviewIssue, setReviewIssue] = useState<ReleaseReviewIssue | null>(
    null,
  );
  const [reviewSessionId, setReviewSessionId] = useState<string | null>(null);
  const [reviewTarget, setReviewTarget] =
    useState<StartInteractiveSearchInput | null>(null);
  const startInFlight = useRef(false);
  const openTarget = useRef<StartInteractiveSearchInput | null>(null);
  const queryClient = useQueryClient();
  const seriesSessionId =
    reviewTarget?.entityType === "series" ? reviewSessionId : null;

  useEffect(() => {
    if (!seriesSessionId) return;
    const stop = () => {
      const session = queryClient.getQueryData<InteractiveSearchSession>([
        "interactive-search",
        seriesSessionId,
      ]);
      if (!session || ACTIVE_STATES.has(session.state)) {
        stopSeriesSearch(seriesSessionId);
      }
    };
    window.addEventListener("pagehide", stop);
    return () => {
      window.removeEventListener("pagehide", stop);
      stop();
    };
  }, [queryClient, seriesSessionId]);

  useEffect(
    () => () => {
      openTarget.current = null;
    },
    [],
  );

  const { mutateAsync, reset } = startInteractiveSearch;
  const startReview = useCallback(
    async (issue: ReleaseReviewIssue, target: StartInteractiveSearchInput) => {
      if (!target.entityId) return;
      if (startInFlight.current) return;
      startInFlight.current = true;
      openTarget.current = target;
      setReviewIssue(issue);
      setReviewTarget(target);
      setReviewSessionId(null);
      reset();
      try {
        const session = await mutateAsync(target);
        if (openTarget.current === target) {
          setReviewSessionId(session.session_id);
        } else if (target.entityType === "series") {
          // Closed before the search had an id.
          stopSeriesSearch(session.session_id);
        }
      } catch (ignored) {
        void ignored;
      } finally {
        startInFlight.current = false;
      }
    },
    [mutateAsync, reset],
  );

  const closeReview = () => {
    openTarget.current = null;
    setReviewIssue(null);
    setReviewSessionId(null);
    setReviewTarget(null);
    startInteractiveSearch.reset();
  };

  return {
    startReview,
    reviewSheetProps: {
      issue: reviewIssue,
      sessionId: reviewSessionId,
      startPending: startInteractiveSearch.isPending,
      startError: startInteractiveSearch.error,
      onRetry: () =>
        reviewIssue && reviewTarget
          ? void startReview(reviewIssue, reviewTarget)
          : undefined,
      onClose: closeReview,
      onGrabbed: (result: InteractiveGrabResult) => {
        addToast({
          type: "success",
          title: result.idempotent ? t`Grab already started` : t`Grab started`,
          message: result.idempotent
            ? t`Comicarr returned the existing handoff outcome.`
            : t`The selected release was handed to the configured download route.`,
        });
        closeReview();
      },
    },
  };
}
