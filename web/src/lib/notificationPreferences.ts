// Per-device notification filter preference. Persisted in localStorage so
// each device (e.g. desktop browser vs. Android shell) can independently choose
// whether to notify on all activity, only Inbox questions/approvals, or stay silent.

import { createStoredChoicePreference } from "./storedChoicePreference";

export const NOTIFICATION_MODE_STORAGE_KEY = "omnigent:notification-filter";

export const notificationModes = ["all", "questions", "off"] as const;
export type NotificationMode = (typeof notificationModes)[number];

export const DEFAULT_NOTIFICATION_MODE: NotificationMode = "all";

const preference = createStoredChoicePreference(
  NOTIFICATION_MODE_STORAGE_KEY,
  notificationModes,
  DEFAULT_NOTIFICATION_MODE,
);

/** Read the preference; storage errors and unknown values mean the default. */
export const readNotificationMode = preference.read;

/** Persist the preference and notify listeners already on screen. */
export const writeNotificationMode = preference.write;

/** Re-read after a same-tab storage write that bypassed `writeNotificationMode`. */
export const notifyNotificationModeChanged = preference.notifyChanged;

/** Subscribe to changes from this tab or other windows; returns unsubscribe. */
export const subscribeNotificationMode = preference.subscribe;

/** Live value of the preference, including changes made in other windows. */
export const useNotificationMode = preference.use;
