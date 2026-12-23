/**
 * Sign-in handoff to a mobile app that opened this browser tab.
 *
 * The app opens `/login?mobile_handoff=1&redirect_uri=omnigent://...` in a system
 * browser tab, where passkeys work for any origin. After the login the tab sends
 * the app a one-time code, which the app's WebView trades for its own session.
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

export interface MobileHandoff {
  /** Where to send the code; null when the link asked for a disallowed address. */
  redirectUri: string | null;
}

/** The handoff the login URL asks for, or null for an ordinary browser login. */
export function readMobileHandoff(params: URLSearchParams): MobileHandoff | null {
  if (params.get("mobile_handoff") !== "1") return null;
  return { redirectUri: allowedRedirect(params.get("redirect_uri")) };
}

/** `redirectUri` with the one-time code added, keeping any query the app put there. */
export function handoffUrl(redirectUri: string, code: string): string {
  const separator = redirectUri.includes("?") ? "&" : "?";
  return `${redirectUri}${separator}code=${encodeURIComponent(code)}`;
}
