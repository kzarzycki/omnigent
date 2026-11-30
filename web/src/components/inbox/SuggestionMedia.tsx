import { CircuitBreakerCard } from "@/components/blocks/CircuitBreakerCard";
import { SuggestionChart } from "@/components/inbox/SuggestionChart";
import { parseCircuitBreakerCard, type SuggestionMediaBlock } from "@/lib/proactiveInbox";

/**
 * Draws a suggestion's rich-content blocks in order. A block type this build
 * does not know is skipped, so the server can add types before every client
 * can draw them.
 *
 * `onCircuitBreakerResolved` runs after the owner resumed or hard-stopped the
 * session from a circuit-breaker alert block.
 */
export function SuggestionMedia({
  media,
  onCircuitBreakerResolved,
}: {
  media: SuggestionMediaBlock[];
  onCircuitBreakerResolved?: () => void;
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
        return null;
      })}
    </>
  );
}
