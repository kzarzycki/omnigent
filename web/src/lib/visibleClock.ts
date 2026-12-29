import { useEffect, useState } from "react";

/**
 * Run `tick` every `intervalMs` while the page is visible, and once right away when it is
 * shown again. For labels that show passing time: nobody reads them on a hidden page, so
 * unlike {@link startVisibleInterval}'s polls they always stop there.
 *
 * @returns Stops the clock.
 */
export function startVisibleClock(tick: () => void, intervalMs: number): () => void {
  if (typeof document === "undefined") return () => {};
  let timer: ReturnType<typeof setInterval> | undefined;
  const stop = (): void => {
    clearInterval(timer);
    timer = undefined;
  };
  const start = (): void => {
    if (timer === undefined) timer = setInterval(tick, intervalMs);
  };
  const onVisibilityChange = (): void => {
    if (document.visibilityState === "hidden") {
      stop();
    } else if (timer === undefined) {
      // Started first, so a `tick` that stops the clock leaves no timer behind.
      start();
      tick();
    }
  };
  if (document.visibilityState !== "hidden") start();
  document.addEventListener("visibilitychange", onVisibilityChange);
  return () => {
    stop();
    document.removeEventListener("visibilitychange", onVisibilityChange);
  };
}

/**
 * The current time in epoch milliseconds, kept fresh by {@link startVisibleClock}.
 *
 * @param intervalMs How often it advances while the page is visible.
 * @param enabled Whether the label still counts; without it no timer runs.
 */
export function useVisibleNow(intervalMs: number, enabled = true): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!enabled) return;
    return startVisibleClock(() => setNow(Date.now()), intervalMs);
  }, [intervalMs, enabled]);
  return now;
}
