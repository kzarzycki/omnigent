import { PROACTIVE_AGENT_DISPLAY_NAME, PROACTIVE_AGENT_SCOPE_COPY } from "@/lib/proactiveInbox";

import { settingsEntry } from "./types";

/** The workspace's Omni Advisor switch, which only an admin sees. */
export const PROACTIVE_AGENT_WORKSPACE_ENTRY = settingsEntry({
  id: "proactive-agent-workspace",
  section: "admin",
  label: PROACTIVE_AGENT_DISPLAY_NAME,
  description: PROACTIVE_AGENT_SCOPE_COPY.workspace,
  keywords: ["omni advisor", "proactive", "workspace", "admin", "inbox"],
  parts: {
    retry: "Retry",
    prompt: "Prompt",
    save: "Save prompt",
    reset: "Restore default",
    users: "Users to run now",
    run: "Run now",
  },
  presence: {
    // The retry button shows only after the settings fail to load.
    retry: { states: ["load failed"] },
    // The admin controls show once the settings have loaded or failed; the editor, once the
    // prompt has loaded, as its own read.
    prompt: { states: ["prompt loaded"] },
    save: { states: ["prompt loaded"] },
    reset: { states: ["prompt loaded"] },
    users: { states: ["settings loaded", "load failed"] },
    run: { states: ["settings loaded", "load failed"] },
  },
  available: (availability) => availability.proactiveAgent,
});

export const NESTED_AGENT_DESTINATIONS_ENTRY = settingsEntry({
  id: "nested-agent-destinations",
  section: "admin",
  label: "Nested agent destinations",
  description:
    "Where agents added to a session can run: only its host, its host or a new sandbox, or any available host.",
  keywords: ["nested agents", "add agent", "sibling sessions", "hosts", "sandbox", "server"],
  choices: ["Current host only", "Current host or new sandbox", "Any available host"],
  overlays: { "": {} },
});

/** The server-wide burn-rate circuit breaker, which only an admin sees. */
export const CIRCUIT_BREAKER_ADMIN_ENTRY = settingsEntry({
  id: "circuit-breaker-admin",
  section: "admin",
  label: "Circuit Breaker",
  description:
    "Server-wide limits on how fast agents may spend money and tokens. Set the mode to Off, Audit (alert only) or Enforce (interrupt & fence), the rolling window the limits are measured over, and the limits for one session and for one user. Changes apply at once, without a restart.",
  keywords: [
    "circuit breaker",
    "burn rate",
    "spend",
    "budget",
    "cost",
    "tokens",
    "limits",
    "quota",
    "enforce",
    "audit",
    "server config",
    "admin",
  ],
  choices: ["Off", "Audit (alert only)", "Enforce (interrupt & fence)"],
  parts: {
    window: "Rolling window (minutes)",
    ceiling: "Enforce ceiling",
    "session-usd": "Session limit: Spend (USD)",
    "session-weighted-tokens": "Session limit: Weighted tokens",
    "session-raw-tokens": "Session limit: Raw tokens",
    "user-usd": "User limit: Spend (USD)",
    "user-weighted-tokens": "User limit: Weighted tokens",
    "user-raw-tokens": "User limit: Raw tokens",
    "user-quota-velocity": "User limit: Quota velocity (%)",
    "warn-prompt": "Warning prompt",
    save: "Save",
    reset: "Reset to server config",
    retry: "Retry",
  },
  presence: {
    // The fields show once the setting has loaded; the retry button, only if it failed to.
    window: { states: ["settings loaded"] },
    ceiling: { states: ["settings loaded"] },
    "session-usd": { states: ["settings loaded"] },
    "session-weighted-tokens": { states: ["settings loaded"] },
    "session-raw-tokens": { states: ["settings loaded"] },
    "user-usd": { states: ["settings loaded"] },
    "user-weighted-tokens": { states: ["settings loaded"] },
    "user-raw-tokens": { states: ["settings loaded"] },
    "user-quota-velocity": { states: ["settings loaded"] },
    "warn-prompt": { states: ["settings loaded"] },
    save: { states: ["settings loaded"] },
    reset: { states: ["settings loaded"] },
    retry: { states: ["load failed"] },
  },
  overlays: { "": {} },
  available: (availability) => availability.circuitBreakerAdmin,
});

export const ADMIN_SETTINGS = [
  PROACTIVE_AGENT_WORKSPACE_ENTRY,
  NESTED_AGENT_DESTINATIONS_ENTRY,
  CIRCUIT_BREAKER_ADMIN_ENTRY,
] as const;
