/**
 * Passkeys for a mobile app's page, run in a system browser tab.
 *
 * A WebView can create or use a passkey only where the server vouches for the app on port 443,
 * so on any other port or a private network the app opens a page of this server in a browser tab
 * instead, where passkeys work for any origin (see `openBrowserTab` in nativeBridge.ts).
 *
 * The tab isn't signed in, and never is. To create a passkey it gets the server's registration
 * options and hands back the credential the browser made, in the app's own link. The app's page
 * then saves it in its own session, so the server checks it exactly as one made in the page. The
 * credential holds no secret: only the account the options were issued to can save it. To confirm
 * with an existing passkey or an SSO sign-in, the tab is the `/auth/reauth` page (see reauth.ts).
 */

import { withBasePath } from "./basePath";
import { openBrowserTab } from "./nativeBridge";
import { beginInTab, exchangeTabCode, type ReauthAction } from "./reauth";
import {
  base64UrlToBuffer,
  bufferToBase64Url,
  type SerializedRegistrationCredential,
  type ServerRegistrationOptions,
} from "./webauthn";

/** Where the browser tab creates the passkey. Outside the server's own namespaces. */
export const CREATE_PASSKEY_PATH = "/create-passkey";

/** The app's link back, and the only address a credential is sent to. */
const APP_LINK = "omnigent://auth/passkey";

/** What the tab's page was opened to do. */
export interface PasskeyTabRequest {
  state: string;
  options: ServerRegistrationOptions;
}

function randomValue(): string {
  return bufferToBase64Url(crypto.getRandomValues(new Uint8Array(32)));
}

function encodeJson(value: unknown): string {
  return bufferToBase64Url(new TextEncoder().encode(JSON.stringify(value)));
}

function decodeJson(value: string): unknown {
  return JSON.parse(new TextDecoder().decode(base64UrlToBuffer(value)));
}

/** Open `path` in a tab and return the query of the link it came back with. */
async function runTab(path: string, state: string): Promise<URLSearchParams> {
  const link = await openBrowserTab(window.location.origin + withBasePath(path), state);
  if (link === null) {
    throw new Error("The browser closed before the passkey was done. Try again.");
  }
  const params = new URLSearchParams(link.slice(link.indexOf("?") + 1));
  if (!link.startsWith(`${APP_LINK}?`) || params.get("state") !== state) {
    throw new Error("The browser came back with an answer to something else. Try again.");
  }
  return params;
}

/** Create a passkey in a browser tab; `createPasskeyCredential` for a mobile app's page. */
export async function createPasskeyInTab(
  options: ServerRegistrationOptions,
): Promise<SerializedRegistrationCredential> {
  const state = randomValue();
  // In the fragment, which browsers keep out of the request and so out of server logs.
  const fragment = new URLSearchParams({ state, options: encodeJson(options) });
  const answer = await runTab(`${CREATE_PASSKEY_PATH}#${fragment}`, state);
  return decodeJson(answer.get("credential") ?? "") as SerializedRegistrationCredential;
}

/** Re-authenticate for `action` in a browser tab, with a passkey or any other method there. */
export async function proveInTab(action: ReauthAction): Promise<string> {
  const state = randomValue();
  const verifier = randomValue();
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier));
  const url = await beginInTab(action, {
    redirect_uri: `${APP_LINK}?state=${state}`,
    code_challenge: bufferToBase64Url(new Uint8Array(digest)),
    code_challenge_method: "S256",
  });
  const answer = await runTab(url, state);
  return exchangeTabCode(answer.get("code") ?? "", verifier);
}

/** What the tab was opened with (the URL's fragment), or null when the link is damaged. */
export function readPasskeyTabRequest(hash: string): PasskeyTabRequest | null {
  const params = new URLSearchParams(hash.replace(/^#/, ""));
  const state = params.get("state");
  const encoded = params.get("options");
  if (!state || !/^[\w-]+$/.test(state) || !encoded) return null;
  try {
    const options = decodeJson(encoded) as Partial<ServerRegistrationOptions> | null;
    if (!options?.challenge || !options.user?.id || !options.user.name || !options.rp) return null;
    return { state, options: options as ServerRegistrationOptions };
  } catch {
    return null;
  }
}

/** The app's link carrying the new credential. */
export function passkeyTabLink(
  state: string,
  credential: SerializedRegistrationCredential,
): string {
  return `${APP_LINK}?state=${state}&credential=${encodeJson(credential)}`;
}
