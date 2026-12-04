// What the in-session circuit-breaker banner shows, derived from the live
// `session.circuit_breaker` event and, after a reload, the status route. Kept
// free of React so the rules are unit-testable.

import type { CircuitBreakerStatus } from "./circuitBreakerApi";
import type { SessionCircuitBreakerEvent } from "./events";

export interface CircuitBreakerBannerState {
  /** `"interrupted"` is fenced and resumable; `"stopped"` escalated to a hard stop. */
  stage: "interrupted" | "stopped";
  reason: string;
}

/**
 * The banner a breaker event calls for. Only an enforced interrupt or hard stop
 * fences the session; a warning, a resume, or anything in audit mode shows none.
 */
export function bannerFromEvent(
  event: SessionCircuitBreakerEvent,
): CircuitBreakerBannerState | null {
  if (event.mode !== "enforce") return null;
  if (event.action === "interrupt") return { stage: "interrupted", reason: event.reason };
  if (event.action === "escalate_stop") return { stage: "stopped", reason: event.reason };
  return null;
}

/** A fenced session's trip as the banner shows it, or `null` when this session is not fenced. */
export function bannerFromStatus(
  status: CircuitBreakerStatus,
  rootSessionId: string,
): CircuitBreakerBannerState | null {
  const trip = status.trips.find((candidate) => candidate.trip_id === rootSessionId);
  if (!trip) return null;
  // The status route does not say whether the breaker escalated, so a fence
  // reads as resumable; the stop route answers 409 if there is nothing to stop.
  return { stage: "interrupted", reason: trip.reason || `${trip.signal} limit exceeded` };
}

/**
 * The banner to show. A live event for the session is newer than anything read
 * at page load, so it wins, including a resume that clears the banner.
 */
export function resolveBanner(
  event: SessionCircuitBreakerEvent | null,
  rootSessionId: string | null,
  seeded: CircuitBreakerBannerState | null,
): CircuitBreakerBannerState | null {
  // A budget change says nothing about the fence, so it leaves the banner as it was.
  if (event !== null && event.action.startsWith("budget_")) return seeded;
  if (event !== null && event.conversationId === rootSessionId) return bannerFromEvent(event);
  return seeded;
}
