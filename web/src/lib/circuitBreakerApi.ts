// Typed client for the burn-rate circuit breaker
// (`omnigent/server/routes/circuit_breaker.py`): the caller's live status, the
// owner-only resume / stop / clear-snooze actions, and the per-user settings.
// `trip_id` is always the ROOT session id of the spawn tree the breaker acted on.

import { authenticatedFetch } from "./identity";
import { apiErrorFromResponse } from "./sessionsApi";

const STATUS_PATH = "/v1/circuit-breaker/status";
const SETTINGS_PATH = "/v1/settings/circuit-breaker";

export type BreakerMode = "audit" | "enforce";
export type BreakerScope = "session" | "user";
/** How long a resumed session stays exempt from the breaker. */
export type SnoozeDuration = "30m" | "2h" | "session";
export type BreakerStage = "warning" | "interrupted" | "stopped";

/** One burn-rate alert, as the server posts it in an Inbox item's `circuit_breaker` media block. */
export interface CircuitBreakerCardData {
  trip_id: string;
  stage: BreakerStage;
  scope: BreakerScope;
  signal: string;
  mode: BreakerMode;
  /** The observed level against the limit, e.g. `"$6.20 in 10m > $5.00"`. */
  summary: string;
  value: number;
  threshold: number;
  window_seconds: number;
  session_title: string | null;
  harness: string | null;
  model: string | null;
  host: string | null;
  contributors: {
    session_id: string;
    title?: string | null;
    usd: number;
    weighted_tokens: number;
  }[];
  tool_calls: { tool: string; args: string; status: "ok" | "error" | "pending" }[];
}

/** Limit per signal; `null` means the signal is off. */
export type ThresholdMap = Record<string, number | null>;

export interface CircuitBreakerTrip {
  trip_id: string;
  session_title: string | null;
  scope: BreakerScope;
  signal: string;
  reason: string;
  value: number;
  threshold: number;
  window_seconds: number;
  /** Epoch seconds. */
  tripped_at: number;
  /** Epoch seconds. */
  expires_at: number;
}

export interface CircuitBreakerSnooze {
  trip_id: string;
  session_title: string | null;
  /** Epoch seconds. */
  until: number;
}

/** How long an approved tree budget lasts (the server caps it at 24 hours). */
export type BudgetTtl = "30m" | "2h" | "8h" | "24h";

/** A tree budget the owner approves: exactly one of `limit_usd`, `multiplier`, `exempt`. */
export interface BudgetRequest {
  /** Session-scope USD limit for the whole tree. */
  limit_usd?: number;
  /** The same as a multiple of the limit that applies now, e.g. `3`. */
  multiplier?: number;
  /** Exempt the tree from the session-scope limits (the user-wide limits still apply). */
  exempt?: boolean;
  ttl: BudgetTtl;
}

/** An approved burn-rate budget on a spawn tree, with who approved it and when it ends. */
export interface TreeBudget {
  trip_id: string;
  session_title: string | null;
  /** `null` for an exemption. */
  limit_usd: number | null;
  exempt: boolean;
  granted_by: string;
  /** Epoch seconds. */
  granted_at: number;
  /** Epoch seconds. */
  expires_at: number;
  description: string;
}

export interface CircuitBreakerStatus {
  mode: BreakerMode;
  ceiling: boolean;
  thresholds: { session: ThresholdMap; user: ThresholdMap };
  trips: CircuitBreakerTrip[];
  snoozes: CircuitBreakerSnooze[];
  /** Active tree budgets; absent on an older server. */
  budgets?: TreeBudget[];
}

/** What a resume, stop, or clear-snooze call did. */
export interface CircuitBreakerActionResult {
  trip_id: string;
  lifted: boolean;
  /** Epoch seconds; `null` for a stop, or a snooze that lasts the session. */
  snoozed_until: number | null;
  /** The budget a resume approved, when it carried one. */
  budget?: TreeBudget | null;
}

/** The user's own overrides: a number is a limit, `null` means the user turned the signal off. */
export interface CircuitBreakerOverrides {
  session?: ThresholdMap;
  user?: ThresholdMap;
}

export interface CircuitBreakerSettings {
  /** The rolling window, in seconds, every limit is measured over; absent on an older server. */
  window_seconds?: number;
  server_mode: BreakerMode;
  /** The administrator only allows tightening: limits cannot exceed the server value. */
  ceiling: boolean;
  server: { session: ThresholdMap; user: ThresholdMap };
  /** The user's mode override; `null` follows the server. */
  mode: BreakerMode | null;
  overrides: CircuitBreakerOverrides;
  effective: { session: ThresholdMap; user: ThresholdMap };
  effective_mode: BreakerMode;
  /** The user's own warning guidance; `null` follows the server. Absent on an older server. */
  warn_prompt?: string | null;
  /** The server's warning guidance; `null` means the built-in default. */
  server_warn_prompt?: string | null;
  /** The guidance the user's warnings use now: theirs, else the server's, else the default. */
  effective_warn_prompt?: string;
  /** The built-in token-efficiency guidance, shown as the placeholder. */
  default_warn_prompt?: string;
}

/** A limit to save, or `"off"` to disable the signal; a signal left out follows the server. */
export type CircuitBreakerOverrideInput = number | "off";

export interface CircuitBreakerSettingsUpdate {
  mode: BreakerMode | null;
  /** Replaces the built-in warning guidance; `null` (or blank) follows the server. */
  warn_prompt?: string | null;
  overrides: {
    session?: Record<string, CircuitBreakerOverrideInput>;
    user?: Record<string, CircuitBreakerOverrideInput>;
  };
}

async function readJson<T>(res: Response): Promise<T> {
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as T;
}

const tripPath = (tripId: string) => `/v1/circuit-breaker/trips/${encodeURIComponent(tripId)}`;

/** The caller's breaker mode, limits, fenced sessions, and active snoozes. */
export async function getCircuitBreakerStatus(): Promise<CircuitBreakerStatus> {
  return readJson(await authenticatedFetch(STATUS_PATH));
}

/** Lift a fence and snooze the breaker for `snoozeDuration`. Owner only. */
export async function resumeTrip(
  tripId: string,
  snoozeDuration: SnoozeDuration,
): Promise<CircuitBreakerActionResult> {
  return readJson(
    await authenticatedFetch(`${tripPath(tripId)}/resume`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ snooze_duration: snoozeDuration }),
    }),
  );
}

/** Lift a fence and approve a higher budget for the whole tree instead of a snooze. Owner only. */
export async function resumeWithBudget(
  tripId: string,
  budget: BudgetRequest,
): Promise<CircuitBreakerActionResult> {
  return readJson(
    await authenticatedFetch(`${tripPath(tripId)}/resume`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ budget }),
    }),
  );
}

const budgetPath = (tripId: string) => `/v1/circuit-breaker/budgets/${encodeURIComponent(tripId)}`;

/** Approve a higher burn-rate budget for a session's tree, upfront or mid-run. Owner only. */
export async function setTreeBudget(tripId: string, budget: BudgetRequest): Promise<TreeBudget> {
  return readJson(
    await authenticatedFetch(budgetPath(tripId), {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(budget),
    }),
  );
}

/** The active budget on a session's tree, or `null`. Read straight from the budget route, so it is
 * correct after a server restart. */
export async function getTreeBudget(tripId: string): Promise<TreeBudget | null> {
  return readJson(await authenticatedFetch(budgetPath(tripId)));
}

/** End a tree's approved budget so the server default applies again. Owner only. */
export async function clearTreeBudget(tripId: string): Promise<CircuitBreakerActionResult> {
  return readJson(await authenticatedFetch(budgetPath(tripId), { method: "DELETE" }));
}

/** Hard-stop a fenced session tree. Owner only; 409 when the session is not fenced. */
export async function stopTrip(tripId: string): Promise<CircuitBreakerActionResult> {
  return readJson(await authenticatedFetch(`${tripPath(tripId)}/stop`, { method: "POST" }));
}

/** End an active snooze so the breaker watches the session again. */
export async function clearSnooze(tripId: string): Promise<CircuitBreakerActionResult> {
  return readJson(
    await authenticatedFetch(`/v1/circuit-breaker/snoozes/${encodeURIComponent(tripId)}`, {
      method: "DELETE",
    }),
  );
}

export async function getCircuitBreakerSettings(): Promise<CircuitBreakerSettings> {
  return readJson(await authenticatedFetch(SETTINGS_PATH));
}

/** Replace the caller's mode and overrides. Rejects (400) a save that would loosen the server ceiling. */
export async function saveCircuitBreakerSettings(
  body: CircuitBreakerSettingsUpdate,
): Promise<CircuitBreakerSettings> {
  return readJson(
    await authenticatedFetch(SETTINGS_PATH, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  );
}

/** One complete server-wide breaker setting, as the admin API shows it. */
export interface AdminBreakerConfig {
  mode: "off" | BreakerMode;
  window_seconds: number;
  /** Users may only tighten limits, never loosen or switch them off. */
  enforce_ceiling: boolean;
  session: ThresholdMap;
  user: ThresholdMap;
  /** Custom warning guidance; `null` means the built-in token-efficiency default. */
  warn_prompt?: string | null;
}

/** `GET /v1/admin/circuit-breaker`: what runs now, what the server config sets, and which applies. */
export interface AdminCircuitBreaker {
  /** What the running breaker uses. */
  effective: AdminBreakerConfig;
  /** The server config (YAML) values that Reset returns to. */
  defaults: AdminBreakerConfig;
  /** An admin's saved override is on the server config. */
  overridden: boolean;
  min_window_seconds: number;
  max_window_seconds: number;
  /** The built-in token-efficiency guidance, shown as the placeholder. */
  default_warn_prompt?: string;
}

/** The body of a save: a limit is a positive number, or `null` to switch the signal off. */
export interface AdminCircuitBreakerUpdate {
  mode: "off" | BreakerMode;
  window_seconds: number | null;
  enforce_ceiling: boolean | null;
  session: Record<string, number | null>;
  user: Record<string, number | null>;
  /** Replaces the built-in warning guidance; `null` (or blank) uses the config / default. */
  warn_prompt?: string | null;
}

const ADMIN_PATH = "/v1/admin/circuit-breaker";

/** The server-wide setting. Admin only. */
export async function getAdminCircuitBreaker(): Promise<AdminCircuitBreaker> {
  return readJson(await authenticatedFetch(ADMIN_PATH));
}

/** Save the server-wide setting over the server config; it applies to the running breaker at once. */
export async function saveAdminCircuitBreaker(
  body: AdminCircuitBreakerUpdate,
): Promise<AdminCircuitBreaker> {
  return readJson(
    await authenticatedFetch(ADMIN_PATH, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  );
}

/** Delete the saved override: the server config's setting applies again, at once. */
export async function resetAdminCircuitBreaker(): Promise<AdminCircuitBreaker> {
  return readJson(await authenticatedFetch(ADMIN_PATH, { method: "DELETE" }));
}
