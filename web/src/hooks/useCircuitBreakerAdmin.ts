import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  getAdminCircuitBreaker,
  resetAdminCircuitBreaker,
  saveAdminCircuitBreaker,
  type AdminCircuitBreaker,
  type AdminCircuitBreakerUpdate,
} from "@/lib/circuitBreakerApi";
import { getOmnigentHostGeneration, getOmnigentServerIdentity } from "@/lib/host";
import { useViewerId } from "./useViewerId";

function useAdminKey() {
  const viewerId = useViewerId();
  return [
    "circuit-breaker-admin",
    getOmnigentServerIdentity() ?? `mount:${getOmnigentHostGeneration()}`,
    viewerId,
  ];
}

/**
 * The server-wide circuit breaker setting and the two ways to change it. Call only for an admin
 * on a server that offers the breaker.
 */
export function useCircuitBreakerAdmin(enabled: boolean) {
  const queryKey = useAdminKey();
  const queryClient = useQueryClient();
  const query = useQuery({ queryKey, enabled, staleTime: 30_000, queryFn: getAdminCircuitBreaker });
  const onSuccess = (data: AdminCircuitBreaker) => {
    queryClient.setQueryData(queryKey, data);
  };
  const save = useMutation({
    mutationFn: (body: AdminCircuitBreakerUpdate) => saveAdminCircuitBreaker(body),
    onSuccess,
  });
  const reset = useMutation({ mutationFn: resetAdminCircuitBreaker, onSuccess });
  return { query, save, reset };
}
