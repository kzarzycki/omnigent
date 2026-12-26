import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { writeContextFillBasis } from "@/lib/contextFillBasisPreference";
import {
  ComposerContextRing,
  computeContextFill,
  contextUsedPercent,
} from "./ComposerContextRing";

function renderRing(contextWindow: number | null, tokensUsed: number | null) {
  return render(
    <TooltipProvider>
      <ComposerContextRing contextWindow={contextWindow} tokensUsed={tokensUsed} />
    </TooltipProvider>,
  );
}

afterEach(() => {
  cleanup();
  window.localStorage.clear();
});

function renderCompactionRing(
  contextWindow: number | null,
  compactionWindow: number | null,
  tokensUsed: number | null,
) {
  return render(
    <TooltipProvider>
      <ComposerContextRing
        contextWindow={contextWindow}
        compactionWindow={compactionWindow}
        tokensUsed={tokensUsed}
      />
    </TooltipProvider>,
  );
}

describe("ComposerContextRing", () => {
  it("renders nothing when the context window is unknown or zero", () => {
    expect(renderRing(null, 100).container).toBeEmptyDOMElement();
    expect(renderRing(0, 100).container).toBeEmptyDOMElement();
  });

  it("renders nothing when tokensUsed is unknown", () => {
    expect(renderRing(1000, null).container).toBeEmptyDOMElement();
  });

  it("keeps usage text out of the bar while preserving an accessible percentage", () => {
    renderRing(1000, 123);
    expect(screen.getByTestId("composer-context-ring")).not.toHaveTextContent("12%");
    expect(screen.getByTestId("composer-context-ring")).toHaveClass("shrink-0");
    expect(screen.getByTestId("composer-context-ring")).not.toHaveClass("gap-1");
    expect(screen.getByLabelText("12% of context used")).toBeInTheDocument();
  });

  it("shows the actual context usage in the tooltip", async () => {
    const user = userEvent.setup();
    renderRing(1000, 123);
    await user.tab();
    expect(screen.getByTestId("composer-context-ring")).toHaveFocus();
    expect(await screen.findByText("12% context used")).toBeInTheDocument();
    expect(screen.getByText("123 / 1K tokens")).toHaveClass(
      "text-neutral-400",
      "dark:text-muted-foreground",
    );
  });

  it("fits the SVG to the painted ring so its padding does not widen the label gap", () => {
    renderRing(1000, 490);
    const svg = screen.getByTestId("composer-context-ring").querySelector("svg");
    expect(svg).toHaveAttribute("viewBox", "1.5 1.5 13 13");
    expect(svg).toHaveAttribute("width", "13");
    expect(svg).toHaveAttribute("height", "13");
  });

  it("clamps over-full usage to 100%", () => {
    renderRing(1000, 4000);
    expect(screen.getByLabelText("100% of context used")).toBeInTheDocument();
    expect(screen.getByTestId("composer-context-ring")).not.toHaveTextContent("100%");
  });

  it("stays grayscale — never warning/destructive — even at high usage", () => {
    // WHY: the bar is ambient status, not an alarm (#7024). A near-full
    // context must not paint the old warning/destructive colors.
    renderRing(1000, 950);
    const ring = screen.getByTestId("composer-context-ring");
    expect(ring).toHaveClass("text-muted-foreground");
    expect(ring.className).not.toMatch(/text-(warning|destructive)/);
  });

  describe("autocompaction window", () => {
    it("words the tooltip as used of the autocompact limit, never a countdown", async () => {
      const user = userEvent.setup();
      renderCompactionRing(300_000, 300_000, 4_700);
      await user.tab();
      expect(await screen.findByText("2% of autocompact limit")).toBeInTheDocument();
      expect(screen.getByText("4.7K / 300K tokens used (autocompact at 300K)")).toBeInTheDocument();
      expect(screen.queryByText(/to autocompact/)).not.toBeInTheDocument();
    });

    it("shows the model window directly when no compaction window is given", async () => {
      const user = userEvent.setup();
      renderCompactionRing(1_000_000, null, 20_000);
      await user.tab();
      expect(await screen.findByText("2% context used")).toBeInTheDocument();
      expect(screen.queryByText(/autocompact/i)).not.toBeInTheDocument();
      expect(screen.queryByText(/Click to measure/)).not.toBeInTheDocument();
    });

    it("measures against the compaction window by default, for any harness", () => {
      // Claude 1M window compacting at 800K: 400K used is 50% of the way, 40% of the model.
      renderCompactionRing(1_000_000, 800_000, 400_000);
      expect(screen.getByLabelText("50% of autocompact limit used")).toBeInTheDocument();
      expect(screen.getByTestId("composer-context-ring")).toHaveAttribute(
        "data-basis",
        "compaction",
      );
    });

    it("shows both denominators in the tooltip", async () => {
      const user = userEvent.setup();
      renderCompactionRing(1_000_000, 800_000, 400_000);
      await user.tab();
      expect(await screen.findByText("50% of autocompact limit")).toBeInTheDocument();
      expect(screen.getByText("400K / 800K tokens used (autocompact at 800K)")).toBeInTheDocument();
      expect(screen.getByTestId("composer-context-ring-secondary-window")).toHaveTextContent(
        "Model window: 1M tokens (40% used)",
      );
    });

    it("names the compaction window in the tooltip once toggled to the model window", async () => {
      const user = userEvent.setup();
      writeContextFillBasis("model");
      renderCompactionRing(1_000_000, 800_000, 400_000);
      await user.tab();
      expect(await screen.findByText("40% context used")).toBeInTheDocument();
      expect(screen.getByText("400K / 1M tokens")).toBeInTheDocument();
      expect(screen.getByTestId("composer-context-ring-secondary-window")).toHaveTextContent(
        "Autocompact window: 800K tokens (50% used)",
      );
    });

    it("does not offer a toggle for a zero compaction window", async () => {
      const user = userEvent.setup();
      renderCompactionRing(1000, 0, 500);
      await user.tab();
      expect(await screen.findByText("50% context used")).toBeInTheDocument();
      expect(screen.queryByText(/Click to measure/)).not.toBeInTheDocument();
    });

    it("falls back to the model window when no compaction window is reported", () => {
      renderCompactionRing(1000, null, 500);
      expect(screen.getByLabelText("50% of context used")).toBeInTheDocument();
      expect(screen.getByTestId("composer-context-ring")).toHaveAttribute("data-basis", "model");
    });

    it("renders from the compaction window alone when the model window is unknown", () => {
      renderCompactionRing(null, 800, 400);
      expect(screen.getByLabelText("50% of autocompact limit used")).toBeInTheDocument();
    });

    it("honours a persisted switch to the model window", () => {
      writeContextFillBasis("model");
      renderCompactionRing(1_000_000, 800_000, 400_000);
      expect(screen.getByLabelText("40% of context used")).toBeInTheDocument();
    });

    it("switches basis when the ring is clicked", async () => {
      const user = userEvent.setup();
      renderCompactionRing(1_000_000, 800_000, 400_000);
      await user.click(screen.getByTestId("composer-context-ring"));
      expect(screen.getByLabelText("40% of context used")).toBeInTheDocument();
      await user.click(screen.getByTestId("composer-context-ring"));
      expect(screen.getByLabelText("50% of autocompact limit used")).toBeInTheDocument();
    });

    it("clamps usage past the compaction window to 100% while the model window stays honest", async () => {
      const user = userEvent.setup();
      renderCompactionRing(1_000_000, 800_000, 900_000);
      expect(screen.getByLabelText("100% of autocompact limit used")).toBeInTheDocument();
      await user.tab();
      expect(screen.getByTestId("composer-context-ring-secondary-window")).toHaveTextContent(
        "(90% used)",
      );
    });
  });
});

describe("computeContextFill", () => {
  it.each([
    ["claude", 1_000_000, 800_000, 200_000, 25, 20],
    ["codex", 400_000, 320_000, 160_000, 50, 40],
    ["gemini", 1_000_000, 800_000, 80_000, 10, 8],
  ])("%s: percent of compaction window vs model window", (_n, win, comp, used, pct, modelPct) => {
    const fill = computeContextFill(used, win, comp, "compaction");
    expect(fill).toMatchObject({ denominator: comp, percent: pct, modelPercent: modelPct });
    expect(computeContextFill(used, win, comp, "model")).toMatchObject({
      denominator: win,
      percent: modelPct,
      basis: "model",
    });
  });

  it("returns null with no tokens or no usable window", () => {
    expect(computeContextFill(null, 1000, 800, "compaction")).toBeNull();
    expect(computeContextFill(10, null, null, "compaction")).toBeNull();
    expect(computeContextFill(10, 0, 0, "compaction")).toBeNull();
  });

  it("never goes negative or past 100%", () => {
    expect(computeContextFill(-5, 1000, 800, "compaction")).toMatchObject({
      fraction: 0,
      percent: 0,
      modelPercent: 0,
      compactionPercent: 0,
    });
    expect(computeContextFill(5000, 1000, 800, "compaction")?.fraction).toBe(1);
  });
});

describe("contextUsedPercent", () => {
  it("rounds usage to a whole percent and clamps it at 100", () => {
    expect(contextUsedPercent(1000, 123)).toBe(12);
    expect(contextUsedPercent(1000, 4000)).toBe(100);
  });

  it("returns null when either figure is unknown or the window is not positive", () => {
    expect(contextUsedPercent(null, 100)).toBeNull();
    expect(contextUsedPercent(0, 100)).toBeNull();
    expect(contextUsedPercent(1000, null)).toBeNull();
  });
});
