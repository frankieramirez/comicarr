import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { STUCK_REFETCH_MS, createPacedRefresh } from "@/lib/pacedRefresh";

const PACE = { burst: 3, gap: 0, every: 1_000 };

beforeEach(() => {
  vi.useFakeTimers();
});
afterEach(() => {
  vi.useRealTimers();
});

describe("paced refresh", () => {
  it("goes on after a refetch that never gets an answer or fails", async () => {
    const paced = createPacedRefresh();
    const refetch = vi
      .fn<() => Promise<unknown>>()
      .mockReturnValueOnce(new Promise(() => {}))
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValue(null);
    paced.request("page", PACE, refetch);
    paced.request("page", PACE, refetch);
    await vi.advanceTimersByTimeAsync(STUCK_REFETCH_MS / 2);
    expect(refetch).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(STUCK_REFETCH_MS);
    expect(refetch).toHaveBeenCalledTimes(2);
    paced.request("page", PACE, refetch);
    await vi.advanceTimersByTimeAsync(0);
    expect(refetch).toHaveBeenCalledTimes(3);
  });

  it("keeps one page's pace from another's, and does nothing once stopped", async () => {
    const paced = createPacedRefresh();
    const busy = vi.fn(() => Promise.resolve());
    const other = vi.fn(() => Promise.resolve());
    for (let i = 0; i < 10; i += 1) {
      paced.request("busy", PACE, busy);
      await vi.advanceTimersByTimeAsync(0);
    }
    paced.request("other", PACE, other);
    expect(busy).toHaveBeenCalledTimes(PACE.burst);
    expect(other).toHaveBeenCalledTimes(1);

    paced.stop();
    await vi.advanceTimersByTimeAsync(60_000);
    expect(busy).toHaveBeenCalledTimes(PACE.burst);
  });
});
