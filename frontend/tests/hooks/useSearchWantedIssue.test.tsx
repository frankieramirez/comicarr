import { describe, expect, it } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import type { ReactNode } from "react";
import { useSearchWantedIssue } from "@/hooks/useQueue";
import { server } from "../mocks/server";

const client = new QueryClient();

function wrapper({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

function refuseWith(status: number, body: Record<string, unknown>) {
  server.use(
    http.get("*/api/series/issues/I1/search-preview", () =>
      HttpResponse.json(body, { status }),
    ),
  );
}

describe("useSearchWantedIssue", () => {
  it("says in the reader's language that the series is paused", async () => {
    refuseWith(409, { status: "series_paused", error: "server text" });
    const { result } = renderHook(() => useSearchWantedIssue(), { wrapper });

    await expect(result.current.mutateAsync("I1")).rejects.toThrow(
      "This series is paused. Resume it to search for this issue.",
    );
  });

  it("passes on any other refusal", async () => {
    refuseWith(404, { error: "Wanted issue not found" });
    const { result } = renderHook(() => useSearchWantedIssue(), { wrapper });

    await expect(result.current.mutateAsync("I1")).rejects.toThrow(
      "Wanted issue not found",
    );
  });
});
