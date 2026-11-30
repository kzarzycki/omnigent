import { CheckIcon, CircleDotIcon, XIcon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import type { CircuitBreakerCardData } from "@/lib/circuitBreakerApi";
import { STAGE_LABELS } from "@/lib/circuitBreakerFormat";
import { Link } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { CircuitBreakerControls } from "./CircuitBreakerControls";

const MAX_CONTRIBUTORS = 3;
const MAX_TOOL_CALLS = 5;
const COMPONENT_ID_PREFIX = "inbox.circuit_breaker";

const STAGE_BADGE_CLASS: Record<CircuitBreakerCardData["stage"], string> = {
  warning: "bg-status-yellow/12 text-status-yellow",
  interrupted: "bg-status-red/12 text-status-red",
  stopped: "bg-status-red/12 text-status-red",
};

const TOOL_STATUS: Record<
  CircuitBreakerCardData["tool_calls"][number]["status"],
  { label: string; icon: typeof CheckIcon; className: string }
> = {
  ok: { label: "ok", icon: CheckIcon, className: "text-status-green" },
  error: { label: "error", icon: XIcon, className: "text-status-red" },
  pending: { label: "pending", icon: CircleDotIcon, className: "text-muted-foreground" },
};

function formatUsd(usd: number): string {
  return `$${usd.toFixed(2)}`;
}

function formatTokens(tokens: number): string {
  return new Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 1 }).format(
    tokens,
  );
}

function sessionPath(sessionId: string): string {
  return `/c/${encodeURIComponent(sessionId)}`;
}

export interface CircuitBreakerCardProps {
  card: CircuitBreakerCardData;
  /** Runs after the owner resumed or hard-stopped the session from this card. */
  onResolved?: () => void;
}

/**
 * One burn-rate circuit-breaker alert: what tripped, who burned it, the last
 * tool calls, and, once the session is fenced, the owner's Resume & Snooze and
 * Hard Stop Now controls.
 */
export function CircuitBreakerCard({ card, onResolved }: CircuitBreakerCardProps) {
  const chips = [card.harness, card.model, card.host].filter(
    (chip): chip is string => typeof chip === "string" && chip !== "",
  );
  const contributors = card.contributors.slice(0, MAX_CONTRIBUTORS);
  const toolCalls = card.tool_calls.slice(0, MAX_TOOL_CALLS);
  const enforced = card.mode === "enforce";

  return (
    <div data-testid="circuit-breaker-card" data-stage={card.stage} className="flex flex-col gap-3">
      <div className="flex flex-wrap items-center gap-2">
        <Badge
          variant="outline"
          data-testid="circuit-breaker-stage"
          className={cn("border-transparent", STAGE_BADGE_CLASS[card.stage])}
        >
          {STAGE_LABELS[card.stage]}
        </Badge>
        <span className="text-ui font-medium" data-testid="circuit-breaker-summary">
          {card.summary}
        </span>
      </div>

      <p className="text-sm text-muted-foreground">
        Session:{" "}
        <Link
          to={sessionPath(card.trip_id)}
          componentId="inbox.circuit_breaker.open_session"
          className="text-foreground underline underline-offset-2"
        >
          {card.session_title || card.trip_id}
        </Link>
      </p>

      {chips.length > 0 && (
        <ul className="flex flex-wrap gap-1.5" aria-label="Session details">
          {chips.map((chip) => (
            <li key={chip}>
              <Badge variant="secondary">{chip}</Badge>
            </li>
          ))}
        </ul>
      )}

      {contributors.length > 0 && (
        <section aria-label="Top contributing sessions" className="flex flex-col gap-1">
          <h3 className="text-xs font-medium text-muted-foreground">Top contributing sessions</h3>
          <ul className="flex flex-col gap-0.5 text-sm">
            {contributors.map((contributor) => (
              <li
                key={contributor.session_id}
                className="flex items-baseline justify-between gap-3"
              >
                <Link
                  to={sessionPath(contributor.session_id)}
                  componentId="inbox.circuit_breaker.open_contributor"
                  className="min-w-0 truncate underline underline-offset-2"
                >
                  {contributor.title || contributor.session_id}
                </Link>
                <span className="shrink-0 text-muted-foreground">
                  {formatUsd(contributor.usd)} · {formatTokens(contributor.weighted_tokens)} tokens
                </span>
              </li>
            ))}
          </ul>
        </section>
      )}

      {toolCalls.length > 0 && (
        <section aria-label="Last tool calls" className="flex flex-col gap-1">
          <h3 className="text-xs font-medium text-muted-foreground">Last tool calls</h3>
          <ul className="flex flex-col gap-0.5 text-sm">
            {toolCalls.map((call, index) => {
              const status = TOOL_STATUS[call.status];
              const StatusIcon = status.icon;
              return (
                // The same tool can repeat with identical arguments, in a fixed order.
                // oxlint-disable-next-line react/no-array-index-key
                <li key={index} className="flex items-baseline gap-2" data-status={call.status}>
                  <StatusIcon
                    role="img"
                    aria-label={status.label}
                    className={cn("size-3 shrink-0 self-center", status.className)}
                  />
                  <span className="shrink-0 font-medium">{call.tool}</span>
                  {call.args && (
                    <code className="min-w-0 truncate font-mono text-xs text-muted-foreground">
                      {call.args}
                    </code>
                  )}
                </li>
              );
            })}
          </ul>
        </section>
      )}

      {!enforced ? (
        <p className="text-sm text-muted-foreground" data-testid="circuit-breaker-audit-note">
          Audit mode: nothing was stopped
        </p>
      ) : card.stage === "warning" ? null : (
        <CircuitBreakerControls
          tripId={card.trip_id}
          showHardStop={card.stage === "interrupted"}
          onResolved={onResolved}
          componentIdPrefix={COMPONENT_ID_PREFIX}
        />
      )}
    </div>
  );
}
