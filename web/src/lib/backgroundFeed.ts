// Slows or closes the session-updates socket while the app is in the background on a
// phone. Kept at full rate there, it stops the radio from ever resting. It is also the
// page's only source of notifications, so it stays open, quietly, where it can notify.

import { isAndroidShell, isElectronShell, isIOSShell } from "@/lib/nativeBridge";
import { readNotificationMode } from "@/lib/notificationPreferences";
import { isPhonePushActive } from "@/lib/phonePush";
import { isPageHidden } from "@/lib/reconnectBackoff";
import type { BackgroundFeed } from "@/lib/sessionUpdatesSocket";

/** How long the page stays hidden before the socket changes, so a glance elsewhere costs nothing. */
export const BACKGROUND_AFTER_MS = 30_000;

/** Whether the page runs on a phone or tablet: a mobile shell, or a browser used by touch. */
function isPhoneClient(): boolean {
  if (isAndroidShell() || isIOSShell()) return true;
  if (isElectronShell()) return false;
  return window.matchMedia?.("(pointer: coarse)").matches === true;
}

/** What the socket should carry once this page has been in the background for a while. */
export function backgroundFeed(): BackgroundFeed {
  if (!isPhoneClient()) return "full";
  // Mobile browsers refuse notifications from a page, so only a shell can show one.
  const canNotify = (isAndroidShell() || isIOSShell()) && readNotificationMode() !== "off";
  // With phone notices the server notifies, and the page needs no connection to do it.
  return canNotify && !isPhonePushActive() ? "quiet" : "closed";
}

/**
 * Keep the socket's feed in step with the page's visibility.
 *
 * @param socket - The connection to slow or close.
 * @returns Stops following and restores the full feed.
 */
export function followPageVisibility(socket: {
  setBackground: (feed: BackgroundFeed) => void;
}): () => void {
  let timer: ReturnType<typeof setTimeout> | null = null;
  let feed: BackgroundFeed = "full";
  const apply = (next: BackgroundFeed): void => {
    if (next === feed) return;
    feed = next;
    socket.setBackground(next);
  };
  const cancel = (): void => {
    if (timer !== null) clearTimeout(timer);
    timer = null;
  };
  const sync = (): void => {
    cancel();
    if (isPageHidden()) timer = setTimeout(() => apply(backgroundFeed()), BACKGROUND_AFTER_MS);
    else apply("full");
  };
  document.addEventListener("visibilitychange", sync);
  sync();
  return () => {
    document.removeEventListener("visibilitychange", sync);
    cancel();
    apply("full");
  };
}
