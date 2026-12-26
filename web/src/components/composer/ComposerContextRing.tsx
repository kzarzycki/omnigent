import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import {
  type ContextFillBasis,
  useContextFillBasis,
  writeContextFillBasis,
} from "@/lib/contextFillBasisPreference";
import { formatTokenCount } from "@/lib/formatCost";
import { cn } from "@/lib/utils";

/** Circumference of the progress ring (r=5.5). */
const RING_CIRCUMFERENCE = 2 * Math.PI * 5.5;

export interface ContextFill {
  /** Window the ring is measured against, in tokens. */
  denominator: number;
  /** The basis actually used (the model window when no compaction window is known). */
  basis: ContextFillBasis;
  /** Used fraction of `denominator`, clamped to [0, 1]. */
  fraction: number;
  /** `fraction` as a whole percentage. */
  percent: number;
  /** Whole percentage of the model's full window, clamped to [0, 100]; `null` when unknown. */
  modelPercent: number | null;
  /** Whole percentage of the compaction window, clamped to [0, 100]; `null` when unknown. */
  compactionPercent: number | null;
}

function toPercent(used: number, window: number): number {
  return Math.round(Math.min(Math.max(used / window, 0), 1) * 100);
}

/**
 * Resolve what the ring shows. The autocompaction window is the default
 * denominator; the model's full window is used when that is the chosen basis or
 * when the server reported no compaction window. `null` when neither is usable.
 */
export function computeContextFill(
  tokensUsed: number | null,
  contextWindow: number | null,
  compactionWindow: number | null,
  basis: ContextFillBasis,
): ContextFill | null {
  if (tokensUsed == null) return null;
  const modelWindow = contextWindow != null && contextWindow > 0 ? contextWindow : null;
  const compaction = compactionWindow != null && compactionWindow > 0 ? compactionWindow : null;
  const useCompaction = basis === "compaction" && compaction !== null;
  const denominator = useCompaction ? compaction : (modelWindow ?? compaction);
  if (denominator == null) return null;
  const fraction = Math.min(Math.max(tokensUsed / denominator, 0), 1);
  return {
    denominator,
    basis: useCompaction || modelWindow === null ? "compaction" : "model",
    fraction,
    percent: Math.round(fraction * 100),
    modelPercent: modelWindow === null ? null : toPercent(tokensUsed, modelWindow),
    compactionPercent: compaction === null ? null : toPercent(tokensUsed, compaction),
  };
}

/**
 * Whole-number percentage of the context window used, clamped to 100, or
 * ``null`` when either figure is unknown or the window is not positive.
 */
export function contextUsedPercent(
  contextWindow: number | null,
  tokensUsed: number | null,
): number | null {
  if (contextWindow == null || contextWindow <= 0 || tokensUsed == null) return null;
  return Math.round(Math.min(tokensUsed / contextWindow, 1) * 100);
}

/**
 * Compact context-usage ring for the composer workspace bar.
 *
 * Grayscale by design — a near-full context window is a neutral fact, not an
 * error, so the ring never escalates to warning/destructive colors. Self-nulls
 * when there is nothing to show, so the landing/pre-session window (no context
 * figures) renders nothing.
 *
 * By default the ring fills toward the *autocompaction* window; clicking it
 * switches to the model's full window (persisted per device). The tooltip always
 * names both windows.
 *
 * @param contextWindow - The model's full context window in tokens.
 * @param compactionWindow - Tokens at which the session auto-compacts, or `null`
 *   when unknown (the ring then measures the model window).
 * @param tokensUsed - Tokens consumed so far, or `null` when unknown.
 */
export function ComposerContextRing({
  contextWindow,
  compactionWindow = null,
  tokensUsed,
  className,
}: {
  contextWindow: number | null;
  compactionWindow?: number | null;
  tokensUsed: number | null;
  className?: string;
}) {
  const preferred = useContextFillBasis();
  const fill = computeContextFill(tokensUsed, contextWindow, compactionWindow, preferred);
  if (fill === null || tokensUsed === null) return null;

  const toCompaction = fill.basis === "compaction";
  // Arc, %, label, and tooltip all encode context USED: a fresh session
  // shows an empty ring at 0% and the ring fills as context is consumed.
  const usedArc = fill.fraction * RING_CIRCUMFERENCE;
  const canToggle =
    contextWindow != null && contextWindow > 0 && compactionWindow != null && compactionWindow > 0;
  const label = toCompaction
    ? `${fill.percent}% of autocompact limit used`
    : `${fill.percent}% of context used`;

  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <button
          type="button"
          data-testid="composer-context-ring"
          data-basis={fill.basis}
          className={cn(
            "flex shrink-0 items-center rounded-full bg-transparent p-0 text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:ring-offset-2 focus-visible:ring-offset-background",
            className,
          )}
          aria-label={label}
          onClick={() => {
            if (canToggle) {
              writeContextFillBasis(preferred === "compaction" ? "model" : "compaction");
            }
          }}
        >
          {/* Tight stroke bounds keep the visible icon-to-label gap consistent. */}
          <svg viewBox="1.5 1.5 13 13" width="13" height="13" fill="none" aria-hidden="true">
            {/* Track */}
            <circle cx="8" cy="8" r="5.5" stroke="currentColor" strokeWidth="2" opacity="0.2" />
            {/* Used arc — skipped at 0, where round linecaps would still paint a dot. */}
            {usedArc > 0 && (
              <circle
                cx="8"
                cy="8"
                r="5.5"
                stroke="currentColor"
                strokeWidth="2"
                strokeLinecap="round"
                strokeDasharray={`${usedArc} ${RING_CIRCUMFERENCE}`}
                transform="rotate(-90 8 8)"
              />
            )}
          </svg>
        </button>
      </TooltipTrigger>
      <TooltipContent side="top" className="flex-col items-start gap-0 px-3 py-2 text-left text-sm">
        <p className="tabular-nums text-ui leading-tight">
          {toCompaction ? `${fill.percent}% of autocompact limit` : `${fill.percent}% context used`}
        </p>
        <p className="tabular-nums text-neutral-400 leading-tight dark:text-muted-foreground">
          {formatTokenCount(tokensUsed)} / {formatTokenCount(fill.denominator)} tokens
          {toCompaction ? ` used (autocompact at ${formatTokenCount(fill.denominator)})` : ""}
        </p>
        {/* The other window, so both denominators are always visible. */}
        {toCompaction && contextWindow != null && contextWindow > 0 && (
          <p
            data-testid="composer-context-ring-secondary-window"
            className="tabular-nums text-neutral-400 leading-tight dark:text-muted-foreground"
          >
            Model window: {formatTokenCount(contextWindow)} tokens ({fill.modelPercent}% used)
          </p>
        )}
        {!toCompaction && compactionWindow != null && compactionWindow > 0 && (
          <p
            data-testid="composer-context-ring-secondary-window"
            className="tabular-nums text-neutral-400 leading-tight dark:text-muted-foreground"
          >
            Autocompact window: {formatTokenCount(compactionWindow)} tokens (
            {fill.compactionPercent}% used)
          </p>
        )}
        {canToggle && (
          <p className="text-neutral-400 leading-tight dark:text-muted-foreground">
            Click to measure against the {toCompaction ? "model window" : "autocompact window"}
          </p>
        )}
      </TooltipContent>
    </Tooltip>
  );
}
