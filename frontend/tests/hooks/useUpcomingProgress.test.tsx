import { describe, expect, it } from "vitest";
import { http, HttpResponse } from "msw";
import { QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { server } from "../mocks/server";
import { createTestQueryClient } from "../test-utils";
import { progressInterval, useUpcoming } from "@/hooks/useQueue";
import type { UpcomingIssue } from "@/types";

const row = (download: UpcomingIssue["download"]) =>
  ({ IssueID: "1", Status: "Snatched", download }) as UpcomingIssue;
const running = (percent: number | null) =>
  row({ phase: "downloading", percent, time_left: null });

describe("progressInterval", () => {
  it.each([
    ["nothing is read yet", undefined, 0, false],
    ["the week is empty", [], 1, false],
    ["nothing is downloading", [row(null)], 1, false],
    [
      "a file is being imported",
      [row({ phase: "importing", percent: null, time_left: null })],
      1,
      false,
    ],
    ["the client was only just asked", [running(null)], 1, 2_000],
    ["the client cannot say", [running(null)], 2, 15_000],
    ["the percentage is known", [running(40)], 1, 15_000],
  ])("when %s", (_name, data, dataUpdateCount, expected) => {
    expect(progressInterval({ data, dataUpdateCount })).toBe(expected);
  });
});

it("shows the percentage without a reload of the page", async () => {
  let reads = 0;
  server.use(
    http.get("/api/upcoming", () =>
      HttpResponse.json([running(++reads === 1 ? null : 64)]),
    ),
  );
  const client = createTestQueryClient();
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  const { result } = renderHook(() => useUpcoming(true), { wrapper });
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  expect(result.current.data?.[0].download?.percent).toBeNull();
  await waitFor(
    () => expect(result.current.data?.[0].download?.percent).toBe(64),
    { timeout: 4_000 },
  );
  expect(reads).toBe(2);
});
