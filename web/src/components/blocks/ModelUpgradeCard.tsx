import { useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import {
  answerModelUpgrade,
  describeUpgradeResult,
  type ModelUpgradeCardData,
  type ModelUpgradeDecision,
} from "@/lib/modelUpgradeApi";

export interface ModelUpgradeCardProps {
  /** The Inbox item that carries the offer. */
  itemId: string;
  card: ModelUpgradeCardData;
  /** Runs once the server applied the answer, with a sentence saying what changed. */
  onAnswered?: (decision: ModelUpgradeDecision, summary: string) => void;
}

/**
 * The two answers to a newer-model offer. The item's text lists what the
 * upgrade moves; nothing changes until the owner picks Upgrade.
 */
export function ModelUpgradeCard({ itemId, card, onAnswered }: ModelUpgradeCardProps) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // A second click before React disables the buttons must not send a second answer.
  const inFlight = useRef(false);

  const answer = async (decision: ModelUpgradeDecision) => {
    if (inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setError(null);
    try {
      const result = await answerModelUpgrade(itemId, decision);
      onAnswered?.(decision, describeUpgradeResult(card, result));
    } catch (err) {
      setError(err instanceof Error && err.message ? err.message : "The request failed.");
      inFlight.current = false;
      setBusy(false);
    }
  };

  return (
    <div className="mt-3 flex flex-col gap-2" data-testid="model-upgrade-card">
      <p className="text-sm text-muted-foreground">
        Upgrading keeps each conversation. A busy session switches when its turn ends. If you keep
        the current version, you won&apos;t be asked about {card.label} again.
      </p>
      <div className="flex flex-wrap items-center gap-1.5">
        <Button
          type="button"
          size="xs"
          disabled={busy}
          onClick={() => void answer("upgrade")}
          componentId="inbox.model_upgrade.upgrade"
        >
          Upgrade to {card.label}
        </Button>
        <Button
          type="button"
          size="xs"
          variant="outline"
          disabled={busy}
          onClick={() => void answer("keep")}
          componentId="inbox.model_upgrade.keep"
        >
          Keep current version
        </Button>
      </div>
      {error !== null && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
    </div>
  );
}
