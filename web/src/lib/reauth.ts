/**
 * Client for `/auth/reauth`: prove it's really the user before one privileged action.
 *
 * Every method (passkey, account password, SSO sign-in) ends in the same thing: a
 * single-use proof, good for a minute and only for the action it was made for, which the
 * caller sends along with that action.
 */

import { hostFetch } from "./host";
import {
  getPasskeyAssertion,
  type SerializedAuthenticationCredential,
  type ServerAuthenticationOptions,
} from "./webauthn";

export type ApprovalDuration = "once" | "1h" | "until_revoked";
export type ApprovalScope = "session" | "host" | "everywhere";
/** Fresh re-authentication methods the server accepts, fastest first. */
export type StepUpMethod = "passkey" | "oidc" | "password";

/** The one action a proof is for: a card with these exact grant options, or enrolling a passkey. */
export type ReauthAction =
  | {
      purpose: "approval";
      request_id: string;
      duration: ApprovalDuration;
      scope: ApprovalScope;
      target_pattern?: string;
    }
  | { purpose: "passkey_enrol" };

interface ReauthChallenge {
  challenge_id: string;
  methods: StepUpMethod[];
  /** Set when a passkey may answer. */
  options?: ServerAuthenticationOptions;
  /** Set when an SSO sign-in may answer: where to send the browser. */
  login_url?: string;
}

/** What the page a mobile app opened shows and needs. */
export interface OpenedReauth extends ReauthChallenge {
  user_id: string;
  purpose: ReauthAction["purpose"];
  action: ApprovalSummary | Record<string, never>;
  /** The SSO sign-in is done, and `finishInTab` needs no answer. */
  sso_verified: boolean;
}

/** A built-in command template a lasting sudo grant may cover. */
export interface ApprovalTemplate {
  label: string;
  description: string;
}

export interface ApprovalSummary {
  action_kind: string;
  target: string;
  target_pattern: string;
  /** Set when approving a command template rather than the exact command. */
  template?: ApprovalTemplate;
  cwd: string | null;
  reason: string;
  duration: ApprovalDuration;
  scope: ApprovalScope;
  risk_warnings: { code: string; message: string; path?: string }[];
}

type ReauthAnswer = { credential: SerializedAuthenticationCredential } | { password: string };

/** The body of a successful response; otherwise an Error with the server's own message. */
export async function readJsonOrThrow<T>(response: Response): Promise<T> {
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

async function post<T>(step: "begin" | "open" | "finish" | "exchange", body: object): Promise<T> {
  const response = await hostFetch(`/auth/reauth/${step}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return readJsonOrThrow<T>(response);
}

async function finish(challengeId: string, answer?: ReauthAnswer): Promise<string> {
  const { proof } = await post<{ proof: string }>("finish", {
    challenge_id: challengeId,
    ...answer,
  });
  return proof;
}

export async function proveWithPasskey(action: ReauthAction): Promise<string> {
  const challenge = await post<ReauthChallenge>("begin", action);
  if (!challenge.options) throw new Error("No passkey can be used here");
  const credential = await getPasskeyAssertion(challenge.options);
  return finish(challenge.challenge_id, { credential });
}

export async function proveWithPassword(action: ReauthAction, password: string): Promise<string> {
  const challenge = await post<ReauthChallenge>("begin", action);
  return finish(challenge.challenge_id, { password });
}

// ── SSO round-trip ────────────────────────────────────────────
//
// An SSO re-authentication leaves the page. Before it does, the page stores
// what it was doing under the challenge id; when the IdP sends the browser back
// with `?reauth=<id>`, the page reads it back and finishes the action.

const PENDING_STORAGE_PREFIX = "omnigent.reauth.";

/** An action waiting for the browser to come back, with the label chosen for a new passkey. */
export type PendingReauth = ReauthAction & { name?: string };

/** Get ready to leave for the identity provider; returns the URL to go to. */
export async function startSignIn(pending: PendingReauth): Promise<string> {
  const { name: _name, ...action } = pending;
  const challenge = await post<ReauthChallenge>("begin", action);
  if (!challenge.login_url) throw new Error("Signing in again is not available on this server");
  try {
    sessionStorage.setItem(
      PENDING_STORAGE_PREFIX + challenge.challenge_id,
      JSON.stringify(pending),
    );
  } catch {
    // Storage unavailable: the return trip cannot finish, and the user retries.
  }
  return challenge.login_url;
}

/** Leave for the identity provider's sign-in page (from `startSignIn`). */
export function goToSignIn(loginUrl: string): void {
  window.location.assign(loginUrl);
}

/** The proof of the SSO sign-in the browser just came back from. */
export function proveWithSignIn(challengeId: string): Promise<string> {
  return finish(challengeId);
}

/** The re-authentication the IdP round-trip brought back in the URL, if this tab started one. */
export function returnedReauth(): { challengeId: string; pending: PendingReauth } | null {
  const challengeId = new URLSearchParams(window.location.search).get("reauth");
  if (!challengeId) return null;
  try {
    const raw = sessionStorage.getItem(PENDING_STORAGE_PREFIX + challengeId);
    return raw ? { challengeId, pending: JSON.parse(raw) as PendingReauth } : null;
  } catch {
    return null;
  }
}

/** Forget a returned re-authentication, also in the address bar, so a reload does not retry it. */
export function forgetReturnedReauth(challengeId: string): void {
  try {
    sessionStorage.removeItem(PENDING_STORAGE_PREFIX + challengeId);
  } catch {
    // Nothing to clean up.
  }
  const url = new URL(window.location.href);
  if (url.searchParams.get("reauth") !== challengeId) return;
  url.searchParams.delete("reauth");
  window.history.replaceState(window.history.state, "", url.pathname + url.search + url.hash);
}

// ── A mobile app's page sending the user to a browser tab ─────

/** Start a re-authentication for a browser tab to answer; returns the page to open there. */
export async function beginInTab(
  action: ReauthAction,
  handoff: { redirect_uri: string; code_challenge: string; code_challenge_method: "S256" },
): Promise<string> {
  const { url } = await post<{ url: string }>("begin", { ...action, ...handoff });
  return url;
}

/** Trade the one-time code the tab came back with for the proof. */
export async function exchangeTabCode(code: string, codeVerifier: string): Promise<string> {
  const { proof } = await post<{ proof: string }>("exchange", {
    code,
    code_verifier: codeVerifier,
  });
  return proof;
}

// ── The page a mobile app opens in a browser tab ──────────────

/** Claim the app's challenge for this tab and learn what it is for. */
export function openInTab(challengeId: string): Promise<OpenedReauth> {
  return post<OpenedReauth>("open", { challenge_id: challengeId });
}

/** Answer it; returns the app's link, which carries a one-time code. */
export async function finishInTab(challengeId: string, answer?: ReauthAnswer): Promise<string> {
  const { redirect_url } = await post<{ redirect_url: string }>("finish", {
    challenge_id: challengeId,
    ...answer,
  });
  return redirect_url;
}
