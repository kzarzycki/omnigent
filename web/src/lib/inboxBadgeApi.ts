// Typed client for the caller's sidebar Inbox badge setting
// (`omnigent/server/routes/user_settings.py`). A null `mode` follows the server default.

import type { InboxBadgeMode } from "./capabilities";
import { authenticatedFetch } from "./identity";
import { apiErrorFromResponse } from "./sessionsApi";

const INBOX_BADGE_PATH = "/v1/settings/inbox-badge";

export interface InboxBadgeSetting {
  /** The caller's own choice, or null to follow the server default. */
  mode: InboxBadgeMode | null;
  /** The server's setup default. */
  default: InboxBadgeMode;
  /** What applies: `mode` when set, else `default`. */
  effective: InboxBadgeMode;
}

export async function getInboxBadge(): Promise<InboxBadgeSetting> {
  const res = await authenticatedFetch(INBOX_BADGE_PATH);
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as InboxBadgeSetting;
}

export async function saveInboxBadge(mode: InboxBadgeMode | null): Promise<InboxBadgeSetting> {
  const res = await authenticatedFetch(INBOX_BADGE_PATH, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ mode }),
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as InboxBadgeSetting;
}
