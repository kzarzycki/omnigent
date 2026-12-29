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

async function askIfDue(): Promise<void> {
  // A hidden page isn't in use, so its session may end.
  if (document.visibilityState === "hidden") return;
  if (Date.now() - askedAt < ASK_AGAIN_AFTER_MS) return;
  const previous = askedAt;
  askedAt = Date.now();
  // No answer: due again at the next check.
  const signedInAs = await fetchSignedInUserId().catch(() => undefined);
  if (signedInAs === undefined) askedAt = previous;
}

/**
 * Ask while the server renews sessions; without the flag, start no timer or listener.
 *
 * @param info - The server's current capabilities.
 * @returns A function that stops asking, or undefined when nothing started.
 */
export function followSessionRenewalGate(info: ServerInfo | "loading"): (() => void) | undefined {
  if (!isFeatureEnabled(info, "sliding_browser_sessions")) return undefined;
  const check = () => void askIfDue();
  const timer = setInterval(check, CHECK_EVERY_MS);
  document.addEventListener("visibilitychange", check);
  return () => {
    clearInterval(timer);
    document.removeEventListener("visibilitychange", check);
  };
}
