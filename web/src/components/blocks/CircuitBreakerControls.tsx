import { useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import {
  resumeTrip,
  resumeWithBudget,
  stopTrip,
  type SnoozeDuration,
} from "@/lib/circuitBreakerApi";
import {
  BUDGET_CHOICES,
  describeBudget,
  describeResume,
  SNOOZE_OPTIONS,
} from "@/lib/circuitBreakerFormat";

export interface CircuitBreakerControlsProps {
  /** The root session id the breaker acted on. */
  tripId: string;
  /** Offer Hard Stop Now; a session that is already stopped has nothing left to stop. */
  showHardStop: boolean;
  /** Runs once a resume or stop succeeded. */
  onResolved?: () => void;
  /** Prefix of the analytics component ids, e.g. `"inbox.circuit_breaker"`. */
  componentIdPrefix: string;
}

type Pending = SnoozeDuration | "stop" | `budget:${string}`;

function errorMessage(error: unknown): string {
  return error instanceof Error && error.message ? error.message : "The request failed.";
}

/**
 * Resume & Snooze (30m / 2h / this session) and Hard Stop Now for one fenced
 * session. Calls the owner-only breaker routes itself, disables the buttons
 * while a request is in flight, shows a failure inline, and swaps the buttons
 * for a confirmation once the session was resumed or stopped.
 */
export function CircuitBreakerControls({
  tripId,
  showHardStop,
  onResolved,
  componentIdPrefix,
}: CircuitBreakerControlsProps) {
  const [pending, setPending] = useState<Pending | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [confirmation, setConfirmation] = useState<string | null>(null);
  // A second click before React re-renders the disabled buttons must not send a second request.
  const inFlight = useRef(false);

  const run = async (kind: Pending, request: () => Promise<string>) => {
    if (inFlight.current) return;
    inFlight.current = true;
    setPending(kind);
    setError(null);
    try {
      setConfirmation(await request());
      onResolved?.();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      inFlight.current = false;
      setPending(null);
    }
  };

  if (confirmation !== null) {
    return (
      <p
        role="status"
        data-testid="circuit-breaker-confirmation"
        className="text-sm font-medium text-muted-foreground"
      >
        {confirmation}
      </p>
    );
  }

  const busy = pending !== null;
  return (
    <div className="flex flex-col gap-2" data-testid="circuit-breaker-controls">
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="text-sm text-muted-foreground">Resume &amp; Snooze</span>
        {SNOOZE_OPTIONS.map(({ duration, label }) => (
          <Button
            key={duration}
            type="button"
            size="xs"
            variant="outline"
            disabled={busy}
            onClick={() =>
              void run(duration, async () =>
                describeResume(duration, (await resumeTrip(tripId, duration)).snoozed_until),
              )
            }
            componentId={`${componentIdPrefix}.resume.${duration}`}
          >
            {label}
          </Button>
        ))}
        {showHardStop && (
          <Button
            type="button"
            size="xs"
            variant="destructive"
            disabled={busy}
            onClick={() =>
              void run("stop", async () => {
                await stopTrip(tripId);
                return "Stopped";
              })
            }
            componentId={`${componentIdPrefix}.hard_stop`}
          >
            Hard Stop Now
          </Button>
        )}
      </div>
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="text-sm text-muted-foreground">Resume &amp; raise limit</span>
        {BUDGET_CHOICES.map(({ key, label, request }) => (
          <Button
            key={key}
            type="button"
            size="xs"
            variant="outline"
            disabled={busy}
            onClick={() =>
              void run(`budget:${key}`, async () => {
                const result = await resumeWithBudget(tripId, { ...request, ttl: "2h" });
                return result.budget ? `Resumed — ${describeBudget(result.budget)}` : "Resumed";
              })
            }
            componentId={`${componentIdPrefix}.raise.${key}`}
          >
            {label}
          </Button>
        ))}
      </div>
      {error !== null && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
    </div>
  );
}
