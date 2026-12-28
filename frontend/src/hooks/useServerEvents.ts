import { ph, t } from "@lingui/core/macro";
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
  LIBRARY_REFRESH_MS,
  NO_TROUBLE,
  collateralKeys,
  comicAddedDetail,
  eventsSince,
  latchOnAttention,
  latchOnEvent,
  openTrouble,
  parseActivityEvent,
  type TroubleLatch,
  type TroubleToast,
} from "@/lib/activityLive";
import {
  noteToldFailure,
  recheckSeriesAdds,
  settleSeriesAdd,
  type SeriesAdd,
} from "@/lib/seriesAdds";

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
  const streamLostRef = useRef(false); // By the server, not by hiding the tab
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
    let libraryPending = false;
    let hiddenAt = Date.now();
    let troubleToasts = 0;

    const toastTrouble = ({ title, description }: TroubleToast) => {
      troubleToasts += 1;
      addToast({ type: "error", title, description });
    };

    const toastFailedAdd = ({ name }: SeriesAdd) => {
      addToast({
        type: "error",
        title: t`Failed to Add Series`,
        description: t`Couldn't add ${ph({ label: name })}`,
      });
    };

    const recheckAdds = async (wasLost: boolean) => {
      const failed = await recheckSeriesAdds(wasLost);
      if (isMounted) failed.forEach(toastFailedAdd);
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

    const flushCollateral = () => {
      for (const [key, queryKey] of pendingCollateral) {
        if (key === "series") invalidateLibrary();
        else queryClient.invalidateQueries({ queryKey });
      }
      pendingCollateral.clear();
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

    // The newest report about each series add. A timeline read may bring an
    // older one after it.
    const lastAddReports = new Map<string, TimelineEvent>();

    /**
     * What an event changes outside the activity surfaces, live or missed.
     * Returns whether the user knows from here, or from before, that an add
     * from the Search page failed.
     */
    const applyEvent = (event: TimelineEvent) => {
      for (const queryKey of collateralKeys(event)) {
        pendingCollateral.set(queryKey.join("/"), queryKey);
      }
      const detail = comicAddedDetail(event);
      if (!detail) return false;
      // Discover waits for the end of its own add, however late that comes.
      window.dispatchEvent(new CustomEvent("comic-added", { detail }));
      const last = lastAddReports.get(event.subject_id);
      // Both, as a restored or emptied database counts from the start again.
      if (
        last &&
        Number(event.event_id) <= Number(last.event_id) &&
        event.created_at <= last.created_at
      ) {
        return event.status === "failed";
      }
      lastAddReports.set(event.subject_id, event);
      const { failed, isKnown } = settleSeriesAdd(JSON.parse(detail));
      if (!failed) return isKnown;
      toastFailedAdd(failed);
      return true;
    };

    /**
     * Bring the tab level with the server after a time without a stream. The
     * timeline says which caches the missed events touched, so an idle server
     * costs no library download.
     */
    const catchUp = async (wasLost: boolean) => {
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
      const reported = new Set<TimelineEvent>();
      const toldIds = new Set<string>();
      for (const event of events) {
        const isAgain =
          event.activity === "add" &&
          event.status === "failed" &&
          toldIds.has(event.subject_id);
        if (!applyEvent(event) && !isAgain) continue;
        reported.add(event);
        toldIds.add(event.subject_id);
      }
      void recheckAdds(wasLost);
      if (complete) {
        flushCollateral();
      } else {
        pendingCollateral.clear();
        for (const queryKey of [["series"], ["wanted"], ["storyArcs"]]) {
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

      const trouble = openTrouble(
        events.filter((event) => !reported.has(event)),
      );
      if (!trouble || troubleToasts !== toastsBefore) return;
      const { latch: next, toast } = latchOnEvent(latch, trouble, Date.now());
      if (!toast) return;
      latchRef.current = next;
      toastTrouble(toast);
      if (trouble.activity === "add") noteToldFailure(trouble.subject_id);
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
          void catchUp(streamLostRef.current);

          fetch("/api/auth/check-session")
            .then((r) => r.json())
            .then((data) => {
              if (!data.authenticated) {
                evtSource.close();
                window.location.href = "/login";
              }
            })
            .catch(() => {});
        } else {
          // An add may have finished before the stream first opened.
          void recheckAdds(false);
        }

        needsCatchUpRef.current = true;
        streamLostRef.current = false;
        reconnectDelayRef.current = 1000;
      };

      evtSource.onerror = () => {
        console.error("[SSE] Connection error");
        // The browser gives up by itself only when it got an HTTP answer. That
        // is Comicarr refusing the tab, or a proxy whose Comicarr is away.
        const refused = evtSource.readyState === EventSource.CLOSED;
        streamLostRef.current = true;
        needsCatchUpRef.current = true;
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
        const isReported = applyEvent(event);
        scheduleActivityInvalidation();

        const { latch, toast } = latchOnEvent(
          latchRef.current,
          event,
          Date.now(),
        );
        latchRef.current = latch;
        // One message for one failure.
        if (!toast || isReported) return;
        toastTrouble(toast);
        if (event.activity === "add") noteToldFailure(event.subject_id);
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
        streamLostRef.current = true;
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
