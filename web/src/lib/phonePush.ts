// Notices on this phone through the user's own ntfy server, sent by the Omnigent server.
//
// While they are on, the page notifies about nothing itself and drops its background
// connection. So it checks at every start and return that the server still sends them, and
// takes over again, with a warning, when it doesn't.

import { useSyncExternalStore } from "react";

import {
  readHoldNotificationsForBackgroundWork,
  subscribeHoldNotificationsForBackgroundWork,
} from "@/lib/backgroundWorkNotifications";
import { authenticatedFetch } from "@/lib/identity";
import { isAndroidShell, isNativeShell } from "@/lib/nativeBridge";
import { readNotificationMode, subscribeNotificationMode } from "@/lib/notificationPreferences";
import { isOwnerLevel } from "@/lib/permissionsApi";
import { isPageHidden } from "@/lib/reconnectBackoff";
import { createStoredPreference } from "@/lib/storedChoicePreference";

const URL = "/v1/settings/phone-notices";
export const PHONE_PUSH_STORAGE_KEY = "omnigent:phone-notices";
/** The server counts a session as on screen for twice this long. */
export const ON_SCREEN_EVERY_MS = 10_000;
/** Sign-out waits at most this long for the server to stop. */
export const LEAVE_TIMEOUT_MS = 2_000;

/**
 * What a notice should open on this phone: the Omnigent app, or the browser where that's what
 * the user has. `null` off Android, where notices aren't offered.
 */
export function phoneLink(): "app" | "web" | null {
  if (isAndroidShell()) return "app";
  return !isNativeShell() && /Android/i.test(navigator.userAgent) ? "web" : null;
}

/**
 * - `unavailable`: the server can't notify this user, or this isn't an Android phone.
 * - `off`: offered, and not turned on here.
 * - `on`: the server notifies, and the page doesn't.
 * - `failing`: ntfy refused the last notice, so the page notifies too.
 * - `stopped`: turned on here, but the server has it off, so only the page notifies.
 */
export type PhonePushState = "unavailable" | "off" | "on" | "failing" | "stopped";

export interface PhonePush {
  state: PhonePushState;
  /** Opens the topic in the ntfy app. */
  topicLink: string | null;
}

// Whether this phone relies on the notices; other phones of the same user may not.
const relied = createStoredPreference<boolean>(
  PHONE_PUSH_STORAGE_KEY,
  (stored) => (stored === "on" ? true : undefined),
  false,
);
const listeners = new Set<() => void>();
let current: PhonePush | null = null;
// The settings the server last confirmed, so an unchanged one isn't sent again.
let saved: string | null = null;
// Counts checks, so a slow answer can't undo a newer one.
let checks = 0;

function read(): PhonePush {
  // Trusted until the first check answers, or a start would notify twice.
  current ??= {
    state: phoneLink() !== null && relied.read() ? "on" : "unavailable",
    topicLink: null,
  };
  return current;
}

function set(next: PhonePush): void {
  const before = read();
  if (before.state === next.state && before.topicLink === next.topicLink) return;
  current = next;
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** Live state of the notices on this phone. */
export function usePhonePush(): PhonePush {
  return useSyncExternalStore(subscribe, read, read);
}

/** Whether the server notifies this phone, so the page needn't. */
export function isPhonePushActive(): boolean {
  return read().state === "on";
}

/** The settings to notify by, which are this device's. */
function wanted(): string {
  return JSON.stringify({
    filter: readNotificationMode(),
    hold_for_background_work: readHoldNotificationsForBackgroundWork(),
    app_origin: window.location.origin,
    link: phoneLink(),
  });
}

async function save(): Promise<boolean> {
  const body = wanted();
  if (body === saved) return true;
  try {
    const response = await authenticatedFetch(URL, {
      method: "PUT",
      retryRateLimited: true,
      replaces: "phone-notices",
      headers: { "Content-Type": "application/json" },
      body,
    });
    if (response.ok) saved = body;
    return response.ok;
  } catch {
    return false;
  }
}

/** Ask the server whether notices are on and getting through. */
export async function checkPhonePush(): Promise<void> {
  if (phoneLink() === null) return;
  checks += 1;
  const check = checks;
  let next: PhonePush;
  try {
    const response = await authenticatedFetch(URL);
    if (response.status === 404) {
      next = { state: relied.read() ? "stopped" : "unavailable", topicLink: null };
    } else if (response.ok) {
      const answer = (await response.json()) as {
        on: boolean;
        topic_link: string | null;
        failure: string | null;
      };
      const working = answer.failure === null ? "on" : "failing";
      const state = answer.on ? working : "stopped";
      next = { state: relied.read() ? state : "off", topicLink: answer.topic_link };
    } else {
      return;
    }
  } catch {
    // Out of reach: the next return asks again.
    return;
  }
  if (check !== checks) return;
  set(next);
  if (next.state === "on" || next.state === "failing") await save();
}

export type PhonePushTest = "accepted" | "refused" | "no session";

/** Send a notice now that opens the user's newest session, and say what ntfy made of it. */
export async function sendPhonePushTest(): Promise<PhonePushTest> {
  const list = await authenticatedFetch(
    "/v1/sessions?order=desc&sort_by=updated_at&limit=20&visibility=mine",
  );
  if (!list.ok) throw new Error(`Session list failed: ${list.status}`);
  const { data } = (await list.json()) as {
    data: { id: string; permission_level: number | null }[];
  };
  const own = data.find((session) => isOwnerLevel(session.permission_level));
  if (own === undefined) return "no session";
  const response = await authenticatedFetch(`${URL}/test`, {
    method: "POST",
    retryRateLimited: true,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      session_id: own.id,
      app_origin: window.location.origin,
      link: phoneLink(),
    }),
  });
  if (!response.ok) throw new Error(`Test notice failed: ${response.status}`);
  const accepted = ((await response.json()) as { accepted: boolean }).accepted;
  void checkPhonePush();
  return accepted ? "accepted" : "refused";
}

/** Leave notifying to the server. Call once the user says a test notice arrived. */
export async function turnOnPhonePush(): Promise<boolean> {
  saved = null;
  if (!(await save()) || !relied.write(true)) return false;
  checks += 1;
  set({ ...read(), state: "on" });
  return true;
}

/** Notify from the page again, and stop the server. */
export async function turnOffPhonePush(signal?: AbortSignal): Promise<boolean> {
  try {
    const response = await authenticatedFetch(URL, {
      method: "DELETE",
      retryRateLimited: true,
      replaces: "phone-notices",
      signal,
    });
    // A server that no longer offers them sends none.
    if (!response.ok && response.status !== 404) return false;
  } catch {
    return false;
  }
  saved = null;
  checks += 1;
  relied.write(false);
  set({ ...read(), state: "off" });
  return true;
}

/** Stop the notices on sign-out, on this phone whatever the server answers. */
export async function leavePhonePush(): Promise<void> {
  if (!relied.read()) return;
  await turnOffPhonePush(AbortSignal.timeout(LEAVE_TIMEOUT_MS));
  relied.write(false);
}

/**
 * Keep checking the notices, and keep the server's settings the same as this device's.
 *
 * @param onTrouble - Called when notices this phone relied on stop getting through.
 * @returns Stops following.
 */
export function followPhonePush(onTrouble: () => void): () => void {
  if (phoneLink() === null) return () => {};
  const inTrouble = () => ["failing", "stopped"].includes(read().state);
  let troubled = false;
  const unsubscribes = [
    subscribe(() => {
      if (inTrouble() && !troubled) onTrouble();
      troubled = inTrouble();
    }),
    ...[subscribeNotificationMode, subscribeHoldNotificationsForBackgroundWork].map((follow) =>
      follow(() => {
        if (isPhonePushActive()) void save();
      }),
    ),
  ];
  const onVisibilityChange = () => {
    if (!isPageHidden()) void checkPhonePush();
  };
  document.addEventListener("visibilitychange", onVisibilityChange);
  void checkPhonePush();
  return () => {
    document.removeEventListener("visibilitychange", onVisibilityChange);
    for (const unsubscribe of unsubscribes) unsubscribe();
  };
}

/**
 * Tell the server which session is on this phone's screen, so its notices can wait there.
 *
 * @param sessionId - The open session, if any.
 * @param socket - The connection to tell it over.
 * @returns Stops telling, and says the session is gone.
 */
export function followScreen(
  sessionId: string | undefined,
  socket: {
    showOnScreen: (sessionId: string | null) => void;
    subscribeStatus: (listener: () => void) => () => void;
  },
): () => void {
  const tell = () => socket.showOnScreen(isPageHidden() ? null : (sessionId ?? null));
  // A new connection knows nothing yet.
  const unsubscribe = socket.subscribeStatus(tell);
  const timer = setInterval(() => {
    if (sessionId !== undefined && !isPageHidden()) tell();
  }, ON_SCREEN_EVERY_MS);
  document.addEventListener("visibilitychange", tell);
  tell();
  return () => {
    unsubscribe();
    clearInterval(timer);
    document.removeEventListener("visibilitychange", tell);
    socket.showOnScreen(null);
  };
}

/** Test hook: forget everything but what is stored. */
export function resetPhonePushForTests(): void {
  current = null;
  saved = null;
}
