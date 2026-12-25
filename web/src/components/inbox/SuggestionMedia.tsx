import { CircuitBreakerCard } from "@/components/blocks/CircuitBreakerCard";
import { ModelUpgradeCard, type ModelUpgradeCardProps } from "@/components/blocks/ModelUpgradeCard";
import { SuggestionChart } from "@/components/inbox/SuggestionChart";
import {
  parseCircuitBreakerCard,
  parseModelUpgradeCard,
  type SuggestionMediaBlock,
} from "@/lib/proactiveInbox";

/**
 * Draws a suggestion's rich-content blocks in order. A block type this build
 * does not know is skipped, so the server can add types before every client
 * can draw them.
 *
 * `onCircuitBreakerResolved` runs after the owner resumed or hard-stopped the
 * session from a circuit-breaker alert block, `onModelUpgradeAnswered` after
 * they answered a newer-model offer.
 */
export function SuggestionMedia({
  itemId,
  media,
  onCircuitBreakerResolved,
  onModelUpgradeAnswered,
}: {
  itemId: string;
  media: SuggestionMediaBlock[];
  onCircuitBreakerResolved?: () => void;
  onModelUpgradeAnswered?: ModelUpgradeCardProps["onAnswered"];
}) {
  return (
    <>
      {media.map((block, index) => {
        // Blocks have no ids, and their order never changes.
        if (block.type === "chart") {
          // oxlint-disable-next-line react/no-array-index-key
          return <SuggestionChart key={index} chart={block.chart} />;
        }
        if (block.type === "circuit_breaker") {
          const card = parseCircuitBreakerCard(block.circuit_breaker);
          return card ? (
            // oxlint-disable-next-line react/no-array-index-key
            <CircuitBreakerCard key={index} card={card} onResolved={onCircuitBreakerResolved} />
          ) : null;
        }
        if (block.type === "model_upgrade") {
          const card = parseModelUpgradeCard(block.model_upgrade);
          return card ? (
            <ModelUpgradeCard
              // oxlint-disable-next-line react/no-array-index-key
              key={index}
              itemId={itemId}
              card={card}
              onAnswered={onModelUpgradeAnswered}
            />
          ) : null;
        }
        return null;
      })}
    </>
  );
}
