import { t } from "@lingui/core/macro";
import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useToast } from "@/components/ui/toast";
import type { ActivityStatusResponse } from "@/hooks/useActivityStatus";
import {
  ACTIVITY_INVALIDATION_KEYS,
  ACTIVITY_STATUS_QUERY_KEY,
} from "@/lib/activityKeys";
import type { LiveConnectionState } from "@/lib/activityStatus";
import { apiRequest, checkHealth, isUnreachableError } from "@/lib/api";
import type {
  TimelineEvent,
  TimelinePage,
} from "@/components/activity/timeline/types";
import {
  ACTIVITY_COALESCE_MS,
  CATCH_UP_LIMIT,
  FULL_BUDGET,
  ISSUE_LIST_KEYS,
  LIBRARY_REFRESH_MS,
  NO_TROUBLE,
  collateralKeys,
  comicAddedDetail,
  eventsSince,
  issueKeys,
  latchOnAttention,
  latchOnEvent,
  listsIssue,
  movesIssue,
  nextRefresh,
  openTrouble,
  parseActivityEvent,
  spendRefresh,
  type RefreshBudget,
  type TroubleLatch,
  type TroubleToast,
} from "@/lib/activityLive";

export type { LiveConnectionState };

/** Reconnect backoff ceiling. Only a visible tab retries. */
export const MAX_RECONNECT_DELAY_MS = 4_000;

/** The ceiling while Comicarr is up but refuses this tab (signed out, setup). */
export const REFUSED_RECONNECT_DELAY_MS = 64_000;

/**
 * How long the socket must stay down before the status chrome calls it.
 * Below this a drop is silent: the 30s polls still carry every surface, so
 * a blip is not worth alarming the operator about (ADR §8, brief disconnect).
 */
export const PROLONGED_LOSS_MS = 60_000;

/**
 * How long a hidden tab keeps its stream. Every tab shares the browser's six
 * HTTP/1.1 connections per host, so a tab nobody is looking at gives its one
 * back. The wait keeps a quick flick between tabs from reconnecting.
 */
export const HIDDEN_RELEASE_MS = 5_000;

const AI_INVALIDATION_KEYS = [
  ["ai", "activity"],
  ["ai", "status"],
  ["ai", "recommendations"],
  ["dashboard"],
];

async function readTimeline(limit: number): Promise<TimelineEvent[]> {
  const page = await apiRequest<TimelinePage>(
    "GET",
    `/api/activity/timeline?limit=${limit}`,
  );
  return page.results;
}

type UseServerEventsReturn = {
  isConnected: boolean;
  isReconnecting: boolean;
  /** Connection has been down long enough for the status chrome to say so. */
  connectionLost: boolean;
  live: LiveConnectionState;
};

/**
 * The app's one EventSource (ADR §8 — one per visible tab, never a second
 * stream). A hidden tab closes it and catches up from the timeline when shown.
 *
 * `activity` is the only narrative channel. Its payload drives coalesced
 * invalidation and the enter-trouble toast latch; it is never accumulated
 * into a list, because every activity surface is query-backed. Auth rides
 * the JWT cookie, so no separate SSE key is needed.
 */
export function useServerEvents(enabled = true): UseServerEventsReturn {
  const queryClient = useQueryClient();
  const { addToast } = useToast();
  const [isConnected, setIsConnected] = useState(false);
  const [isReconnecting, setIsReconnecting] = useState(false);
  const [connectionLost, setConnectionLost] = useState(false);
  const eventSourceRef = useRef<EventSource | null>(null);
  const reconnectTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(
    null,
  );
  const lossTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const coalesceTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const reconnectDelayRef = useRef(1000); // Start with 1 second
  const libraryTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const releaseTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const needsCatchUpRef = useRef(false); // Data was read without a stream open
  const lastEventIdRef = useRef<TimelineEvent["event_id"] | null>(null);
  const latchRef = useRef<TroubleLatch>(NO_TROUBLE);

  useEffect(() => {
    if (!enabled) return;
    const syncLatch = () => {
      const state = queryClient.getQueryState<ActivityStatusResponse>(
        ACTIVITY_STATUS_QUERY_KEY,
      );
      latchRef.current = latchOnAttention(
        latchRef.current,
        state?.data?.attention,
        state?.dataUpdatedAt ?? 0,
      );
    };
    syncLatch();
    return queryClient.getQueryCache().subscribe(syncLatch);
  }, [enabled, queryClient]);

  useEffect(() => {
    if (!enabled) {
      return;
    }

    let isMounted = true;

    const pendingCollateral = new Map<string, string[]>();
    const pendingIssuePages = new Map<string, readonly unknown[]>();
    const issuePages = new Map<
      string,
      { budget: RefreshBudget; timer?: ReturnType<typeof setTimeout> }
    >();
    let libraryPending = false;
    let hiddenAt = Date.now();
    let troubleToasts = 0;

    const toastTrouble = ({ title, description }: TroubleToast) => {
      troubleToasts += 1;
      addToast({ type: "error", title, description });
    };

    /** Refetch the library lists alone: `exact` spares open series pages. */
    const invalidateLibrary = () => {
      if (libraryTimeoutRef.current) {
        libraryPending = true;
        return;
      }
      queryClient.invalidateQueries({ queryKey: ["series"], exact: true });
      queryClient.invalidateQueries({ queryKey: ["series", "names"] });
      libraryTimeoutRef.current = setTimeout(() => {
        libraryTimeoutRef.current = null;
        if (!libraryPending) return;
        libraryPending = false;
        invalidateLibrary();
      }, LIBRARY_REFRESH_MS);
    };

    /**
     * Refetch a page for an issue event. A burst is folded once the page has
     * spent its budget, so a pack of a hundred issues does not refetch it a
     * hundred times.
     */
    const refreshIssuePage = (hash: string, queryKey: readonly unknown[]) => {
      const page = issuePages.get(hash) ?? { budget: FULL_BUDGET };
      issuePages.set(hash, page);
      if (page.timer) return;
      const refetch = () => {
        page.timer = undefined;
        if (document.hidden) {
          pendingIssuePages.set(hash, queryKey); // Until somebody looks
          return;
        }
        page.budget = spendRefresh(page.budget, Date.now());
        if (hash === "series") invalidateLibrary();
        else queryClient.invalidateQueries({ queryKey, exact: true });
      };
      const wait = nextRefresh(page.budget) - Date.now();
      if (wait > 0) page.timer = setTimeout(refetch, wait);
      else refetch();
    };

    const flushCollateral = () => {
      for (const [key, queryKey] of pendingCollateral) {
        if (key === "series") invalidateLibrary();
        else queryClient.invalidateQueries({ queryKey });
      }
      pendingCollateral.clear();
      const pages = [...pendingIssuePages];
      pendingIssuePages.clear();
      for (const [hash, queryKey] of pages) refreshIssuePage(hash, queryKey);
    };

    /**
     * Refetch the narrative feed and every projection derived beside it, as
     * one batch. Also flushes whatever collateral caches the coalesced burst
     * touched (series/arc adds and refreshes).
     */
    const invalidateActivitySurfaces = () => {
      if (coalesceTimeoutRef.current) {
        clearTimeout(coalesceTimeoutRef.current);
        coalesceTimeoutRef.current = null;
      }
      for (const queryKey of ACTIVITY_INVALIDATION_KEYS) {
        queryClient.invalidateQueries({ queryKey });
      }
      flushCollateral();
    };

    const invalidateAi = () => {
      for (const queryKey of AI_INVALIDATION_KEYS) {
        queryClient.invalidateQueries({ queryKey });
      }
    };

    /** What an event changes outside the activity surfaces, live or missed. */
    const applyEvent = (event: TimelineEvent) => {
      for (const queryKey of collateralKeys(event)) {
        pendingCollateral.set(queryKey.join("/"), queryKey);
      }
      for (const queryKey of issueKeys(event)) {
        pendingIssuePages.set(queryKey.join("/"), queryKey);
      }
      if (movesIssue(event)) {
        for (const queryKey of ISSUE_LIST_KEYS) {
          for (const query of queryClient.getQueryCache().findAll({
            queryKey,
            predicate: ({ state }) => listsIssue(state.data, event.subject_id),
          })) {
            pendingIssuePages.set(query.queryHash, query.queryKey);
          }
        }
      }
      const detail = comicAddedDetail(event);
      if (detail) {
        window.dispatchEvent(new CustomEvent("comic-added", { detail }));
      }
    };

    /**
     * Bring the tab level with the server after a time without a stream. The
     * timeline says which caches the missed events touched, so an idle server
     * costs no library download.
     */
    const catchUp = async () => {
      const since = lastEventIdRef.current;
      // Read before the refetched attention count can arm the latch.
      const latch = latchRef.current;
      const toastsBefore = troubleToasts;
      invalidateActivitySurfaces();
      invalidateAi();

      const recent = await readTimeline(CATCH_UP_LIMIT).catch(() => []);
      if (!isMounted) return;
      if (lastEventIdRef.current === since && recent.length > 0) {
        lastEventIdRef.current = recent[0].event_id;
      }
      const { events, complete } = eventsSince(recent, since);
      events.forEach(applyEvent);
      if (complete) {
        flushCollateral();
      } else {
        pendingCollateral.clear();
        pendingIssuePages.clear();
        for (const queryKey of [
          ["series"],
          ["wanted"],
          ["storyArcs"],
          ["issue-detail"],
          ["upcoming"],
        ]) {
          queryClient.invalidateQueries({ queryKey });
        }
      }
      // No missed event names a page that failed because the server was away.
      void queryClient.refetchQueries({
        type: "active",
        fetchStatus: "idle",
        predicate: ({ state }) =>
          state.status === "error" && isUnreachableError(state.error),
      });

      const trouble = openTrouble(events);
      if (!trouble || troubleToasts !== toastsBefore) return;
      const { latch: next, toast } = latchOnEvent(latch, trouble, Date.now());
      if (!toast) return;
      latchRef.current = next;
      toastTrouble(toast);
    };

    /**
     * One invalidation pass per window, however many events land in it — a run
     * that grabs forty issues costs one refetch round, not forty.
     */
    const scheduleActivityInvalidation = () => {
      if (coalesceTimeoutRef.current) return;
      coalesceTimeoutRef.current = setTimeout(() => {
        coalesceTimeoutRef.current = null;
        invalidateActivitySurfaces();
      }, ACTIVITY_COALESCE_MS);
    };

    const reconnectLater = () => {
      setIsConnected(false);
      setIsReconnecting(true);

      if (!lossTimeoutRef.current) {
        lossTimeoutRef.current = setTimeout(() => {
          lossTimeoutRef.current = null;
          if (isMounted) setConnectionLost(true);
        }, PROLONGED_LOSS_MS);
      }

      const delay = reconnectDelayRef.current;
      console.log(`[SSE] Reconnecting in ${delay}ms...`);
      reconnectTimeoutRef.current = setTimeout(setupEventSource, delay);
      reconnectDelayRef.current = Math.min(delay * 2, MAX_RECONNECT_DELAY_MS);
      return delay;
    };

    const setupEventSource = () => {
      if (!isMounted || document.hidden) return;

      if (reconnectTimeoutRef.current) {
        clearTimeout(reconnectTimeoutRef.current);
        reconnectTimeoutRef.current = null;
      }

      if (eventSourceRef.current) {
        eventSourceRef.current.close();
      }

      const apiUrl = `/api/events/stream`;
      console.log("[SSE] Connecting to:", apiUrl);

      const evtSource = new EventSource(apiUrl);
      eventSourceRef.current = evtSource;

      evtSource.onopen = () => {
        console.log("[SSE] Connection established");
        setIsConnected(true);
        setIsReconnecting(false);
        setConnectionLost(false);
        if (lossTimeoutRef.current) {
          clearTimeout(lossTimeoutRef.current);
          lossTimeoutRef.current = null;
        }

        if (needsCatchUpRef.current) {
          void catchUp();

          fetch("/api/auth/check-session")
            .then((r) => r.json())
            .then((data) => {
              if (!data.authenticated) {
                evtSource.close();
                window.location.href = "/login";
              }
            })
            .catch(() => {});
        }

        needsCatchUpRef.current = true;
        reconnectDelayRef.current = 1000;
      };

      evtSource.onerror = () => {
        console.error("[SSE] Connection error");
        // The browser gives up by itself only when it got an HTTP answer. That
        // is Comicarr refusing the tab, or a proxy whose Comicarr is away.
        const refused = evtSource.readyState === EventSource.CLOSED;
        evtSource.close();
        if (!isMounted) return;
        const delay = reconnectLater();
        if (!refused) return;
        void checkHealth().then((up) => {
          if (!up || eventSourceRef.current !== evtSource) return;
          reconnectDelayRef.current = Math.min(
            delay * 2,
            REFUSED_RECONNECT_DELAY_MS,
          );
        });
      };

      evtSource.addEventListener("activity", (e: MessageEvent) => {
        const event = parseActivityEvent(e.data);
        if (!event) return;

        lastEventIdRef.current = event.event_id;
        applyEvent(event);
        scheduleActivityInvalidation();

        const { latch, toast } = latchOnEvent(
          latchRef.current,
          event,
          Date.now(),
        );
        latchRef.current = latch;
        if (toast) toastTrouble(toast);
      });

      evtSource.addEventListener("ai_activity", (e: MessageEvent) => {
        if (!e.data) return;

        try {
          JSON.parse(e.data);
          invalidateAi();
        } catch (error) {
          console.error("[SSE] Error parsing ai_activity event:", error);
        }
      });

      evtSource.addEventListener("restart", () => {
        console.log("[SSE] Server restarting");

        addToast({
          type: "info",
          title: t`Server Restarting`,
          description: t`Comicarr is restarting. Reconnecting automatically…`,
        });
      });

      evtSource.addEventListener("shutdown", () => {
        console.log("[SSE] Server shutting down");

        addToast({
          type: "error",
          title: t`Server Shutting Down`,
          description: t`The server is shutting down. Please wait...`,
        });

        // Docker and systemd start a stopped server again.
        evtSource.close();
        reconnectLater();
      });
    };

    /**
     * A backgrounded tab has no retry pending when the operator comes back.
     * Returning to the tab is a signal the server may be up, so retry now and
     * reset the ladder instead of serving stale data.
     */
    const retryIfDisconnected = () => {
      if (!isMounted || document.hidden) return;
      const current = eventSourceRef.current;
      if (current && current.readyState !== EventSource.CLOSED) return;
      reconnectDelayRef.current = 1000;
      setupEventSource();
    };

    const releaseStream = () => {
      releaseTimeoutRef.current = null;
      if (!document.hidden) return;
      eventSourceRef.current?.close();
      if (lossTimeoutRef.current) {
        clearTimeout(lossTimeoutRef.current);
        lossTimeoutRef.current = null;
      }
    };

    /**
     * Without a last event to measure from, a returning tab would have to
     * refetch everything. Ask for one while the stream is still open.
     */
    const rememberLastEvent = async () => {
      if (lastEventIdRef.current !== null) return;
      const stream = eventSourceRef.current;
      const [latest] = await readTimeline(1).catch(() => []);
      if (stream?.readyState !== EventSource.OPEN) return;
      lastEventIdRef.current ??= latest?.event_id ?? null;
    };

    const onVisibilityChange = () => {
      if (releaseTimeoutRef.current) {
        clearTimeout(releaseTimeoutRef.current);
        releaseTimeoutRef.current = null;
      }
      if (document.hidden) {
        hiddenAt = Date.now();
        void rememberLastEvent();
        releaseTimeoutRef.current = setTimeout(
          releaseStream,
          HIDDEN_RELEASE_MS,
        );
      } else {
        // Timers stop in a frozen tab or a sleeping computer, so the stream can
        // look open here long after the server let it go.
        if (Date.now() - hiddenAt >= HIDDEN_RELEASE_MS) {
          eventSourceRef.current?.close();
        }
        retryIfDisconnected();
        flushCollateral();
      }
    };

    document.addEventListener("visibilitychange", onVisibilityChange);
    window.addEventListener("focus", retryIfDisconnected);

    // A tab opened in the background loads its data now and connects later.
    if (document.hidden) needsCatchUpRef.current = true;
    setupEventSource();

    return () => {
      isMounted = false;

      document.removeEventListener("visibilitychange", onVisibilityChange);
      window.removeEventListener("focus", retryIfDisconnected);

      for (const timer of [
        reconnectTimeoutRef,
        lossTimeoutRef,
        coalesceTimeoutRef,
        libraryTimeoutRef,
        releaseTimeoutRef,
      ]) {
        if (timer.current) {
          clearTimeout(timer.current);
          timer.current = null;
        }
      }
      pendingCollateral.clear();
      for (const { timer } of issuePages.values()) clearTimeout(timer);

      if (eventSourceRef.current) {
        console.log("[SSE] Closing connection");
        eventSourceRef.current.close();
        eventSourceRef.current = null;
      }
    };
  }, [enabled, queryClient, addToast]);

  const live: LiveConnectionState = connectionLost
    ? "lost"
    : !isConnected && isReconnecting
      ? "reconnecting"
      : "connected";

  return { isConnected, isReconnecting, connectionLost, live };
}
