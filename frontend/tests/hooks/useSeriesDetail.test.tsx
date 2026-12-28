import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { PropsWithChildren } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { useIssueDetail } from "@/hooks/useIssueDetail";
import { useSeriesDetail } from "@/hooks/useSeries";

/** Answers everything except the series, which is on a share that stopped answering. */
function hangingSeries() {
  const signals: (AbortSignal | null | undefined)[] = [];
  vi.spyOn(globalThis, "fetch").mockImplementation((url, options) => {
    if (!String(url).includes("/api/series/"))
      return Promise.resolve(Response.json({ ComicID: "1" }));
    signals.push(options?.signal);
    return new Promise(() => {});
  });
  return signals;
}

describe("leaving a page whose series does not load", () => {
  afterEach(() => vi.restoreAllMocks());

  it.each([
    ["series", () => useSeriesDetail("1")],
    ["issue", () => useIssueDetail("1", "2")],
  ])("gives the browser connection back (%s page)", async (_page, hook) => {
    const signals = hangingSeries();
    const client = new QueryClient();
    const wrapper = ({ children }: PropsWithChildren) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const { unmount } = renderHook(() => void hook(), { wrapper });
    await waitFor(() => expect(signals).toHaveLength(1));
    expect(signals[0]?.aborted).toBe(false);

    unmount();

    expect(signals[0]?.aborted).toBe(true);
  });
});
