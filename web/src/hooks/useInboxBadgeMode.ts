import { useQuery } from "@tanstack/react-query";

import { useServerInfo } from "@/lib/CapabilitiesContext";
import type { InboxBadgeMode } from "@/lib/capabilities";
import { getOmnigentHostGeneration, getOmnigentServerIdentity } from "@/lib/host";
import { getInboxBadge } from "@/lib/inboxBadgeApi";
import { useViewerId } from "./useViewerId";

/** The query key for the caller's stored badge choice; Settings invalidates it after a save. */
export function useInboxBadgeQueryKey() {
  const viewerId = useViewerId();
  return [
    "inbox-badge",
    getOmnigentServerIdentity() ?? `mount:${getOmnigentHostGeneration()}`,
    viewerId,
  ];
}

/**
 * What the sidebar Inbox badge counts: the user's own choice, else the server's setup
 * default (from `/v1/info`, so there is no flash of the wrong number while the choice
 * loads), else `all`. A failed load or an unknown value leaves the default in place.
 */
export function useInboxBadgeMode(): InboxBadgeMode {
  const info = useServerInfo();
  const loaded = info === "loading" ? undefined : info;
  const offered = loaded?.inbox_badge_setting === true;
  const serverDefault: InboxBadgeMode =
    loaded?.inbox_badge_default === "approvals_only" ? "approvals_only" : "all";
  const queryKey = useInboxBadgeQueryKey();
  const query = useQuery({
    queryKey,
    enabled: offered,
    staleTime: 60_000,
    refetchOnWindowFocus: true,
    queryFn: getInboxBadge,
  });
  const own = offered ? query.data?.mode : null;
  return own === "all" || own === "approvals_only" ? own : serverDefault;
}
