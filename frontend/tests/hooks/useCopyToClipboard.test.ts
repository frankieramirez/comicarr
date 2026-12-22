import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  createAllProviders,
  renderHook,
  screen,
} from "../test-utils";
import { useCopyToClipboard } from "@/hooks/use-copy-to-clipboard";

const render = () =>
  renderHook(() => useCopyToClipboard(), { wrapper: createAllProviders() });

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("useCopyToClipboard", () => {
  it("gives a second copy its full three seconds", async () => {
    vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue(undefined);
    const { result } = render();

    await act(() => result.current.copy("first"));
    act(() => vi.advanceTimersByTime(2000));
    await act(() => result.current.copy("second"));

    act(() => vi.advanceTimersByTime(1000));
    expect(result.current.isCopied).toBe(true);
    expect(result.current.text).toBe("second");

    act(() => vi.advanceTimersByTime(1999));
    expect(result.current.isCopied).toBe(true);

    act(() => vi.advanceTimersByTime(1));
    expect(result.current.isCopied).toBe(false);
  });

  it("says so when nothing could be copied", async () => {
    vi.spyOn(navigator.clipboard, "writeText").mockRejectedValue(
      new Error("denied"),
    );
    const { result } = render();

    await act(() => result.current.copy("text"));

    expect(result.current.isCopied).toBe(false);
    expect(screen.getByText(/Couldn't copy/)).toBeTruthy();
  });
});
