import { ShieldAlertIcon } from "lucide-react";
import { CircuitBreakerControls } from "@/components/blocks/CircuitBreakerControls";
import { TreeBudgetBar } from "@/components/TreeBudgetBar";
import { useActiveRootSessionId } from "@/hooks/useSession";
import { useCircuitBreakerBanner } from "@/hooks/useCircuitBreakerBanner";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import type { CircuitBreakerBannerState } from "@/lib/circuitBreakerBanner";

export interface CircuitBreakerBannerProps {
  /** The root session the breaker fenced; what the resume and stop routes take. */
  tripId: string;
  banner: CircuitBreakerBannerState;
}

/**
 * Compact bar above the composer when the burn-rate breaker fenced the session:
 * why, plus Resume & Snooze and (until it escalated) Hard Stop Now.
 */
export function CircuitBreakerBanner({ tripId, banner }: CircuitBreakerBannerProps) {
  return (
    <div
      data-testid="circuit-breaker-banner"
      data-stage={banner.stage}
      className="mx-3 mb-2 flex flex-col gap-2 rounded-xl border border-status-red/30 bg-status-red/10 px-3 py-2 text-ui"
    >
      <div className="flex items-start gap-2">
        <ShieldAlertIcon aria-hidden className="mt-0.5 size-4 shrink-0 text-status-red" />
        <p className="min-w-0 flex-1 break-words">
          <span className="font-medium">Circuit breaker fenced this session</span>
          {banner.reason && <span> — {banner.reason}</span>}
        </p>
      </div>
      <CircuitBreakerControls
        // A fresh fence is a fresh set of controls, not the last one's confirmation.
        key={`${tripId}:${banner.stage}`}
        tripId={tripId}
        showHardStop={banner.stage === "interrupted"}
        componentIdPrefix="chat.circuit_breaker_banner"
      />
    </div>
  );
}

function ActiveBanner({ conversationId }: { conversationId: string }) {
  const rootSessionId = useActiveRootSessionId(conversationId);
  const banner = useCircuitBreakerBanner(rootSessionId);
  if (!rootSessionId) return null;
  return (
    <div data-circuit-breaker-slot className="relative z-20 shrink-0">
      {banner && <CircuitBreakerBanner tripId={rootSessionId} banner={banner} />}
      <TreeBudgetBar rootSessionId={rootSessionId} />
    </div>
  );
}

/**
 * Mounts the banner for the chat page's session where the server offers the
 * breaker, and nothing otherwise, so servers without it pay no extra requests.
 */
export function CircuitBreakerBannerSlot({ conversationId }: { conversationId: string | null }) {
  const info = useServerInfo();
  if (info === "loading" || info.circuit_breaker_available !== true || !conversationId) return null;
  return <ActiveBanner conversationId={conversationId} />;
}
