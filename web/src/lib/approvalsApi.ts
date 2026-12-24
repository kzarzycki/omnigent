/**
 * Client for the approval broker, passkeys, grants, and audit endpoints. Approving and enrolling
 * need a proof from `reauth.ts`.
 */

import { hostFetch } from "./host";
import {
  readJsonOrThrow,
  type ApprovalDuration,
  type ApprovalScope,
  type StepUpMethod,
} from "./reauth";
import type { SerializedRegistrationCredential, ServerRegistrationOptions } from "./webauthn";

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

// ── Passkeys ──────────────────────────────────────────────────

export async function listPasskeys(): Promise<PasskeysListResponse> {
  const response = await hostFetch("/v1/passkeys");
  return readJsonOrThrow<PasskeysListResponse>(response);
}

export async function beginPasskeyEnrolment(body: {
  name: string;
  /** From `reauth.ts`, for `passkey_enrol`. */
  reauth_proof?: string;
  /** Instead of a proof, for the first passkey of an account without a password. */
  enrolment_code?: string;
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

export async function approveHardApproval(
  requestId: string,
  body: {
    duration: ApprovalDuration;
    scope: ApprovalScope;
    target_pattern?: string;
    /** From `reauth.ts`, for this card and exactly these options. */
    reauth_proof: string;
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
