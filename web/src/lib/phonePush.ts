// Registers this phone with the server for push notices, so agents can reach it while the
// app is closed and the page can drop its background connection.
//
// The native shell holds the push token; the page knows who is signed in and what they want
// to hear, so it does the registering. A shell or server without push leaves it off.

import {
  readHoldNotificationsForBackgroundWork,
  subscribeHoldNotificationsForBackgroundWork,
} from "@/lib/backgroundWorkNotifications";
import { authenticatedFetch } from "@/lib/identity";
import {
  deletePushToken,
  getPushToken,
  isIOSShell,
  onPushTokenChanged,
  supportsPhonePush,
} from "@/lib/nativeBridge";
import { readNotificationMode, subscribeNotificationMode } from "@/lib/notificationPreferences";
import { randomUUID } from "@/lib/randomUUID";

export const INSTALLATION_STORAGE_KEY = "omnigent:push-installation";
/** Sign-out waits at most this long for the server to forget the phone. */
export const LEAVE_TIMEOUT_MS = 2_000;

let active = false;
// Kept here too, for a page that can't store it.
let installation: string | null = null;
let leaving = false;

/** Whether the server tells this phone about its sessions, so a hidden page needn't. */
export function isPhonePushActive(): boolean {
  return active;
}

function installationId(): string {
  try {
    installation ??= window.localStorage.getItem(INSTALLATION_STORAGE_KEY);
  } catch {
    // Unreadable storage: an id for this page's life.
  }
  return installation ?? replaceInstallationId();
}

function replaceInstallationId(): string {
  installation = randomUUID();
  try {
    window.localStorage.setItem(INSTALLATION_STORAGE_KEY, installation);
  } catch {
    // Kept in memory only.
  }
  return installation;
}

async function register(body: string): Promise<boolean> {
  const put = (id: string) =>
    authenticatedFetch(`/v1/push/devices/${id}`, {
      method: "PUT",
      retryRateLimited: true,
      replaces: `push-device:${id}:registration`,
      headers: { "Content-Type": "application/json" },
      body,
    });
  try {
    let response = await put(installationId());
    // The id belongs to whoever was signed in before on this phone.
    if (response.status === 409) response = await put(replaceInstallationId());
    return response.ok;
  } catch {
    return false;
  }
}

/**
 * Keep this phone registered while a user is signed in.
 *
 * @param available Whether the server sends push notices.
 * @returns Stops following; the phone stays registered.
 */
export function followPhonePush(available: boolean): () => void {
  if (!available || !supportsPhonePush()) return () => {};
  let stopped = false;
  let running = false;
  let again = false;
  let registered: string | null = null;

  const syncOnce = async (): Promise<void> => {
    const token = await getPushToken();
    if (stopped || leaving) return;
    if (token === null) {
      active = false;
      return;
    }
    const body = JSON.stringify({
      platform: isIOSShell() ? "ios" : "android",
      token,
      filter: readNotificationMode(),
      hold_for_background_work: readHoldNotificationsForBackgroundWork(),
    });
    if (active && body === registered) return;
    const ok = await register(body);
    if (stopped || leaving) return;
    active = ok;
    registered = body;
  };
  // One at a time, so the server ends with the latest settings.
  const sync = (): void => {
    again = running;
    if (running || stopped) return;
    running = true;
    void syncOnce().finally(() => {
      running = false;
      if (again) sync();
    });
  };
  const retry = (): void => {
    if (!active && !document.hidden) sync();
  };

  const unsubscribes = [
    onPushTokenChanged(sync),
    subscribeNotificationMode(sync),
    subscribeHoldNotificationsForBackgroundWork(sync),
  ];
  document.addEventListener("visibilitychange", retry);
  window.addEventListener("online", retry);
  sync();
  return () => {
    stopped = true;
    active = false;
    for (const unsubscribe of unsubscribes) unsubscribe();
    document.removeEventListener("visibilitychange", retry);
    window.removeEventListener("online", retry);
  };
}

/**
 * Forget this phone before signing out. The shell also drops its token, so a server that
 * can't be reached now stops notifying once the token stops working.
 */
export async function leavePhonePush(): Promise<void> {
  if (!supportsPhonePush()) return;
  leaving = true;
  active = false;
  deletePushToken();
  const id = installationId();
  try {
    await authenticatedFetch(`/v1/push/devices/${id}`, {
      method: "DELETE",
      retryRateLimited: true,
      replaces: `push-device:${id}:registration`,
      signal: AbortSignal.timeout(LEAVE_TIMEOUT_MS),
    });
  } catch {
    // Signing out goes ahead.
  }
}

/** Forget the page's state, as a page load does. */
export function resetPhonePushForTests(): void {
  active = false;
  installation = null;
  leaving = false;
}
