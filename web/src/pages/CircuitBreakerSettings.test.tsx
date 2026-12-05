import userEvent from "@testing-library/user-event";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  clearSnooze,
  getCircuitBreakerSettings,
  getCircuitBreakerStatus,
  resumeTrip,
  saveCircuitBreakerSettings,
  stopTrip,
  type CircuitBreakerSettings as Settings,
  type CircuitBreakerStatus,
} from "@/lib/circuitBreakerApi";
import { ApiError } from "@/lib/sessionsApi";
import { CircuitBreakerSettings } from "./CircuitBreakerSettings";

vi.mock("@/lib/circuitBreakerApi", () => ({
  getCircuitBreakerSettings: vi.fn(),
  getCircuitBreakerStatus: vi.fn(),
  saveCircuitBreakerSettings: vi.fn(),
  clearSnooze: vi.fn(),
  resumeTrip: vi.fn(),
  stopTrip: vi.fn(),
}));

function settings(overrides: Partial<Settings> = {}): Settings {
  return {
    window_seconds: 600,
    server_mode: "enforce",
    ceiling: false,
    server: {
      session: { usd: 5, weighted_tokens: 2_000_000, raw_tokens: null },
      user: { usd: 20, weighted_tokens: 10_000_000, raw_tokens: null, quota_velocity_percent: 50 },
    },
    mode: null,
    overrides: {},
    effective: {
      session: { usd: 5, weighted_tokens: 2_000_000, raw_tokens: null },
      user: { usd: 20, weighted_tokens: 10_000_000, raw_tokens: null, quota_velocity_percent: 50 },
    },
    effective_mode: "enforce",
    ...overrides,
  };
}

function status(overrides: Partial<CircuitBreakerStatus> = {}): CircuitBreakerStatus {
  return {
    mode: "enforce",
    ceiling: false,
    thresholds: { session: {}, user: {} },
    trips: [],
    snoozes: [],
    ...overrides,
  };
}

const trip = {
  trip_id: "sess_fenced",
  session_title: "Refactor billing",
  scope: "session" as const,
  signal: "usd",
  reason: "$6.20 in 10m > $5.00",
  value: 6.2,
  threshold: 5,
  window_seconds: 600,
  tripped_at: 1_700_000_000,
  expires_at: 1_700_003_600,
};

const snooze = { trip_id: "sess_snoozed", session_title: null, until: 1_700_000_000 };

async function renderSettings() {
  render(
    <MemoryRouter>
      <CircuitBreakerSettings />
    </MemoryRouter>,
  );
  await screen.findByTestId("circuit-breaker-settings");
}

const input = (scope: string, signal: string) =>
  screen.getByTestId(`circuit-breaker-input-${scope}-${signal}`);
const offSwitch = (scope: string, signal: string) =>
  screen.getByTestId(`circuit-breaker-off-${scope}-${signal}`);

beforeEach(() => {
  vi.mocked(getCircuitBreakerSettings).mockResolvedValue(settings());
  vi.mocked(getCircuitBreakerStatus).mockResolvedValue(status());
  vi.mocked(saveCircuitBreakerSettings).mockResolvedValue(settings());
  vi.mocked(clearSnooze).mockResolvedValue({ trip_id: "x", lifted: true, snoozed_until: null });
  vi.mocked(resumeTrip).mockResolvedValue({
    trip_id: "x",
    lifted: true,
    snoozed_until: 1_700_000_000,
  });
  vi.mocked(stopTrip).mockResolvedValue({ trip_id: "x", lifted: false, snoozed_until: null });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("CircuitBreakerSettings", () => {
  it("shows the effective limits per scope with the server value as a hint", async () => {
    vi.mocked(getCircuitBreakerSettings).mockResolvedValue(
      settings({
        mode: "audit",
        effective_mode: "audit",
        overrides: { session: { usd: 3, raw_tokens: null } },
        effective: {
          session: { usd: 3, weighted_tokens: 2_000_000, raw_tokens: null },
          user: {
            usd: 20,
            weighted_tokens: 10_000_000,
            raw_tokens: null,
            quota_velocity_percent: 50,
          },
        },
      }),
    );
    await renderSettings();

    const session = within(screen.getByRole("region", { name: "This session & its sub-agents" }));
    const user = within(screen.getByRole("region", { name: "All my sessions together" }));
    expect(session.getAllByRole("spinbutton")).toHaveLength(3);
    expect(user.getAllByRole("spinbutton")).toHaveLength(4);

    const usd = screen.getByTestId("circuit-breaker-limit-session-usd");
    expect(within(usd).getByTestId("circuit-breaker-server-hint")).toHaveTextContent("Server: $5");
    expect(within(usd).getByTestId("circuit-breaker-effective")).toHaveTextContent("Effective: $3");
    expect(input("session", "usd")).toHaveValue(3);
    expect(screen.getByTestId("circuit-breaker-limit-session-weighted_tokens")).toHaveTextContent(
      "Server: 2,000,000",
    );
    // The user's own Off shows as such, over a server value that is also off.
    expect(offSwitch("session", "raw_tokens")).toBeChecked();
    expect(input("session", "raw_tokens")).toBeDisabled();
    expect(screen.getByTestId("circuit-breaker-limit-session-raw_tokens")).toHaveTextContent(
      "Server: off",
    );
    expect(
      screen.getByTestId("circuit-breaker-limit-user-quota_velocity_percent"),
    ).toHaveTextContent("Server: 50%");
    expect(screen.getByRole("combobox")).toHaveValue("audit");
    expect(screen.queryByTestId("circuit-breaker-ceiling-hint")).toBeNull();
  });

  it("shows the default warning prompt as a placeholder and saves a custom one", async () => {
    vi.mocked(getCircuitBreakerSettings).mockResolvedValue(
      settings({ default_warn_prompt: "Focus on token efficiency." }),
    );
    await renderSettings();

    const prompt = screen.getByTestId("circuit-breaker-warn-prompt-input");
    expect(prompt).toHaveValue("");
    expect(prompt).toHaveAttribute("placeholder", "Focus on token efficiency.");

    await userEvent.type(prompt, "  Prefer grep over full reads.  ");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(saveCircuitBreakerSettings).toHaveBeenCalledWith({
        mode: null,
        overrides: {},
        warn_prompt: "Prefer grep over full reads.",
      }),
    );
  });

  it("shows a saved warning prompt, previews the server's, and clears back to the default", async () => {
    vi.mocked(getCircuitBreakerSettings).mockResolvedValue(
      settings({
        warn_prompt: "Mine.",
        server_warn_prompt: "Admin's.",
        default_warn_prompt: "Built in.",
      }),
    );
    await renderSettings();

    const prompt = screen.getByTestId("circuit-breaker-warn-prompt-input");
    expect(prompt).toHaveValue("Mine.");
    expect(prompt).toHaveAttribute("placeholder", "Admin's.");

    await userEvent.clear(prompt);
    await userEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(saveCircuitBreakerSettings).toHaveBeenCalledWith({
        mode: null,
        overrides: {},
        warn_prompt: null,
      }),
    );
  });

  it("saves only the limits that were set", async () => {
    await renderSettings();

    await userEvent.type(input("session", "usd"), "3");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(saveCircuitBreakerSettings).toHaveBeenCalledWith({
        mode: null,
        overrides: { session: { usd: 3 } },
        warn_prompt: null,
      }),
    );
    expect(await screen.findByRole("status")).toHaveTextContent("Saved");
  });

  it('saves Off as "off" and a chosen mode', async () => {
    await renderSettings();

    await userEvent.click(offSwitch("user", "quota_velocity_percent"));
    await userEvent.type(input("user", "usd"), "12.5");
    await userEvent.selectOptions(screen.getByRole("combobox"), "enforce");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(saveCircuitBreakerSettings).toHaveBeenCalledWith({
        mode: "enforce",
        overrides: { user: { usd: 12.5, quota_velocity_percent: "off" } },
        warn_prompt: null,
      }),
    );
  });

  it("sends no key for a limit that was cleared or switched back on", async () => {
    vi.mocked(getCircuitBreakerSettings).mockResolvedValue(
      settings({
        mode: "audit",
        overrides: { session: { usd: 3, weighted_tokens: null } },
      }),
    );
    await renderSettings();

    await userEvent.clear(input("session", "usd"));
    await userEvent.click(offSwitch("session", "weighted_tokens"));
    await userEvent.selectOptions(screen.getByRole("combobox"), "follow");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(saveCircuitBreakerSettings).toHaveBeenCalledWith({
        mode: null,
        overrides: {},
        warn_prompt: null,
      }),
    );
  });

  it("shows the saved values the server answers with", async () => {
    vi.mocked(saveCircuitBreakerSettings).mockResolvedValue(
      settings({
        overrides: { session: { usd: 3 } },
        effective: {
          session: { usd: 3, weighted_tokens: 2_000_000, raw_tokens: null },
          user: settings().effective.user,
        },
      }),
    );
    await renderSettings();

    await userEvent.type(input("session", "usd"), "3");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(
      await within(screen.getByTestId("circuit-breaker-limit-session-usd")).findByText(
        "Effective: $3 per 10m",
      ),
    ).toBeInTheDocument();
  });

  it("refuses a negative limit without calling the server", async () => {
    await renderSettings();

    await userEvent.type(input("session", "usd"), "-1");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Enter a number of 0 or more for: This session & its sub-agents: Spend (USD)",
    );
    expect(saveCircuitBreakerSettings).not.toHaveBeenCalled();
  });

  it("under a ceiling, caps limits at the server value and disallows Off and Audit", async () => {
    vi.mocked(getCircuitBreakerSettings).mockResolvedValue(settings({ ceiling: true }));
    await renderSettings();

    expect(screen.getByTestId("circuit-breaker-ceiling-hint")).toHaveTextContent(
      "Your administrator only allows tightening: limits can't exceed the server value.",
    );
    expect(input("session", "usd")).toHaveAttribute("max", "5");
    expect(input("user", "quota_velocity_percent")).toHaveAttribute("max", "50");
    // A signal the server has off has no number to cap it at.
    expect(input("session", "raw_tokens")).not.toHaveAttribute("max");
    for (const toggle of screen.getAllByRole("switch")) expect(toggle).toBeDisabled();
    expect(screen.getByRole("option", { name: "Audit only" })).toBeDisabled();
    expect(screen.getByRole("option", { name: "Enforce" })).toBeEnabled();
  });

  it("allows Audit under a ceiling when the server is only auditing", async () => {
    vi.mocked(getCircuitBreakerSettings).mockResolvedValue(
      settings({ ceiling: true, server_mode: "audit", effective_mode: "audit" }),
    );
    await renderSettings();

    expect(screen.getByRole("option", { name: "Audit only" })).toBeEnabled();
  });

  it("shows the server's validation error and lets the user try again", async () => {
    vi.mocked(saveCircuitBreakerSettings).mockRejectedValueOnce(
      new ApiError("session.usd 9 is looser than the server limit 5", 400, null),
    );
    await renderSettings();

    await userEvent.type(input("session", "usd"), "9");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "session.usd 9 is looser than the server limit 5",
    );
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
    expect(screen.queryByText("Saved")).toBeNull();

    await userEvent.clear(input("session", "usd"));
    await userEvent.type(input("session", "usd"), "4");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("Saved")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("lists fenced sessions and refreshes after a resume", async () => {
    vi.mocked(getCircuitBreakerStatus)
      .mockResolvedValueOnce(status({ trips: [trip] }))
      .mockResolvedValue(status());
    await renderSettings();

    const row = within(screen.getByTestId("circuit-breaker-trip"));
    expect(row.getByRole("link", { name: "Refactor billing" })).toHaveAttribute(
      "href",
      "/c/sess_fenced",
    );
    expect(row.getByText("$6.20 in 10m > $5.00")).toBeInTheDocument();
    expect(row.getByRole("button", { name: "Hard Stop Now" })).toBeInTheDocument();

    await userEvent.click(row.getByRole("button", { name: "2h" }));

    await waitFor(() => expect(resumeTrip).toHaveBeenCalledWith("sess_fenced", "2h"));
    await waitFor(() => expect(getCircuitBreakerStatus).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByTestId("circuit-breaker-trip")).toBeNull());
    expect(screen.getByText("No sessions are fenced.")).toBeInTheDocument();
  });

  it("hard-stops a fenced session and refreshes", async () => {
    vi.mocked(getCircuitBreakerStatus)
      .mockResolvedValueOnce(status({ trips: [trip] }))
      .mockResolvedValue(status());
    await renderSettings();

    await userEvent.click(screen.getByRole("button", { name: "Hard Stop Now" }));

    await waitFor(() => expect(stopTrip).toHaveBeenCalledWith("sess_fenced"));
    await waitFor(() => expect(getCircuitBreakerStatus).toHaveBeenCalledTimes(2));
  });

  it("clears a snooze and refreshes the list", async () => {
    vi.mocked(getCircuitBreakerStatus)
      .mockResolvedValueOnce(status({ snoozes: [snooze] }))
      .mockResolvedValue(status());
    await renderSettings();

    const row = within(screen.getByTestId("circuit-breaker-snooze"));
    expect(row.getByRole("link", { name: "sess_snoozed" })).toBeInTheDocument();
    expect(row.getByText(/snoozed until/)).toBeInTheDocument();

    await userEvent.click(row.getByRole("button", { name: "Clear snooze" }));

    await waitFor(() => expect(clearSnooze).toHaveBeenCalledWith("sess_snoozed"));
    await waitFor(() => expect(screen.queryByTestId("circuit-breaker-snooze")).toBeNull());
    expect(getCircuitBreakerStatus).toHaveBeenCalledTimes(2);
    expect(screen.getByText("No active snoozes.")).toBeInTheDocument();
  });

  it("shows a failed clear and keeps the snooze listed", async () => {
    vi.mocked(getCircuitBreakerStatus).mockResolvedValue(status({ snoozes: [snooze] }));
    vi.mocked(clearSnooze).mockRejectedValue(new Error("Only the owner can clear it"));
    await renderSettings();

    await userEvent.click(screen.getByRole("button", { name: "Clear snooze" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("Only the owner can clear it");
    expect(screen.getByTestId("circuit-breaker-snooze")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Clear snooze" })).toBeEnabled();
  });

  it("offers a retry when the settings cannot be loaded", async () => {
    vi.mocked(getCircuitBreakerSettings).mockRejectedValueOnce(new Error("down"));
    render(
      <MemoryRouter>
        <CircuitBreakerSettings />
      </MemoryRouter>,
    );

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't load the circuit breaker settings.",
    );
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));

    expect(await screen.findByTestId("circuit-breaker-settings")).toBeInTheDocument();
  });

  it("states the rolling window, per-limit unit, and plain-English descriptions", async () => {
    vi.mocked(getCircuitBreakerSettings).mockResolvedValue(settings({ window_seconds: 600 }));
    await renderSettings();

    expect(screen.getByTestId("circuit-breaker-window")).toHaveTextContent("10 minutes");
    const usd = screen.getByTestId("circuit-breaker-limit-session-usd");
    expect(within(usd).getByTestId("circuit-breaker-server-hint")).toHaveTextContent(
      "Server: $5 per 10m",
    );
    for (const signal of ["usd", "weighted_tokens", "raw_tokens"]) {
      expect(
        within(screen.getByTestId(`circuit-breaker-limit-session-${signal}`)).getByTestId(
          `circuit-breaker-description-${signal}`,
        ),
      ).toBeInTheDocument();
    }
    expect(
      within(screen.getByTestId("circuit-breaker-limit-user-quota_velocity_percent")).getByTestId(
        "circuit-breaker-description-quota_velocity_percent",
      ),
    ).toHaveTextContent(/quota/i);
    expect(screen.getByTestId("circuit-breaker-mode-description")).toHaveTextContent(
      /Audit only alerts.*Enforce warns first/,
    );
  });

  it("falls back to 10 minutes when an older server omits window_seconds", async () => {
    const legacy = settings();
    delete legacy.window_seconds;
    vi.mocked(getCircuitBreakerSettings).mockResolvedValue(legacy);
    await renderSettings();

    expect(screen.getByTestId("circuit-breaker-window")).toHaveTextContent("10 minutes");
  });
});
