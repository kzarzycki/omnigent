import { useQuery } from "@tanstack/react-query";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { listPendingHardApprovals, type PendingHardApproval } from "@/lib/approvalsApi";

export const HARD_APPROVALS_QUERY_KEY = ["hard-approvals-pending"] as const;

/** Poll cadence while the broker is on; the sidebar badge and Inbox cards share one query. */
const HARD_APPROVALS_REFETCH_MS = 3000;

/**
 * Pending passkey-gated approval-broker requests (`osudo` and similar).
 *
 * One shared query backs both the sidebar Inbox badge and the Inbox page's
 * cards, so a request created or resolved anywhere shows in both at once;
 * resolving a card invalidates `HARD_APPROVALS_QUERY_KEY` for an immediate
 * refresh. `data` is empty while the broker is off or identity is not ready.
 */
export function useHardApprovals(identityReady: boolean): {
  data: PendingHardApproval[];
  isError: boolean;
} {
  const serverInfo = useServerInfo();
  const enabled = isFeatureEnabled(serverInfo, "approval_broker") && identityReady;
  const query = useQuery({
    queryKey: HARD_APPROVALS_QUERY_KEY,
    queryFn: listPendingHardApprovals,
    enabled,
    refetchInterval: HARD_APPROVALS_REFETCH_MS,
    retry: 1,
  });
  return { data: enabled ? (query.data ?? []) : [], isError: query.isError };
}
