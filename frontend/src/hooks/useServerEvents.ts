import { ph, t } from "@lingui/core/macro";
import { useEffect, useRef, useState } from "react";
import { useQueryClient, type Query } from "@tanstack/react-query";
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
  ACTIVITY_PACE,
  CATCH_UP_LIMIT,
  IMPORTED_LIST_PACE,
  ISSUE_LIST_KEYS,
  ISSUE_PACE,
  LIBRARY_PACE,
  NO_TROUBLE,
  collateralKeys,
  comicAddedDetail,
  eventsSince,
  issueKeys,
  latchOnAttention,
  latchOnEvent,
  listsIssue,
  movesIssue,
  openTrouble,
  parseActivityEvent,
  type TroubleLatch,
  type TroubleToast,
} from "@/lib/activityLive";
import { createPacedRefresh } from "@/lib/pacedRefresh";
import { createRefetchChanged } from "@/lib/refetchChanged";
import {
  checkSeriesAdds,
  getLastAttempt,
  noteToldFailure,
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

/** At most one sign-in check in this time, however many requests fail. */
export const SIGN_IN_CHECK_MS = 5_000;

/**
 * How long a page must be open before it is loaded again for a proxy. Until
 * then a rate limit may still refuse the many requests of a page load.
 */
export const PROXY_RELOAD_MS = 30_000;

/** Until the user closes it. */
const SIGNED_OUT_TOAST_MS = 24 * 60 * 60 * 1000;

const AI_INVALIDATION_KEYS = [
  ["ai", "activity"],
  ["ai", "status"],
  ["ai", "recommendations"],
  ["dashboard"],
];

/** The series an arc is missing. Reading them asks Comic Vine. */
const ARC_MISSING = "missing";

/**
 * What a change to an issue, a series or an arc can make out of date. The
 * library list is left out because it is large.
 */
function isChangeable({ queryKey: [root, id, part] }: Query): boolean {
  if (root === "series") return id !== undefined && id !== "names" && !part;
  if (root === "storyArcs") return part !== ARC_MISSING;
  return root === "wanted" || root === "issue-detail" || root === "upcoming";
}

/** Asks without following a redirect to a sign-in page. */
const ask = (path: string) => fetch(path, { redirect: "manual" });

/**
 * True for a sign-in proxy that stands in front of Comicarr and wants a new
 * sign-in. Comicarr itself never answers a page or the session check like this.
 */
const isTurnedAway = ({ type, status }: Response) =>
  type === "opaqueredirect" || status === 401 || status === 403;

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
  const { addToast, removeToast } = useToast();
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
    const paced = createPacedRefresh();
    const refetch = createRefetchChanged(queryClient);
    const startedAt = Date.now();
    let checkedAt = 0;
    let sentToLogin = false;
    let signedOutToast: string | null = null;
    let typedOn = "";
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

    /** Refetch the library lists alone: `exact` spares open series pages. */
    const refreshLibrary = () =>
      paced.request("library", LIBRARY_PACE, () =>
        Promise.all([
          refetch({ queryKey: ["series"], exact: true }),
          refetch({ queryKey: ["series", "names"] }),
        ]),
      );

    const flushCollateral = () => {
      for (const [key, queryKey] of pendingCollateral) {
        if (key === "series") refreshLibrary();
        else {
          paced.request(key, ACTIVITY_PACE, () => refetch({ queryKey }));
        }
      }
      pendingCollateral.clear();
      for (const [hash, queryKey] of pendingIssuePages) {
        if (hash === "series") {
          paced.request("imported", IMPORTED_LIST_PACE, async () =>
            refreshLibrary(),
          );
        } else {
          paced.request(`issue:${hash}`, ISSUE_PACE, () =>
            refetch({ queryKey, exact: true }),
          );
        }
      }
      pendingIssuePages.clear();
    };

    /**
     * Refetch the narrative feed and every projection derived beside it, as
     * one batch. Also flushes whatever collateral caches the coalesced burst
     * touched (series/arc adds and refreshes).
     */
    const refreshActivitySurfaces = () => {
      if (coalesceTimeoutRef.current) {
        clearTimeout(coalesceTimeoutRef.current);
        coalesceTimeoutRef.current = null;
      }
      paced.request("activity", ACTIVITY_PACE, () =>
        Promise.all(
          ACTIVITY_INVALIDATION_KEYS.map((queryKey) => refetch({ queryKey })),
        ),
      );
      flushCollateral();
    };

    const invalidateAi = () => {
      for (const queryKey of AI_INVALIDATION_KEYS) {
        queryClient.invalidateQueries({ queryKey });
      }
    };

    /**
     * What an event changes outside the activity surfaces, live or missed.
     * Returns whether the user knows from here, or from before, that an add
     * from the Search page failed.
     */
    const applyEvent = (event: TimelineEvent, lastAttempt?: number) => {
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
            // A list on its first load may still get the old row.
            predicate: ({ state, queryKey }) =>
              listsIssue(state.data, event.subject_id) ||
              (state.data === undefined &&
                state.fetchStatus === "fetching" &&
                queryKey[2] !== ARC_MISSING),
          })) {
            pendingIssuePages.set(query.queryHash, query.queryKey);
          }
        }
      }
      const detail = comicAddedDetail(event);
      if (!detail) return false;
      // Discover waits for the end of its own add, however late that comes.
      window.dispatchEvent(new CustomEvent("comic-added", { detail }));
      const { failed, isKnown } = settleSeriesAdd(event, lastAttempt);
      if (failed) toastFailedAdd(failed);
      return isKnown;
    };

    /**
     * A change made on another device or in another tab writes no event, so
     * read the page on screen again, and the others when they are next opened.
     * A change that is being saved here refetches by itself.
     */
    const rereadPages = () =>
      paced.request("missed", ISSUE_PACE, () =>
        queryClient.invalidateQueries({
          predicate: (query) =>
            isChangeable(query) &&
            query.state.status === "success" &&
            query.state.fetchStatus === "idle",
          refetchType: queryClient.isMutating() > 0 ? "none" : "active",
        }),
      );

    /**
     * Bring the tab level with the server after a time without a stream. The
     * timeline says which caches the missed events touched, so an idle server
     * costs no library download.
     */
    const catchUp = async () => {
      const since = lastEventIdRef.current;
      const lastAttempt = getLastAttempt();
      // Read before the refetched attention count can arm the latch.
      const latch = latchRef.current;
      const toastsBefore = troubleToasts;
      refreshActivitySurfaces();
      invalidateAi();

      const recent = await readTimeline(CATCH_UP_LIMIT).catch(() => []);
      if (!isMounted) return;
      if (lastEventIdRef.current === since && recent.length > 0) {
        lastEventIdRef.current = recent[0].event_id;
      }
      const { events, complete } = eventsSince(recent, since);
      const toldIds = new Set(
        events
          .filter((event) => applyEvent(event, lastAttempt))
          .map((event) => event.subject_id),
      );
      if (complete) {
        flushCollateral();
        rereadPages();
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
          void refetch({ queryKey });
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
        events.filter(
          (event) =>
            event.activity !== "add" ||
            event.subject_type !== "series" ||
            !toldIds.has(event.subject_id),
        ),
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
        refreshActivitySurfaces();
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

    /**
     * Without a session the page would stay as it was and say nothing. Loading
     * it again leads to the sign-in page, and from there back to this page.
     */
    const leaveIfSignedOut = async () => {
      try {
        const response = await ask("/api/auth/check-session");
        if (isTurnedAway(response)) {
          if (Date.now() - startedAt < PROXY_RELOAD_MS) return;
          // A proxy that lets the page through would only show it again.
          if (!isTurnedAway(await ask(window.location.pathname))) return;
        } else {
          if (!response.ok) return;
          const { authenticated } = await response.json();
          if (authenticated === true && signedOutToast !== null) {
            removeToast(signedOutToast);
            signedOutToast = null;
          }
          if (authenticated !== false) return;
        }
        if (!isMounted) return;
        // What the user typed on this page would be lost.
        if (typedOn === window.location.pathname) {
          signedOutToast ??= addToast({
            type: "error",
            title: t`You are signed out`,
            description: t`This page stays open so that you do not lose what you entered. Sign in to Comicarr in another tab, then go on here.`,
            duration: SIGNED_OUT_TOAST_MS,
          });
          return;
        }
        // Once: a page with unsaved settings makes the browser ask first.
        if (sentToLogin) return;
        sentToLogin = true;
        eventSourceRef.current?.close();
        window.location.reload();
      } catch {
        // Not an answer from Comicarr.
      }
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

          void leaveIfSignedOut();
        }
        // An add may have finished without a stream.
        checkSeriesAdds((add) => isMounted && toastFailedAdd(add));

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
        void leaveIfSignedOut();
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
        reconnectLater();
      });
    };

    // An open stream stays open when the session ends. What shows it then is a
    // request that fails, and every page asks for something each half minute.
    const stopWatching = queryClient.getQueryCache().subscribe((event) => {
      if (event.type !== "updated" || event.action.type !== "error") return;
      if (Date.now() - checkedAt < SIGN_IN_CHECK_MS) return;
      checkedAt = Date.now();
      void leaveIfSignedOut();
    });

    const onInput = () => {
      typedOn = window.location.pathname;
    };

    /**
     * A backgrounded tab has no retry pending when the operator comes back.
     * Returning to the tab is a signal the server may be up, so retry now and
     * reset the ladder instead of serving stale data.
     */
    const retryIfDisconnected = () => {
      if (!isMounted || document.hidden) return;
      // The user may come from the tab where they signed in.
      if (signedOutToast !== null) void leaveIfSignedOut();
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
        paced.resume();
      }
    };

    document.addEventListener("visibilitychange", onVisibilityChange);
    window.addEventListener("focus", retryIfDisconnected);
    document.addEventListener("input", onInput);

    // A tab opened in the background loads its data now and connects later.
    if (document.hidden) needsCatchUpRef.current = true;
    setupEventSource();

    return () => {
      isMounted = false;
      stopWatching();

      document.removeEventListener("visibilitychange", onVisibilityChange);
      window.removeEventListener("focus", retryIfDisconnected);
      document.removeEventListener("input", onInput);

      for (const timer of [
        reconnectTimeoutRef,
        lossTimeoutRef,
        coalesceTimeoutRef,
        releaseTimeoutRef,
      ]) {
        if (timer.current) {
          clearTimeout(timer.current);
          timer.current = null;
        }
      }
      pendingCollateral.clear();
      paced.stop();

      if (eventSourceRef.current) {
        console.log("[SSE] Closing connection");
        eventSourceRef.current.close();
        eventSourceRef.current = null;
      }
    };
  }, [enabled, queryClient, addToast, removeToast]);

  const live: LiveConnectionState = connectionLost
    ? "lost"
    : !isConnected && isReconnecting
      ? "reconnecting"
      : "connected";

  return { isConnected, isReconnecting, connectionLost, live };
}
