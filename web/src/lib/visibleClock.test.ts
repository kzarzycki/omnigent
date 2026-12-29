import { act, render, renderHook } from "@testing-library/react";
import { createElement, type ReactElement } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useElapsedDuration } from "@/components/blocks/ToolCard";
import {
  CompactionLoadingIndicator,
  RateLimitedSendNotice,
} from "@/components/chat/chatBubbleParts";
import { TICK_MS, useNow } from "@/hooks/useNow";
import { ROTATE_MS, useWorkingLabelTick } from "@/hooks/useWorkingLabelTick";
import { Elapsed } from "@/shell/TasksPanel";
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

  it("leaves no timer when the tick on return stops the clock", () => {
    const stop = startVisibleClock(() => stop(), 1000);
    setHidden(true);
    setHidden(false);
    expect(vi.getTimerCount()).toBe(0);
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

  const seconds = Date.UTC(2026, 0, 1) / 1000;
  const labels: [string, () => ReactElement, string, string][] = [
    ["a running step's time", () => createElement(Elapsed, { since: seconds }), "2s", "1m 2s"],
    [
      "a compaction's time",
      () => createElement(CompactionLoadingIndicator, { createdAtS: seconds }),
      "(2s)",
      "(62s)",
    ],
    [
      "a rate-limited message's countdown",
      () =>
        createElement(RateLimitedSendNotice, {
          send: {
            resendAt: (seconds + 100) * 1000,
            refused: true,
            waitsForRetry: false,
            failed: false,
            retry: () => {},
            remove: () => {},
          },
        }),
      "in 1m 38s",
      "in 38s",
    ],
  ];

  it.each(labels)(
    "stops %s, then shows the current value at once",
    (_label, element, before, after) => {
      vi.setSystemTime(seconds * 1000);
      const { container, unmount } = render(element());
      const own = vi.getTimerCount();
      expect(own).toBeGreaterThan(0);
      act(() => {
        vi.advanceTimersByTime(2000);
      });
      expect(container.textContent).toContain(before);

      act(() => setHidden(true));
      expect(vi.getTimerCount()).toBe(own - 1);
      act(() => {
        vi.advanceTimersByTime(60_000);
      });
      expect(container.textContent).toContain(before);

      act(() => setHidden(false));
      expect(container.textContent).toContain(after);
      unmount();
      expect(vi.getTimerCount()).toBe(own - 1);
    },
  );
});
