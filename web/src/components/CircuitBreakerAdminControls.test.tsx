import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AdminBreakerConfig, AdminCircuitBreaker } from "@/lib/circuitBreakerApi";
import { CircuitBreakerAdminControls, updateOf } from "./CircuitBreakerAdminControls";

const api = vi.hoisted(() => ({
  get: vi.fn(),
  save: vi.fn(),
  reset: vi.fn(),
}));
vi.mock("@/lib/circuitBreakerApi", () => ({
  getAdminCircuitBreaker: api.get,
  saveAdminCircuitBreaker: api.save,
  resetAdminCircuitBreaker: api.reset,
}));
vi.mock("@/hooks/useViewerId", () => ({ useViewerId: () => "alice" }));

const CONFIG: AdminBreakerConfig = {
  mode: "audit",
  window_seconds: 600,
  enforce_ceiling: true,
  session: { usd: 5, weighted_tokens: 250000, raw_tokens: 2000000 },
  user: { usd: 12, weighted_tokens: 600000, raw_tokens: 5000000, quota_velocity_percent: 25 },
  warn_prompt: null,
};
const LIVE: AdminCircuitBreaker = {
  effective: CONFIG,
  defaults: CONFIG,
  overridden: false,
  min_window_seconds: 60,
  max_window_seconds: 3600,
  default_warn_prompt: "Focus on token efficiency.",
};

function renderControls() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <CircuitBreakerAdminControls />
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

const field = (name: string) => screen.getByRole("spinbutton", { name }) as HTMLInputElement;
const type = (name: string, value: string) => fireEvent.change(field(name), { target: { value } });

beforeEach(() => {
  vi.clearAllMocks();
  api.get.mockResolvedValue(LIVE);
});
afterEach(cleanup);

describe("CircuitBreakerAdminControls", () => {
  it("shows the live setting and the server config's limits", async () => {
    renderControls();
    expect(await screen.findByRole("spinbutton", { name: "Rolling window (minutes)" })).toHaveValue(
      10,
    );
    expect(screen.getByRole("combobox", { name: "Circuit Breaker" })).toHaveTextContent(
      "Audit (alert only)",
    );
    expect(field("Session limit: Spend (USD)")).toHaveValue(5);
    expect(field("User limit: Quota velocity (%)")).toHaveValue(25);
    expect(screen.getByRole("switch", { name: "Enforce ceiling" })).toBeChecked();
    expect(screen.getByText(/Using the server config/)).toBeInTheDocument();
    // Nothing changed yet, and nothing saved to reset.
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Reset to server config" })).toBeDisabled();
  });

  it("saves the edited setting, with a blank limit as off", async () => {
    const saved: AdminCircuitBreaker = {
      ...LIVE,
      overridden: true,
      effective: { ...CONFIG, mode: "enforce", window_seconds: 300 },
    };
    api.save.mockResolvedValue(saved);
    renderControls();
    await screen.findByRole("spinbutton", { name: "Rolling window (minutes)" });

    fireEvent.click(screen.getByRole("combobox", { name: "Circuit Breaker" }));
    fireEvent.click(await screen.findByRole("option", { name: "Enforce (interrupt & fence)" }));
    type("Rolling window (minutes)", "5");
    type("Session limit: Spend (USD)", "2.5");
    type("Session limit: Raw tokens", "");
    fireEvent.click(screen.getByRole("switch", { name: "Enforce ceiling" }));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(api.save).toHaveBeenCalledOnce());
    expect(api.save.mock.calls[0][0]).toEqual({
      mode: "enforce",
      window_seconds: 300,
      enforce_ceiling: false,
      session: { usd: 2.5, weighted_tokens: 250000, raw_tokens: null },
      user: { usd: 12, weighted_tokens: 600000, raw_tokens: 5000000, quota_velocity_percent: 25 },
      warn_prompt: null,
    });
    expect(await screen.findByText("Saved. The new setting applies now.")).toBeInTheDocument();
    expect(screen.getByText(/instead of the server config/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Reset to server config" })).toBeEnabled();
  });

  it("shows the default warning prompt as a placeholder and saves a custom one", async () => {
    api.save.mockResolvedValue({
      ...LIVE,
      overridden: true,
      effective: { ...CONFIG, warn_prompt: "Read less." },
    });
    renderControls();
    await screen.findByRole("spinbutton", { name: "Rolling window (minutes)" });
    const prompt = screen.getByRole("textbox", { name: "Warning prompt" });
    expect(prompt).toHaveValue("");
    expect(prompt).toHaveAttribute("placeholder", "Focus on token efficiency.");

    fireEvent.change(prompt, { target: { value: "  Read less.  " } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(api.save).toHaveBeenCalledOnce());
    expect(api.save.mock.calls[0][0]).toMatchObject({ warn_prompt: "Read less." });
    await screen.findByText("Saved. The new setting applies now.");
    expect(prompt).toHaveValue("Read less.");
  });

  it("clears a saved warning prompt by blanking it", async () => {
    api.get.mockResolvedValue({
      ...LIVE,
      overridden: true,
      effective: { ...CONFIG, warn_prompt: "Read less." },
    });
    api.save.mockResolvedValue(LIVE);
    renderControls();
    await screen.findByRole("spinbutton", { name: "Rolling window (minutes)" });
    const prompt = screen.getByRole("textbox", { name: "Warning prompt" });
    expect(prompt).toHaveValue("Read less.");

    fireEvent.change(prompt, { target: { value: "   " } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(api.save).toHaveBeenCalledOnce());
    expect(api.save.mock.calls[0][0]).toMatchObject({ warn_prompt: null });
  });

  it("refuses an invalid value without calling the server", async () => {
    renderControls();
    await screen.findByRole("spinbutton", { name: "Rolling window (minutes)" });
    type("Rolling window (minutes)", "90");
    type("User limit: Spend (USD)", "-3");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Rolling window must be between 1 and 60 minutes.");
    expect(alert).toHaveTextContent("User limits: Spend (USD) must be a positive number");
    expect(api.save).not.toHaveBeenCalled();
  });

  it("shows the server's refusal", async () => {
    api.save.mockRejectedValue(new Error("Admin privileges required"));
    renderControls();
    await screen.findByRole("spinbutton", { name: "Rolling window (minutes)" });
    type("Session limit: Spend (USD)", "1");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Admin privileges required");
  });

  it("resets to the server config", async () => {
    const overridden: AdminCircuitBreaker = {
      ...LIVE,
      overridden: true,
      effective: { ...CONFIG, mode: "off" },
    };
    api.get.mockResolvedValue(overridden);
    api.reset.mockResolvedValue(LIVE);
    renderControls();
    await screen.findByRole("spinbutton", { name: "Rolling window (minutes)" });
    expect(screen.getByRole("combobox", { name: "Circuit Breaker" })).toHaveTextContent("Off");

    fireEvent.click(screen.getByRole("button", { name: "Reset to server config" }));

    await waitFor(() => expect(api.reset).toHaveBeenCalledOnce());
    expect(await screen.findByText("Reset. The server config applies again.")).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Circuit Breaker" })).toHaveTextContent(
      "Audit (alert only)",
    );
  });

  it("offers a retry when the setting fails to load", async () => {
    api.get.mockRejectedValueOnce(new Error("Try again.")).mockResolvedValue(LIVE);
    renderControls();
    expect(await screen.findByRole("alert")).toHaveTextContent("Try again.");
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("button", { name: "Save" })).toBeInTheDocument();
  });
});

describe("updateOf", () => {
  const form = {
    mode: "audit" as const,
    windowMinutes: "10",
    ceiling: true,
    warnPrompt: "",
    limits: {
      "session.usd": "5",
      "session.weighted_tokens": "",
      "session.raw_tokens": "2000000",
      "user.usd": "12",
      "user.weighted_tokens": "600000",
      "user.raw_tokens": "5000000",
      "user.quota_velocity_percent": "25",
    },
  };
  const bounds = { min: 60, max: 3600 };

  it("turns blank limits into off and minutes into seconds", () => {
    const result = updateOf(form, bounds);
    expect(result).toEqual({
      update: expect.objectContaining({
        window_seconds: 600,
        session: { usd: 5, weighted_tokens: null, raw_tokens: 2000000 },
        warn_prompt: null,
      }),
    });
  });

  it("trims the warning prompt and sends blank as null", () => {
    expect(updateOf({ ...form, warnPrompt: "  Be terse. " }, bounds)).toEqual({
      update: expect.objectContaining({ warn_prompt: "Be terse." }),
    });
    expect(updateOf({ ...form, warnPrompt: " \n" }, bounds)).toEqual({
      update: expect.objectContaining({ warn_prompt: null }),
    });
  });

  it.each(["", "0", "0.5", "61", "abc"])("refuses a window of %j minutes", (windowMinutes) => {
    expect(updateOf({ ...form, windowMinutes }, bounds)).toHaveProperty("errors");
  });

  it.each(["0", "-1", "abc"])("refuses a limit of %j", (text) => {
    const result = updateOf({ ...form, limits: { ...form.limits, "user.usd": text } }, bounds);
    expect(result).toHaveProperty("errors");
  });
});
