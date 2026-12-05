import { describe, expect, it } from "vitest";
import type { CircuitBreakerStatus } from "./circuitBreakerApi";
import { bannerFromEvent, bannerFromStatus, resolveBanner } from "./circuitBreakerBanner";
import type { SessionCircuitBreakerEvent } from "./events";

function event(overrides: Partial<SessionCircuitBreakerEvent> = {}): SessionCircuitBreakerEvent {
  return {
    type: "session_circuit_breaker",
    conversationId: "root",
    action: "interrupt",
    scope: "session",
    signal: "usd",
    mode: "enforce",
    reason: "$6.20 in 10m > $5.00",
    ...overrides,
  };
}

function status(trips: CircuitBreakerStatus["trips"]): CircuitBreakerStatus {
  return {
    mode: "enforce",
    ceiling: false,
    thresholds: { session: {}, user: {} },
    trips,
    snoozes: [],
  };
}

const trip = {
  trip_id: "root",
  session_title: null,
  scope: "session" as const,
  signal: "usd",
  reason: "$6.20 in 10m > $5.00",
  value: 6.2,
  threshold: 5,
  window_seconds: 600,
  tripped_at: 1,
  expires_at: 2,
};

describe("bannerFromEvent", () => {
  it("fences on an enforced interrupt and a hard stop", () => {
    expect(bannerFromEvent(event())).toEqual({
      stage: "interrupted",
      reason: "$6.20 in 10m > $5.00",
    });
    expect(bannerFromEvent(event({ action: "escalate_stop", reason: "still burning" }))).toEqual({
      stage: "stopped",
      reason: "still burning",
    });
  });

  it.each(["warn", "resume"] as const)("shows nothing for %s", (action) => {
    expect(bannerFromEvent(event({ action }))).toBeNull();
  });

  it.each(["interrupt", "escalate_stop"] as const)(
    "shows nothing for %s in audit mode",
    (action) => {
      expect(bannerFromEvent(event({ action, mode: "audit" }))).toBeNull();
    },
  );
});

describe("bannerFromStatus", () => {
  it("shows the trip of the root session", () => {
    expect(bannerFromStatus(status([{ ...trip, trip_id: "other" }, trip]), "root")).toEqual({
      stage: "interrupted",
      reason: "$6.20 in 10m > $5.00",
    });
  });

  it("falls back to the signal when the trip has no reason", () => {
    expect(bannerFromStatus(status([{ ...trip, reason: "" }]), "root")?.reason).toBe(
      "usd limit exceeded",
    );
  });

  it("shows nothing when the session is not fenced", () => {
    expect(bannerFromStatus(status([{ ...trip, trip_id: "other" }]), "root")).toBeNull();
    expect(bannerFromStatus(status([]), "root")).toBeNull();
  });
});

describe("resolveBanner", () => {
  const seeded = { stage: "interrupted" as const, reason: "from status" };

  it("uses the seed until an event arrives", () => {
    expect(resolveBanner(null, "root", seeded)).toBe(seeded);
  });

  it("lets a live event replace the seed, including a resume that clears it", () => {
    expect(resolveBanner(event({ action: "escalate_stop" }), "root", seeded)?.stage).toBe(
      "stopped",
    );
    expect(resolveBanner(event({ action: "resume" }), "root", seeded)).toBeNull();
    expect(resolveBanner(event({ action: "warn" }), "root", seeded)).toBeNull();
  });

  it("ignores an event for another session", () => {
    expect(resolveBanner(event({ conversationId: "other" }), "root", seeded)).toBe(seeded);
    // A budget grant or revoke says nothing about the fence.
    expect(resolveBanner(event({ action: "budget_grant" }), "root", seeded)).toBe(seeded);
    expect(resolveBanner(event({ action: "budget_revoke" }), "root", null)).toBeNull();
    expect(resolveBanner(event({ conversationId: "other" }), "root", null)).toBeNull();
  });
});
