import { useCallback, useEffect, useRef, useState, type Ref } from "react";

import { HoverCard, HoverCardContent, HoverCardTrigger } from "@/components/ui/hover-card";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useFlyoutBoundary } from "@/hooks/useFlyoutBoundary";
import {
  type ContextFillBasis,
  useContextFillBasis,
  writeContextFillBasis,
} from "@/lib/contextFillBasisPreference";
import { formatTokenCount } from "@/lib/formatCost";
import { cn } from "@/lib/utils";

/** Circumference of the progress ring (r=5.5). */
const RING_CIRCUMFERENCE = 2 * Math.PI * 5.5;

/** Id of the context tray, which the ring controls. */
export const CONTEXT_TRAY_ID = "composer-context-tray";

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

/** Shared look of the ring's hover summary, as a tooltip or as a hover card. */
const SUMMARY_CLASS = "flex-col items-start gap-0 px-3 py-2 text-left text-sm";

/**
 * Compact context-usage ring for the composer workspace bar.
 *
 * Grayscale by design — a near-full context window is a neutral fact, not an
 * error, so the ring never escalates to warning/destructive colors. Self-nulls
 * when there is nothing to show, so the landing/pre-session window (no context
 * figures) renders nothing.
 *
 * By default the ring fills toward the *autocompaction* window when reported;
 * users can switch between the autocompaction window and the model's full
 * window (persisted per device), and the hover summary always names both.
 *
 * @param contextWindow - Total context window in tokens; ``<= 0``/``null``
 *   renders nothing unless a positive ``compactionWindow`` is provided.
 * @param compactionWindow - Tokens at which the session auto-compacts, or `null`
 *   when unknown (the ring then measures the model window).
 * @param tokensUsed - Tokens consumed so far, or ``null`` when unknown.
 * @param onToggleBreakdown - Opens or closes the session's context tray. With
 *   it, a click on the ring or on the hover card's headline toggles the tray;
 *   without it (no session yet) the ring is a plain tooltip.
 * @param breakdownOpen - Whether the tray is open; the hover summary stays
 *   quiet while it is.
 * @param triggerRef - Receives the ring, so a closing tray can hand focus back.
 */
export function ComposerContextRing({
  contextWindow,
  compactionWindow = null,
  tokensUsed,
  onToggleBreakdown,
  breakdownOpen = false,
  triggerRef,
  className,
}: {
  contextWindow: number | null;
  compactionWindow?: number | null;
  tokensUsed: number | null;
  onToggleBreakdown?: () => void;
  breakdownOpen?: boolean;
  triggerRef?: Ref<HTMLButtonElement>;
  className?: string;
}) {
  const preferred = useContextFillBasis();
  const [summaryOpen, setSummaryOpen] = useState(false);
  const ringElement = useRef<HTMLButtonElement | null>(null);
  // Focus handed back by a closing tray should not pop the summary straight up again.
  const quietFocus = useRef(false);
  const wasBreakdownOpen = useRef(breakdownOpen);
  useEffect(() => {
    if (wasBreakdownOpen.current && !breakdownOpen) {
      // Only a close that handed focus back to the ring arms it; an outside click does not.
      quietFocus.current = ringElement.current?.matches(":focus") ?? false;
      setSummaryOpen(false);
    }
    wasBreakdownOpen.current = breakdownOpen;
  }, [breakdownOpen]);
  const onSummaryOpenChange = useCallback((next: boolean) => {
    if (!next || !quietFocus.current) setSummaryOpen(next);
  }, []);
  const [setBoundaryTrigger, summaryBoundary] = useFlyoutBoundary<HTMLButtonElement>();
  const setTrigger = useCallback(
    (element: HTMLButtonElement | null) => {
      ringElement.current = element;
      setBoundaryTrigger(element);
      if (typeof triggerRef === "function") triggerRef(element);
      else if (triggerRef) (triggerRef as { current: HTMLButtonElement | null }).current = element;
    },
    [setBoundaryTrigger, triggerRef],
  );

  const fill = computeContextFill(tokensUsed, contextWindow, compactionWindow, preferred);
  if (fill === null || tokensUsed === null) return null;

  const toCompaction = fill.basis === "compaction";
  // Arc, %, label, and summary all encode context USED: a fresh session
  // shows an empty ring at 0% and the ring fills as context is consumed.
  const usedArc = fill.fraction * RING_CIRCUMFERENCE;
  const canToggle =
    contextWindow != null && contextWindow > 0 && compactionWindow != null && compactionWindow > 0;
  const label = toCompaction
    ? `${fill.percent}% of autocompact limit used`
    : `${fill.percent}% of context used`;
  const headlineText = toCompaction
    ? `${fill.percent}% of autocompact limit`
    : `${fill.percent}% context used`;
  const interactive = onToggleBreakdown != null;

  const toggleBasis = () => {
    if (canToggle) {
      writeContextFillBasis(preferred === "compaction" ? "model" : "compaction");
    }
  };

  const ring = (
    <button
      ref={setTrigger}
      type="button"
      data-testid="composer-context-ring"
      data-basis={fill.basis}
      className={cn(
        "flex shrink-0 items-center rounded-full bg-transparent p-0 text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:ring-offset-2 focus-visible:ring-offset-background",
        className,
      )}
      aria-label={label}
      aria-expanded={interactive ? breakdownOpen : undefined}
      aria-controls={interactive && breakdownOpen ? CONTEXT_TRAY_ID : undefined}
      onClick={
        interactive
          ? () => {
              setSummaryOpen(false);
              onToggleBreakdown();
            }
          : canToggle
            ? toggleBasis
            : undefined
      }
      onPointerEnter={() => {
        quietFocus.current = false;
      }}
      onBlur={() => {
        quietFocus.current = false;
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
  );
  const tokensLine = (
    <p className="tabular-nums text-neutral-400 leading-tight dark:text-muted-foreground">
      {formatTokenCount(tokensUsed)} / {formatTokenCount(fill.denominator)} tokens
      {toCompaction ? ` used (autocompact at ${formatTokenCount(fill.denominator)})` : ""}
    </p>
  );
  const secondaryWindow = (
    <>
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
    </>
  );

  if (!interactive) {
    return (
      <Tooltip>
        <TooltipTrigger asChild>{ring}</TooltipTrigger>
        <TooltipContent side="top" collisionBoundary={summaryBoundary} className={SUMMARY_CLASS}>
          <p className="tabular-nums text-ui leading-tight">{headlineText}</p>
          {tokensLine}
          {secondaryWindow}
          {canToggle && (
            <p className="text-neutral-400 leading-tight dark:text-muted-foreground">
              Click to measure against the {toCompaction ? "model window" : "autocompact window"}
            </p>
          )}
        </TooltipContent>
      </Tooltip>
    );
  }

  // A hover card rather than a tooltip, so the pointer can reach the headline link.
  return (
    <HoverCard
      open={summaryOpen && !breakdownOpen}
      onOpenChange={onSummaryOpenChange}
      openDelay={300}
      closeDelay={150}
    >
      <HoverCardTrigger asChild>{ring}</HoverCardTrigger>
      <HoverCardContent
        side="top"
        sideOffset={8}
        collisionBoundary={summaryBoundary}
        className={cn(
          "menu-surface inline-flex w-fit max-w-xs rounded-lg bg-popover shadow-tooltip ring-0",
          SUMMARY_CLASS,
        )}
      >
        {/* Mirrors the ring's own click, which is the keyboard path to the tray. */}
        <button
          type="button"
          tabIndex={-1}
          className="cursor-pointer rounded-sm tabular-nums text-ui leading-tight underline decoration-current/40 underline-offset-2 hover:decoration-current"
          onClick={() => {
            setSummaryOpen(false);
            onToggleBreakdown();
            // The card unmounts; keep focus on the ring so Escape still reaches the tray.
            ringElement.current?.focus();
          }}
        >
          {headlineText}
        </button>
        {tokensLine}
        {secondaryWindow}
        {canToggle && (
          <button
            type="button"
            tabIndex={-1}
            className="cursor-pointer rounded-sm text-left text-neutral-400 leading-tight underline decoration-current/40 underline-offset-2 hover:decoration-current dark:text-muted-foreground"
            onClick={toggleBasis}
          >
            Measure against the {toCompaction ? "model window" : "autocompact window"}
          </button>
        )}
      </HoverCardContent>
    </HoverCard>
  );
}
