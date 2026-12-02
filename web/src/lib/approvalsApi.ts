/**
 * Client for the approval broker (fresh re-auth step-up), passkeys, grants, and audit endpoints.
 */

import { hostFetch } from "./host";
import type {
  SerializedAuthenticationCredential,
  SerializedRegistrationCredential,
  ServerAuthenticationOptions,
  ServerRegistrationOptions,
} from "./webauthn";

export type ApprovalDuration = "once" | "1h" | "until_revoked";
export type ApprovalScope = "session" | "host" | "everywhere";
/** Fresh re-authentication methods the server accepts for an approval, fastest first. */
export type StepUpMethod = "passkey" | "oidc" | "password";

export interface EnrolledPasskey {
  id: string;
  name: string;
  transports: string[];
  created_at: number;
  last_used_at: number | null;
}

export interface PasskeysListResponse {
  data: EnrolledPasskey[];
  first_enrolment_method: "password" | "enrolment_code";
  /** True when the account password may also be used to add an additional passkey. */
  additional_password_allowed?: boolean;
  /** True when a fresh sign-in with the identity provider (SSO) may enrol a passkey. */
  oidc_step_up_allowed?: boolean;
}

export interface ApprovalRiskWarning {
  code: string;
  severity: "warning" | "high";
  message: string;
  path?: string | null;
}

export interface ApprovalExecConstraints {
  hid: string;
  argv: string[];
  cwd: string;
  ruid: number;
  rgid: number;
  nonce?: string;
  argv0_sha256?: string;
}

/** One thing a card can grant for: this exact request, or its whole host for the same method. */
export interface ApprovalTargetOption {
  kind: "exact" | "host";
  label: string;
  /** Sent as `target_pattern`; exact, or ending in a single `*`. */
  target_pattern: string;
}

export interface PendingHardApproval {
  id: string;
  action_kind: string;
  target: string;
  session_id: string | null;
  host_id: string | null;
  /** Human-readable name of `host_id`, when the server knows the host. */
  host_name?: string | null;
  harness: string | null;
  reason: string;
  arguments_preview: string;
  created_at: number;
  expires_at: number;
  available_durations: ApprovalDuration[];
  available_scopes: ApprovalScope[];
  default_duration: ApprovalDuration;
  default_scope: ApprovalScope;
  allow_wildcard_lasting: boolean;
  /** Network egress cards only: what the grant may cover (never a wider HTTP method). */
  target_options?: ApprovalTargetOption[];
  exec_constraints?: ApprovalExecConstraints | null;
  risk_warnings?: ApprovalRiskWarning[];
  caller_uid?: number | null;
  caller_pid?: number | null;
  unattributed?: boolean;
  /** Absent from older servers, which accept passkeys only. */
  step_up_methods?: StepUpMethod[];
}

export interface ApprovalGrant {
  id: string;
  user_id: string;
  action_kind: string;
  target_pattern: string;
  scope_type: ApprovalScope;
  scope_value: string | null;
  duration_kind: ApprovalDuration;
  passkey_id: string;
  request_id: string;
  signed_token: string;
  created_at: number;
  expires_at: number | null;
  revoked_at: number | null;
  last_used_at: number | null;
  use_count: number;
  exec_constraints?: ApprovalExecConstraints | null;
}

export interface ApprovalAuditEvent {
  id: string;
  event_type: string;
  request_id: string | null;
  grant_id: string | null;
  action_kind: string;
  target: string;
  session_id: string | null;
  host_id: string | null;
  harness: string | null;
  detail: Record<string, unknown> | null;
  created_at: number;
}

async function readJsonOrThrow<T>(response: Response): Promise<T> {
  if (!response.ok) {
    let message = `Request failed (${response.status})`;
    try {
      const payload = (await response.json()) as { detail?: string; message?: string };
      if (typeof payload.detail === "string" && payload.detail) {
        message = payload.detail;
      } else if (typeof payload.message === "string" && payload.message) {
        message = payload.message;
      }
    } catch {
      // Fall back to HTTP status text.
    }
    throw new Error(message);
  }
  return (await response.json()) as T;
}

// ── Passkeys ──────────────────────────────────────────────────

export async function listPasskeys(): Promise<PasskeysListResponse> {
  const response = await hostFetch("/v1/passkeys");
  return readJsonOrThrow<PasskeysListResponse>(response);
}

export async function createAddPasskeyProofChallenge(): Promise<{
  challenge_id: string;
  options: ServerAuthenticationOptions;
}> {
  const response = await hostFetch("/v1/passkeys/enrol/proof-challenge", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({}),
  });
  return readJsonOrThrow(response);
}

export async function beginPasskeyEnrolment(body: {
  name: string;
  password?: string;
  enrolment_code?: string;
  proof_challenge_id?: string;
  proof_credential?: SerializedAuthenticationCredential;
  step_up_id?: string;
}): Promise<{ challenge_id: string; options: ServerRegistrationOptions }> {
  const response = await hostFetch("/v1/passkeys/enrol/begin", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return readJsonOrThrow(response);
}

export async function finishPasskeyEnrolment(body: {
  challenge_id: string;
  name?: string;
  credential: SerializedRegistrationCredential;
}): Promise<{ passkey: EnrolledPasskey }> {
  const response = await hostFetch("/v1/passkeys/enrol/finish", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return readJsonOrThrow(response);
}

export async function deletePasskey(passkeyId: string): Promise<void> {
  const response = await hostFetch(`/v1/passkeys/${encodeURIComponent(passkeyId)}`, {
    method: "DELETE",
  });
  await readJsonOrThrow(response);
}

// ── Approval broker ───────────────────────────────────────────

export async function listPendingHardApprovals(): Promise<PendingHardApproval[]> {
  const response = await hostFetch("/v1/approvals/requests");
  const payload = await readJsonOrThrow<{ data: PendingHardApproval[] }>(response);
  return payload.data;
}

export async function requestApprovalChallenge(
  requestId: string,
  body: {
    duration: ApprovalDuration;
    scope: ApprovalScope;
    target_pattern?: string;
  },
): Promise<{ challenge_id: string; options: ServerAuthenticationOptions }> {
  const response = await hostFetch(
    `/v1/approvals/requests/${encodeURIComponent(requestId)}/challenge`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
  );
  return readJsonOrThrow(response);
}

export async function approveHardApproval(
  requestId: string,
  body: {
    duration: ApprovalDuration;
    scope: ApprovalScope;
    target_pattern?: string;
    /** Passkey proof: the card-bound challenge and its assertion. */
    challenge_id?: string;
    credential?: SerializedAuthenticationCredential;
    /** Password proof (accounts auth). */
    password?: string;
    /** OIDC proof: a step-up verified by a fresh sign-in. */
    step_up_id?: string;
  },
): Promise<{ request_id: string; status: string; grant: ApprovalGrant }> {
  const response = await hostFetch(
    `/v1/approvals/requests/${encodeURIComponent(requestId)}/approve`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
  );
  return readJsonOrThrow(response);
}

export interface OidcStepUpStart {
  step_up_id: string;
  /** Where to send the browser: the IdP re-authenticates, then returns with `?step_up=<id>`. */
  login_url: string;
}

export async function beginApprovalOidcStepUp(
  requestId: string,
  body: {
    duration: ApprovalDuration;
    scope: ApprovalScope;
    target_pattern?: string;
    return_to: string;
  },
): Promise<OidcStepUpStart> {
  const response = await hostFetch(
    `/v1/approvals/requests/${encodeURIComponent(requestId)}/step-up/oidc`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
  );
  return readJsonOrThrow(response);
}

export async function beginPasskeyOidcStepUp(body: {
  return_to: string;
}): Promise<OidcStepUpStart> {
  const response = await hostFetch("/v1/passkeys/enrol/step-up/oidc", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return readJsonOrThrow(response);
}

// ── OIDC step-up round-trip ───────────────────────────────────
//
// An SSO re-authentication leaves the page. Before it does, the page stores
// what it was doing under the step-up id; when the IdP sends the browser back
// with `?step_up=<id>`, the page reads it back and finishes the action.

const STEP_UP_STORAGE_PREFIX = "omnigent.stepUp.";

export type PendingStepUp =
  | {
      purpose: "approval";
      request_id: string;
      duration: ApprovalDuration;
      scope: ApprovalScope;
      target_pattern?: string;
    }
  | { purpose: "passkey_enrol"; name: string };

export function rememberPendingStepUp(stepUpId: string, pending: PendingStepUp): void {
  try {
    sessionStorage.setItem(STEP_UP_STORAGE_PREFIX + stepUpId, JSON.stringify(pending));
  } catch {
    // Storage unavailable: the return trip cannot finish, and the user retries.
  }
}

export function readPendingStepUp(stepUpId: string): PendingStepUp | null {
  try {
    const raw = sessionStorage.getItem(STEP_UP_STORAGE_PREFIX + stepUpId);
    return raw ? (JSON.parse(raw) as PendingStepUp) : null;
  } catch {
    return null;
  }
}

export function forgetPendingStepUp(stepUpId: string): void {
  try {
    sessionStorage.removeItem(STEP_UP_STORAGE_PREFIX + stepUpId);
  } catch {
    // Nothing to clean up.
  }
}

/** The `step_up` id the IdP round-trip brought back in the URL, if any. */
export function currentStepUpId(): string | null {
  return new URLSearchParams(window.location.search).get("step_up");
}

/** Drop `step_up` from the address bar so a reload does not retry a consumed step-up. */
export function clearStepUpFromUrl(): void {
  const url = new URL(window.location.href);
  if (!url.searchParams.has("step_up")) return;
  url.searchParams.delete("step_up");
  window.history.replaceState(window.history.state, "", url.pathname + url.search + url.hash);
}

/** Leave for the identity provider's sign-in page (a step-up's `login_url`). */
export function goToSignIn(loginUrl: string): void {
  window.location.assign(loginUrl);
}

/** The current page as a same-origin return path, without a stale `step_up`. */
export function currentReturnPath(): string {
  const url = new URL(window.location.href);
  url.searchParams.delete("step_up");
  return url.pathname + url.search;
}

export async function denyHardApproval(
  requestId: string,
  reason?: string,
): Promise<{ request_id: string; status: string }> {
  const response = await hostFetch(`/v1/approvals/requests/${encodeURIComponent(requestId)}/deny`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(reason ? { reason } : {}),
  });
  return readJsonOrThrow(response);
}

// ── Grants & Audit ────────────────────────────────────────────

export async function listApprovalGrants(): Promise<ApprovalGrant[]> {
  const response = await hostFetch("/v1/approvals/grants");
  const payload = await readJsonOrThrow<{ data: ApprovalGrant[] }>(response);
  return payload.data;
}

export async function revokeApprovalGrant(grantId: string): Promise<void> {
  const response = await hostFetch(`/v1/approvals/grants/${encodeURIComponent(grantId)}`, {
    method: "DELETE",
  });
  await readJsonOrThrow(response);
}

export async function revokeAllApprovalGrants(): Promise<{ revoked_count: number }> {
  const response = await hostFetch("/v1/approvals/grants", {
    method: "DELETE",
  });
  return readJsonOrThrow(response);
}

export async function listApprovalAudit(limit = 50): Promise<ApprovalAuditEvent[]> {
  const response = await hostFetch(`/v1/approvals/audit?limit=${limit}`);
  const payload = await readJsonOrThrow<{ data: ApprovalAuditEvent[] }>(response);
  return payload.data;
}
