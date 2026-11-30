// Display helpers shared by the circuit-breaker card, banner, and settings.

import type { BreakerStage, SnoozeDuration } from "./circuitBreakerApi";

export const STAGE_LABELS: Record<BreakerStage, string> = {
  warning: "Warning",
  interrupted: "Interrupted & fenced",
  stopped: "Escalated — session stopped",
};

export const SNOOZE_OPTIONS: readonly { duration: SnoozeDuration; label: string }[] = [
  { duration: "30m", label: "30m" },
  { duration: "2h", label: "2h" },
  { duration: "session", label: "this session" },
];

/** Epoch seconds as a local wall-clock time, e.g. `"14:35"`. */
export function formatClockTime(epochSeconds: number): string {
  return new Date(epochSeconds * 1000).toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

/**
 * A moment as a clock time, with the date when it is not today,
 * e.g. `"14:35"` or `"Dec 3, 14:35"`.
 */
export function formatUntil(epochSeconds: number, now: Date = new Date()): string {
  const at = new Date(epochSeconds * 1000);
  if (at.toDateString() === now.toDateString()) return formatClockTime(epochSeconds);
  return at.toLocaleString([], {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

/** The confirmation line after a successful resume. */
export function describeResume(duration: SnoozeDuration, snoozedUntil: number | null): string {
  // A session-long snooze has no wall-clock end worth showing.
  return duration === "session" || snoozedUntil === null
    ? "Resumed — snoozed for this session"
    : `Resumed — snoozed until ${formatClockTime(snoozedUntil)}`;
}

/** A signal's key as a short label, e.g. `"weighted_tokens"` as `"Weighted tokens"`. */
export function signalLabel(signal: string): string {
  const spaced = signal.replace(/_/g, " ");
  return spaced.charAt(0).toUpperCase() + spaced.slice(1);
}
