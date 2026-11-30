import userEvent from "@testing-library/user-event";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { resumeTrip, stopTrip, type CircuitBreakerCardData } from "@/lib/circuitBreakerApi";
import { CircuitBreakerCard } from "./CircuitBreakerCard";

vi.mock("@/lib/circuitBreakerApi", () => ({ resumeTrip: vi.fn(), stopTrip: vi.fn() }));

function card(overrides: Partial<CircuitBreakerCardData> = {}): CircuitBreakerCardData {
  return {
    trip_id: "sess_root",
    stage: "interrupted",
    scope: "session",
    signal: "usd",
    mode: "enforce",
    summary: "$6.20 in 10m > $5.00",
    value: 6.2,
    threshold: 5,
    window_seconds: 600,
    session_title: "Refactor billing",
    harness: "claude-code",
    model: "opus",
    host: "devbox",
    contributors: [
      { session_id: "sess_a", title: "Indexer", usd: 3.1, weighted_tokens: 1_500_000 },
      { session_id: "sess_b", title: null, usd: 2, weighted_tokens: 900 },
      { session_id: "sess_c", usd: 1, weighted_tokens: 10 },
      { session_id: "sess_d", title: "Hidden fourth", usd: 0.1, weighted_tokens: 1 },
    ],
    tool_calls: [
      { tool: "Bash", args: "pytest -x", status: "ok" },
      { tool: "Edit", args: "a.py", status: "error" },
      { tool: "Read", args: "b.py", status: "pending" },
      { tool: "Grep", args: "foo", status: "ok" },
      { tool: "Write", args: "c.py", status: "ok" },
      { tool: "Hidden sixth", args: "", status: "ok" },
    ],
    ...overrides,
  };
}

function renderCard(data: CircuitBreakerCardData, onResolved?: () => void) {
  return render(
    <MemoryRouter>
      <CircuitBreakerCard card={data} onResolved={onResolved} />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  vi.mocked(resumeTrip).mockResolvedValue({
    trip_id: "sess_root",
    lifted: true,
    snoozed_until: 1_700_000_000,
  });
  vi.mocked(stopTrip).mockResolvedValue({
    trip_id: "sess_root",
    lifted: false,
    snoozed_until: null,
  });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("CircuitBreakerCard", () => {
  it("shows the burn stats, session link, chips, contributors, and tool calls", () => {
    renderCard(card());

    expect(screen.getByTestId("circuit-breaker-stage")).toHaveTextContent("Interrupted & fenced");
    expect(screen.getByTestId("circuit-breaker-summary")).toHaveTextContent("$6.20 in 10m > $5.00");
    expect(screen.getByRole("link", { name: "Refactor billing" })).toHaveAttribute(
      "href",
      "/c/sess_root",
    );
    const chips = within(screen.getByRole("list", { name: "Session details" }));
    expect(chips.getByText("claude-code")).toBeInTheDocument();
    expect(chips.getByText("opus")).toBeInTheDocument();
    expect(chips.getByText("devbox")).toBeInTheDocument();

    // Only the top three contributors; an untitled one falls back to its id.
    const contributors = within(screen.getByRole("region", { name: "Top contributing sessions" }));
    expect(contributors.getByRole("link", { name: "Indexer" })).toHaveAttribute(
      "href",
      "/c/sess_a",
    );
    expect(contributors.getByText(/\$3\.10 · 1\.5M tokens/)).toBeInTheDocument();
    expect(contributors.getByRole("link", { name: "sess_b" })).toBeInTheDocument();
    expect(contributors.getByRole("link", { name: "sess_c" })).toBeInTheDocument();
    expect(contributors.queryByText("Hidden fourth")).toBeNull();

    // Only the last five tool calls, each with its status.
    const calls = within(screen.getByRole("region", { name: "Last tool calls" })).getAllByRole(
      "listitem",
    );
    expect(calls).toHaveLength(5);
    expect(within(calls[0]).getByRole("img", { name: "ok" })).toBeInTheDocument();
    expect(within(calls[1]).getByRole("img", { name: "error" })).toBeInTheDocument();
    expect(within(calls[2]).getByRole("img", { name: "pending" })).toBeInTheDocument();
    expect(within(calls[0]).getByText("pytest -x")).toBeInTheDocument();
    expect(screen.queryByText("Hidden sixth")).toBeNull();
  });

  it("falls back to the session id and omits empty sections", () => {
    renderCard(
      card({
        session_title: null,
        harness: null,
        model: null,
        host: null,
        contributors: [],
        tool_calls: [],
      }),
    );

    expect(screen.getByRole("link", { name: "sess_root" })).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Session details" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Top contributing sessions" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Last tool calls" })).toBeNull();
  });

  it.each([
    ["warning", "Warning"],
    ["interrupted", "Interrupted & fenced"],
    ["stopped", "Escalated — session stopped"],
  ] as const)("labels the %s stage", (stage, label) => {
    renderCard(card({ stage }));
    expect(screen.getByTestId("circuit-breaker-stage")).toHaveTextContent(label);
  });

  it.each([
    ["30m", "30m"],
    ["2h", "2h"],
    ["this session", "session"],
  ] as const)("resumes with the %s snooze", async (name, duration) => {
    const onResolved = vi.fn();
    renderCard(card(), onResolved);

    await userEvent.click(screen.getByRole("button", { name }));

    await waitFor(() => expect(resumeTrip).toHaveBeenCalledWith("sess_root", duration));
    expect(resumeTrip).toHaveBeenCalledOnce();
    expect(await screen.findByTestId("circuit-breaker-confirmation")).toHaveTextContent(
      duration === "session"
        ? "Resumed — snoozed for this session"
        : /^Resumed — snoozed until \d{2}:\d{2}$/,
    );
    expect(onResolved).toHaveBeenCalledOnce();
    expect(screen.queryByRole("button", { name: "Hard Stop Now" })).toBeNull();
  });

  it("says a session-long snooze lasts the session", async () => {
    vi.mocked(resumeTrip).mockResolvedValue({
      trip_id: "sess_root",
      lifted: true,
      snoozed_until: null,
    });
    renderCard(card());

    await userEvent.click(screen.getByRole("button", { name: "this session" }));

    expect(await screen.findByTestId("circuit-breaker-confirmation")).toHaveTextContent(
      "Resumed — snoozed for this session",
    );
  });

  it("hard-stops the session", async () => {
    const onResolved = vi.fn();
    renderCard(card(), onResolved);

    await userEvent.click(screen.getByRole("button", { name: "Hard Stop Now" }));

    await waitFor(() => expect(stopTrip).toHaveBeenCalledWith("sess_root"));
    expect(await screen.findByTestId("circuit-breaker-confirmation")).toHaveTextContent("Stopped");
    expect(onResolved).toHaveBeenCalledOnce();
    expect(resumeTrip).not.toHaveBeenCalled();
  });

  it("offers Resume but no Hard Stop once the session was stopped", () => {
    renderCard(card({ stage: "stopped" }));

    expect(screen.getByRole("button", { name: "30m" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Hard Stop Now" })).toBeNull();
  });

  it("has no controls for a warning", () => {
    renderCard(card({ stage: "warning" }));

    expect(screen.queryByTestId("circuit-breaker-controls")).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("has no controls in audit mode and says nothing was stopped", () => {
    renderCard(card({ mode: "audit", stage: "interrupted" }));

    expect(screen.getByText("Audit mode: nothing was stopped")).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("shows the API error and re-enables the buttons", async () => {
    vi.mocked(resumeTrip).mockRejectedValueOnce(new Error("Only the session owner can resume it"));
    const onResolved = vi.fn();
    renderCard(card(), onResolved);

    await userEvent.click(screen.getByRole("button", { name: "2h" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Only the session owner can resume it",
    );
    expect(onResolved).not.toHaveBeenCalled();
    for (const name of ["30m", "2h", "this session", "Hard Stop Now"]) {
      expect(screen.getByRole("button", { name })).toBeEnabled();
    }

    // A retry works and clears the error.
    await userEvent.click(screen.getByRole("button", { name: "2h" }));
    expect(await screen.findByTestId("circuit-breaker-confirmation")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("disables every button while a request is in flight", async () => {
    let finish: (value: {
      trip_id: string;
      lifted: boolean;
      snoozed_until: null;
    }) => void = () => {};
    vi.mocked(stopTrip).mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    renderCard(card());

    await userEvent.click(screen.getByRole("button", { name: "Hard Stop Now" }));

    for (const name of ["30m", "2h", "this session", "Hard Stop Now"]) {
      expect(screen.getByRole("button", { name })).toBeDisabled();
    }
    finish({ trip_id: "sess_root", lifted: false, snoozed_until: null });
    expect(await screen.findByTestId("circuit-breaker-confirmation")).toBeInTheDocument();
  });
});
