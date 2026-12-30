import { describe, expect, it } from "vitest";
import { http, HttpResponse } from "msw";
import { QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { server } from "../mocks/server";
import { act, createTestQueryClient, renderHook, waitFor } from "../test-utils";
import {
  useInteractiveReview,
  useInteractiveSearch,
} from "@/hooks/useInteractiveSearch";
import { ToastProvider } from "@/components/ui/toast";

const SERIES = { entityType: "series", entityId: "s1" } as const;

function setUp(state = "running") {
  const stopped: string[] = [];
  let answerStart = () => {};
  const started = new Promise<void>((resolve) => (answerStart = resolve));
  server.use(
    http.post("/api/search/interactive", async () => {
      await started;
      return HttpResponse.json({ session_id: "session-1", state: "queued" });
    }),
    http.get("/api/search/interactive/session-1", () =>
      HttpResponse.json({
        session_id: "session-1",
        state,
        progress: {},
        candidates: [],
      }),
    ),
    http.delete("/api/search/interactive/:id", ({ params }) => {
      stopped.push(String(params.id));
      return HttpResponse.json({ success: true });
    }),
  );
  const queryClient = createTestQueryClient();
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>
      <ToastProvider>{children}</ToastProvider>
    </QueryClientProvider>
  );
  const hook = renderHook(
    () => {
      const review = useInteractiveReview();
      const { sessionId } = review.reviewSheetProps;
      return { ...review, session: useInteractiveSearch(sessionId) };
    },
    { wrapper },
  );
  return { ...hook, stopped, answerStart };
}

const settle = () => new Promise((resolve) => setTimeout(resolve, 50));

describe("useInteractiveReview", () => {
  it.each(["closed", "left", "unloaded"])(
    "stops a running series search when its review is %s",
    async (how) => {
      const { result, unmount, stopped, answerStart } = setUp();
      answerStart();
      await act(() => result.current.startReview({}, SERIES));
      await waitFor(() =>
        expect(result.current.session.data?.state).toBe("running"),
      );
      expect(stopped).toEqual([]);

      if (how === "closed") {
        act(() => result.current.reviewSheetProps.onClose());
      } else if (how === "left") {
        unmount();
      } else {
        window.dispatchEvent(new Event("pagehide"));
      }

      await waitFor(() => expect(stopped).toEqual(["session-1"]));
    },
  );

  it("stops a series search that was closed before it had an id", async () => {
    const { result, stopped, answerStart } = setUp();
    let start: Promise<void> | undefined;
    act(() => {
      start = result.current.startReview({}, SERIES);
    });
    act(() => result.current.reviewSheetProps.onClose());
    answerStart();
    await act(async () => start);

    await waitFor(() => expect(stopped).toEqual(["session-1"]));
    expect(result.current.reviewSheetProps.sessionId).toBeNull();
  });

  it("leaves a finished series search and a search for one issue alone", async () => {
    for (const [target, state] of [
      [SERIES, "complete"],
      [{ entityType: "issue", entityId: "i1" }, "running"],
    ] as const) {
      const { result, unmount, stopped, answerStart } = setUp(state);
      answerStart();
      await act(() => result.current.startReview({}, target));
      await waitFor(() =>
        expect(result.current.session.data?.state).toBe(state),
      );
      act(() => result.current.reviewSheetProps.onClose());
      await settle();
      expect(stopped).toEqual([]);
      unmount();
    }
  });
});
