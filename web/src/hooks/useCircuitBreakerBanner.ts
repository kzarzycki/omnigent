import { useEffect, useState } from "react";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { getCircuitBreakerStatus } from "@/lib/circuitBreakerApi";
import {
  bannerFromStatus,
  resolveBanner,
  type CircuitBreakerBannerState,
} from "@/lib/circuitBreakerBanner";
import { useChatStore } from "@/store/chatStore";

/**
 * The circuit-breaker banner for the session being viewed, or `null` when its
 * spawn tree is not fenced.
 *
 * Live `session.circuit_breaker` events keep it current. Events are transient,
 * so once per root session (when the server offers the breaker) it also reads
 * `GET /v1/circuit-breaker/status` and shows the banner when that session is
 * fenced; a reload therefore does not lose the fence.
 *
 * @param rootSessionId The root of the viewed session's spawn tree, e.g.
 *   `"conv_abc123"`; `null` while unresolved. The breaker acts on, and
 *   publishes about, the root.
 */
export function useCircuitBreakerBanner(
  rootSessionId: string | null,
): CircuitBreakerBannerState | null {
  const info = useServerInfo();
  const available = info !== "loading" && info.circuit_breaker_available === true;
  const event = useChatStore((s) => s.circuitBreaker);
  const [seed, setSeed] = useState<{
    rootSessionId: string;
    banner: CircuitBreakerBannerState | null;
  } | null>(null);

  useEffect(() => {
    if (!available || !rootSessionId) return;
    let cancelled = false;
    getCircuitBreakerStatus().then(
      (status) => {
        if (!cancelled) setSeed({ rootSessionId, banner: bannerFromStatus(status, rootSessionId) });
      },
      () => {
        // A banner is a convenience: without the status, live events still drive it.
      },
    );
    return () => {
      cancelled = true;
    };
  }, [available, rootSessionId]);

  if (!available) return null;
  return resolveBanner(
    event,
    rootSessionId,
    seed?.rootSessionId === rootSessionId ? seed.banner : null,
  );
}
