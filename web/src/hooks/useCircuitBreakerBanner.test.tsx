import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { getCircuitBreakerStatus, type CircuitBreakerStatus } from "@/lib/circuitBreakerApi";
import type { SessionCircuitBreakerEvent } from "@/lib/events";
import { useChatStore } from "@/store/chatStore";
import { useCircuitBreakerBanner } from "./useCircuitBreakerBanner";

vi.mock("@/lib/circuitBreakerApi", () => ({ getCircuitBreakerStatus: vi.fn() }));

let available = true;
const wrapper = ({ children }: { children: ReactNode }) => (
  <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, circuit_breaker_available: available }}>
    {children}
  </CapabilitiesProvider>
);

const fenced: CircuitBreakerStatus = {
  mode: "enforce",
  ceiling: false,
  thresholds: { session: {}, user: {} },
  trips: [
    {
      trip_id: "root",
      session_title: "Refactor",
      scope: "session",
      signal: "usd",
      reason: "$6.20 in 10m > $5.00",
      value: 6.2,
      threshold: 5,
      window_seconds: 600,
      tripped_at: 1,
      expires_at: 2,
    },
  ],
  snoozes: [],
};

function breakerEvent(overrides: Partial<SessionCircuitBreakerEvent>): SessionCircuitBreakerEvent {
  return {
    type: "session_circuit_breaker",
    conversationId: "root",
    action: "interrupt",
    scope: "session",
    signal: "usd",
    mode: "enforce",
    reason: "live reason",
    ...overrides,
  };
}

beforeEach(() => {
  available = true;
  useChatStore.setState({ circuitBreaker: null });
  vi.mocked(getCircuitBreakerStatus).mockResolvedValue({ ...fenced, trips: [] });
});

afterEach(() => {
  cleanup();
  useChatStore.setState({ circuitBreaker: null });
  vi.clearAllMocks();
});

describe("useCircuitBreakerBanner", () => {
  it("seeds the banner from the status when the session is already fenced", async () => {
    vi.mocked(getCircuitBreakerStatus).mockResolvedValue(fenced);

    const { result } = renderHook(() => useCircuitBreakerBanner("root"), { wrapper });

    expect(result.current).toBeNull();
    await waitFor(() =>
      expect(result.current).toEqual({ stage: "interrupted", reason: "$6.20 in 10m > $5.00" }),
    );
    expect(getCircuitBreakerStatus).toHaveBeenCalledOnce();
  });

  it("shows no banner when the status does not list the session", async () => {
    const { result } = renderHook(() => useCircuitBreakerBanner("root"), { wrapper });

    await waitFor(() => expect(getCircuitBreakerStatus).toHaveBeenCalled());
    expect(result.current).toBeNull();
  });

  it("follows live events: fence, escalate, then resume", () => {
    const { result } = renderHook(() => useCircuitBreakerBanner("root"), { wrapper });

    act(() => useChatStore.setState({ circuitBreaker: breakerEvent({}) }));
    expect(result.current).toEqual({ stage: "interrupted", reason: "live reason" });

    act(() => useChatStore.setState({ circuitBreaker: breakerEvent({ action: "escalate_stop" }) }));
    expect(result.current?.stage).toBe("stopped");

    act(() => useChatStore.setState({ circuitBreaker: breakerEvent({ action: "resume" }) }));
    expect(result.current).toBeNull();
  });

  it("lets a resume event clear a banner seeded from the status", async () => {
    vi.mocked(getCircuitBreakerStatus).mockResolvedValue(fenced);
    const { result } = renderHook(() => useCircuitBreakerBanner("root"), { wrapper });
    await waitFor(() => expect(result.current).not.toBeNull());

    act(() => useChatStore.setState({ circuitBreaker: breakerEvent({ action: "resume" }) }));

    expect(result.current).toBeNull();
  });

  it("does not show warnings or audit-mode actions", () => {
    const { result } = renderHook(() => useCircuitBreakerBanner("root"), { wrapper });

    act(() => useChatStore.setState({ circuitBreaker: breakerEvent({ action: "warn" }) }));
    expect(result.current).toBeNull();
    act(() => useChatStore.setState({ circuitBreaker: breakerEvent({ mode: "audit" }) }));
    expect(result.current).toBeNull();
  });

  it("ignores an event that names another session", () => {
    const { result } = renderHook(() => useCircuitBreakerBanner("root"), { wrapper });

    act(() => useChatStore.setState({ circuitBreaker: breakerEvent({ conversationId: "other" }) }));

    expect(result.current).toBeNull();
  });

  it("reads the status again for another root session", async () => {
    vi.mocked(getCircuitBreakerStatus).mockResolvedValue(fenced);
    const { result, rerender } = renderHook(({ id }) => useCircuitBreakerBanner(id), {
      wrapper,
      initialProps: { id: "root" },
    });
    await waitFor(() => expect(result.current).not.toBeNull());

    rerender({ id: "elsewhere" });

    // The first session's seed must not leak onto the next one.
    expect(result.current).toBeNull();
    await waitFor(() => expect(getCircuitBreakerStatus).toHaveBeenCalledTimes(2));
    expect(result.current).toBeNull();
  });

  it("does nothing where the server has no circuit breaker", async () => {
    available = false;
    const { result } = renderHook(() => useCircuitBreakerBanner("root"), { wrapper });

    act(() => useChatStore.setState({ circuitBreaker: breakerEvent({}) }));

    expect(result.current).toBeNull();
    expect(getCircuitBreakerStatus).not.toHaveBeenCalled();
  });

  it("keeps working when the status cannot be read", async () => {
    vi.mocked(getCircuitBreakerStatus).mockRejectedValue(new Error("boom"));
    const { result } = renderHook(() => useCircuitBreakerBanner("root"), { wrapper });
    await waitFor(() => expect(getCircuitBreakerStatus).toHaveBeenCalled());

    act(() => useChatStore.setState({ circuitBreaker: breakerEvent({}) }));

    expect(result.current?.stage).toBe("interrupted");
  });
});
