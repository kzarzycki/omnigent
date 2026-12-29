import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useElapsedDuration } from "@/components/blocks/ToolCard";
import { TICK_MS, useNow } from "@/hooks/useNow";
import { ROTATE_MS, useWorkingLabelTick } from "@/hooks/useWorkingLabelTick";
import { startVisibleClock } from "./visibleClock";

function setHidden(hidden: boolean): void {
  Object.defineProperty(document, "visibilityState", {
    configurable: true,
    get: () => (hidden ? "hidden" : "visible"),
  });
  document.dispatchEvent(new Event("visibilitychange"));
}

beforeEach(() => vi.useFakeTimers());

afterEach(() => {
  Reflect.deleteProperty(document, "visibilityState");
  vi.useRealTimers();
});

describe("startVisibleClock", () => {
  it("has no timer while hidden, and ticks once at once on return", () => {
    const tick = vi.fn();
    const stop = startVisibleClock(tick, 1000);
    vi.advanceTimersByTime(2000);
    expect(tick).toHaveBeenCalledTimes(2);

    setHidden(true);
    expect(vi.getTimerCount()).toBe(0);
    vi.advanceTimersByTime(3_600_000);
    expect(tick).toHaveBeenCalledTimes(2);

    setHidden(false);
    expect(tick).toHaveBeenCalledTimes(3);
    vi.advanceTimersByTime(1000);
    expect(tick).toHaveBeenCalledTimes(4);

    stop();
    setHidden(true);
    setHidden(false);
    vi.advanceTimersByTime(5000);
    expect(tick).toHaveBeenCalledTimes(4);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("starts no timer on a page that opens hidden", () => {
    setHidden(true);
    const tick = vi.fn();
    const stop = startVisibleClock(tick, 1000);
    expect(vi.getTimerCount()).toBe(0);
    setHidden(false);
    expect(tick).toHaveBeenCalledTimes(1);
    expect(vi.getTimerCount()).toBe(1);
    stop();
  });

  it("keeps one timer when the page is reported visible twice", () => {
    const stop = startVisibleClock(vi.fn(), 1000);
    setHidden(false);
    expect(vi.getTimerCount()).toBe(1);
    stop();
  });
});

describe("clocks on a hidden page", () => {
  it.each([
    ["relative times", () => useNow().getTime(), TICK_MS],
    ["the working label", () => useWorkingLabelTick(), ROTATE_MS],
    ["a running tool's time", () => useElapsedDuration(0), 500],
  ] as const)("stops %s, then shows the current value at once", (_clock, useClock, interval) => {
    const { result, unmount } = renderHook(() => useClock());
    expect(vi.getTimerCount()).toBe(1);
    act(() => setHidden(true));
    expect(vi.getTimerCount()).toBe(0);
    const before = result.current as number;
    act(() => {
      vi.advanceTimersByTime(interval * 10);
    });
    expect(result.current).toBe(before);
    act(() => setHidden(false));
    expect(result.current as number).toBeGreaterThan(before);
    unmount();
    expect(vi.getTimerCount()).toBe(0);
  });
});
