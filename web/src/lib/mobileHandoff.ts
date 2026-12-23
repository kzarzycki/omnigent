/**
 * Sign-in handoff to a mobile app that opened this browser tab.
 *
 * The app opens `/login?mobile_handoff=1&redirect_uri=omnigent://...` in a system
 * browser tab, where passkeys work for any origin. After the login the tab sends
 * the app a one-time code, which the app's WebView trades for its own session.
 *
 * Another app can claim `omnigent://` and receive the code, so the link also
 * carries a PKCE `code_challenge` (RFC 7636, S256 only): the server redeems the
 * code only for the app holding the matching verifier.
 */

/**
 * The app's own link, and nothing else: a code sent to any other address would
 * hand the user's session to whoever crafted the login link. Only the characters
 * a plain host, path and query need, so no userinfo, fragment, space or backslash.
 */
const APP_REDIRECT_RE =
  /^omnigent:\/\/[A-Za-z0-9][A-Za-z0-9.-]*(?::\d{1,5})?(?:\/[\w.~%/-]*)?(?:\?([\w.~%=&+-]*))?$/;

/** `raw` when it is a link the one-time code may be sent to, else null. */
function allowedRedirect(raw: string | null): string | null {
  const match = raw === null ? null : APP_REDIRECT_RE.exec(raw);
  if (!match || new URLSearchParams(match[1] ?? "").has("code")) return null;
  return raw;
}

/** An S256 challenge: the 43 base64url characters of a SHA-256 digest. */
const S256_CHALLENGE_RE = /^[A-Za-z0-9_-]{43}$/;

export interface MobileHandoff {
  /** Where to send the code. */
  redirectUri: string;
  /** What the login request adds to get a code bound to the app's challenge. */
  loginFields: HandoffLoginFields;
}

/** The fields that turn a login request into a handoff. */
export interface HandoffLoginFields {
  mobile_handoff: true;
  code_challenge: string;
  code_challenge_method: "S256";
}

/**
 * The handoff the login URL asks for, null for an ordinary browser login, or
 * "invalid" when the link must not sign anyone in: a disallowed redirect, or no
 * usable S256 challenge.
 */
export function readMobileHandoff(params: URLSearchParams): MobileHandoff | "invalid" | null {
  if (params.get("mobile_handoff") !== "1") return null;
  const redirectUri = allowedRedirect(params.get("redirect_uri"));
  const challenge = params.get("code_challenge");
  if (
    redirectUri === null ||
    challenge === null ||
    !S256_CHALLENGE_RE.test(challenge) ||
    params.get("code_challenge_method") !== "S256"
  ) {
    return "invalid";
  }
  return {
    redirectUri,
    loginFields: {
      mobile_handoff: true,
      code_challenge: challenge,
      code_challenge_method: "S256",
    },
  };
}

/** `redirectUri` with the one-time code added, keeping any query the app put there. */
export function handoffUrl(redirectUri: string, code: string): string {
  const separator = redirectUri.includes("?") ? "&" : "?";
  return `${redirectUri}${separator}code=${encodeURIComponent(code)}`;
}
