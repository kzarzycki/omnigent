// Keeps a page that stays open signed in. The server renews a session when the page asks
// `/v1/me`, which it otherwise does only on load.

import { isFeatureEnabled, type ServerInfo } from "./capabilities";
import { fetchSignedInUserId } from "./identity";

/** A visible page asks again after this long. */
export const ASK_AGAIN_AFTER_MS = 12 * 60 * 60 * 1000;
/** How often a page checks whether that time has come. */
export const CHECK_EVERY_MS = 15 * 60 * 1000;

// When the page last asked: its load, at first. Kept across flag changes.
let askedAt = Date.now();
let asking: Promise<void> | null = null;
let signingOut = false;

function askIfDue(): void {
  if (signingOut) return;
  // A hidden page isn't in use, so its session may end.
  if (document.visibilityState === "hidden") return;
  if (Date.now() - askedAt < ASK_AGAIN_AFTER_MS) return;
  const previous = askedAt;
  askedAt = Date.now();
  asking = fetchSignedInUserId()
    .catch(() => undefined)
    .then((signedInAs) => {
      // No answer: due again at the next check.
      if (signedInAs === undefined) askedAt = previous;
    });
}

/**
 * Stop asking for good, once any answer on its way has arrived. Call it before signing out:
 * an answer that lands after the sign-out would put a renewed session cookie back.
 */
export async function endSessionRenewal(): Promise<void> {
  signingOut = true;
  await asking;
}

/**
 * Ask while the server renews sessions; without the flag, start no timer or listener.
 *
 * @param info - The server's current capabilities.
 * @returns A function that stops asking, or undefined when nothing started.
 */
export function followSessionRenewalGate(info: ServerInfo | "loading"): (() => void) | undefined {
  if (!isFeatureEnabled(info, "sliding_browser_sessions")) return undefined;
  const timer = setInterval(askIfDue, CHECK_EVERY_MS);
  document.addEventListener("visibilitychange", askIfDue);
  return () => {
    clearInterval(timer);
    document.removeEventListener("visibilitychange", askIfDue);
  };
}
