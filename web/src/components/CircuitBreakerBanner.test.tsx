import userEvent from "@testing-library/user-event";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import {
  getCircuitBreakerStatus,
  resumeTrip,
  resumeWithBudget,
  stopTrip,
} from "@/lib/circuitBreakerApi";
import type * as useSessionModule from "@/hooks/useSession";
import { useChatStore } from "@/store/chatStore";
import { CircuitBreakerBanner, CircuitBreakerBannerSlot } from "./CircuitBreakerBanner";

vi.mock("@/lib/circuitBreakerApi", () => ({
  getCircuitBreakerStatus: vi.fn(),
  resumeTrip: vi.fn(),
  stopTrip: vi.fn(),
  resumeWithBudget: vi.fn(),
  getTreeBudget: vi.fn().mockResolvedValue(null),
}));
// The viewed session is its own root unless a test says otherwise.
vi.mock("@/hooks/useSession", async (importActual) => ({
  ...(await importActual<typeof useSessionModule>()),
  useActiveRootSessionId: (id: string | null | undefined) => id ?? null,
}));

beforeEach(() => {
  vi.mocked(resumeTrip).mockResolvedValue({
    trip_id: "root",
    lifted: true,
    snoozed_until: 1_700_000_000,
  });
  vi.mocked(stopTrip).mockResolvedValue({ trip_id: "root", lifted: false, snoozed_until: null });
  vi.mocked(getCircuitBreakerStatus).mockResolvedValue({
    mode: "enforce",
    ceiling: false,
    thresholds: { session: {}, user: {} },
    trips: [],
    snoozes: [],
  });
});

afterEach(() => {
  cleanup();
  useChatStore.setState({ circuitBreaker: null });
  vi.clearAllMocks();
});

describe("CircuitBreakerBanner", () => {
  it("says why the session is fenced and offers Resume and Hard Stop", async () => {
    render(
      <CircuitBreakerBanner
        tripId="root"
        banner={{ stage: "interrupted", reason: "$6.20 in 10m > $5.00" }}
      />,
    );

    expect(screen.getByTestId("circuit-breaker-banner")).toHaveTextContent(
      "Circuit breaker fenced this session — $6.20 in 10m > $5.00",
    );
    await userEvent.click(screen.getByRole("button", { name: "2h" }));
    await waitFor(() => expect(resumeTrip).toHaveBeenCalledWith("root", "2h"));
    expect(await screen.findByTestId("circuit-breaker-confirmation")).toBeInTheDocument();
  });

  it("hard-stops the session", async () => {
    render(<CircuitBreakerBanner tripId="root" banner={{ stage: "interrupted", reason: "r" }} />);

    await userEvent.click(screen.getByRole("button", { name: "Hard Stop Now" }));

    await waitFor(() => expect(stopTrip).toHaveBeenCalledWith("root"));
  });

  it.each([
    ["30m", "30m"],
    ["this session", "session"],
  ] as const)("resumes with %s", async (name, duration) => {
    render(<CircuitBreakerBanner tripId="root" banner={{ stage: "interrupted", reason: "r" }} />);

    await userEvent.click(screen.getByRole("button", { name }));

    await waitFor(() => expect(resumeTrip).toHaveBeenCalledWith("root", duration));
  });

  it.each([
    ["3× for 2h", { multiplier: 3, ttl: "2h" }],
    ["Exempt for 2h", { exempt: true, ttl: "2h" }],
  ] as const)("resumes and raises the tree limit with %s", async (name, budget) => {
    vi.mocked(resumeWithBudget).mockResolvedValue({
      trip_id: "root",
      lifted: true,
      snoozed_until: null,
      budget: {
        trip_id: "root",
        session_title: null,
        limit_usd: 15,
        exempt: false,
        granted_by: "alice",
        granted_at: 1_700_000_000,
        expires_at: 1_700_007_200,
        description: "$15.00 limit",
      },
    });
    render(<CircuitBreakerBanner tripId="root" banner={{ stage: "interrupted", reason: "r" }} />);

    await userEvent.click(screen.getByRole("button", { name }));

    await waitFor(() => expect(resumeWithBudget).toHaveBeenCalledWith("root", budget));
    expect(resumeTrip).not.toHaveBeenCalled();
    expect(await screen.findByTestId("circuit-breaker-confirmation")).toHaveTextContent(
      "approved by alice",
    );
  });

  it("shows a refused raise and keeps the controls", async () => {
    vi.mocked(resumeWithBudget).mockRejectedValue(new Error("reserved for the session's owner"));
    render(<CircuitBreakerBanner tripId="root" banner={{ stage: "interrupted", reason: "r" }} />);

    await userEvent.click(screen.getByRole("button", { name: "2× for 2h" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("reserved for the session's owner");
    expect(screen.getByRole("button", { name: "2× for 2h" })).toBeEnabled();
  });

  it("hides Hard Stop once the breaker escalated to a stop", () => {
    render(<CircuitBreakerBanner tripId="root" banner={{ stage: "stopped", reason: "r" }} />);

    expect(screen.getByRole("button", { name: "30m" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Hard Stop Now" })).toBeNull();
  });

  it("shows an API failure and keeps the controls", async () => {
    vi.mocked(resumeTrip).mockRejectedValue(new Error("Not the session owner"));
    render(<CircuitBreakerBanner tripId="root" banner={{ stage: "interrupted", reason: "r" }} />);

    await userEvent.click(screen.getByRole("button", { name: "30m" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("Not the session owner");
    expect(screen.getByRole("button", { name: "30m" })).toBeEnabled();
  });
});

describe("CircuitBreakerBannerSlot", () => {
  function renderSlot(available: boolean | undefined, conversationId: string | null = "root") {
    return render(
      <CapabilitiesProvider
        info={{ ...FALLBACK_SERVER_INFO, circuit_breaker_available: available }}
      >
        <CircuitBreakerBannerSlot conversationId={conversationId} />
      </CapabilitiesProvider>,
    );
  }

  it("shows the banner for a fence announced on the stream", async () => {
    renderSlot(true);
    expect(screen.queryByTestId("circuit-breaker-banner")).toBeNull();

    useChatStore.setState({
      circuitBreaker: {
        type: "session_circuit_breaker",
        conversationId: "root",
        action: "escalate_stop",
        scope: "session",
        signal: "usd",
        mode: "enforce",
        reason: "still burning",
      },
    });

    expect(await screen.findByTestId("circuit-breaker-banner")).toHaveTextContent("still burning");
    expect(screen.queryByRole("button", { name: "Hard Stop Now" })).toBeNull();
  });

  it("renders nothing, and asks for nothing, where the server has no breaker", () => {
    renderSlot(false);
    expect(screen.queryByTestId("circuit-breaker-banner")).toBeNull();
    expect(getCircuitBreakerStatus).not.toHaveBeenCalled();
  });

  it("renders nothing without a session", () => {
    renderSlot(true, null);
    expect(getCircuitBreakerStatus).not.toHaveBeenCalled();
  });

  it("wraps active controls in a non-shrinking layered slot for mobile layout", () => {
    const { container } = renderSlot(true);
    const slot = container.querySelector("[data-circuit-breaker-slot]");
    expect(slot).not.toBeNull();
    expect(slot?.className).toContain("relative");
    expect(slot?.className).toContain("z-20");
    expect(slot?.className).toContain("shrink-0");
    expect(screen.getByRole("button", { name: "Set burn-rate budget" })).toBeInTheDocument();
  });
});
