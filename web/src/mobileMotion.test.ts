/// <reference types="node" />
// A phone shows these for as long as an agent works, so they must not repaint every frame.
import { readFileSync } from "node:fs";
import { render, screen } from "@testing-library/react";
import { createElement } from "react";
import { describe, expect, it } from "vitest";

import { Shimmer } from "@/components/ai-elements/shimmer";

// Relative to the vitest root (web/), as index.css.test reads it.
const indexCss = readFileSync("src/index.css", "utf8");

/** The top-level rule for `selector`, its nested blocks included. */
function rule(selector: string): string {
  const start = indexCss.indexOf(`\n${selector} {\n`);
  expect(start).toBeGreaterThan(-1);
  return indexCss.slice(start, indexCss.indexOf("\n}\n", start));
}

describe("working indicators in the mobile layout", () => {
  it.each([".text-shimmer", ".otto-working .otto-eye"])("%s stands still", (selector) => {
    const [desktop, mobile, ...rest] = rule(selector).split("@variant max-md {");
    expect(desktop).toMatch(/animation: [\w-]+ .*infinite;/);
    expect(mobile).toMatch(/^\s*animation: none;\s*\}/);
    expect(rest).toEqual([]);
  });

  it("keeps the still label readable in every theme, on its base color", () => {
    render(createElement(Shimmer, null, "Working…"));
    const label = screen.getByText("Working…");
    // The sweep is a transparent band over a solid layer in the theme's own text color, and
    // rests past the text's edge, where the last keyframe also leaves it.
    expect(label.style.backgroundImage).toContain("var(--color-muted-foreground)");
    expect(indexCss).toMatch(
      /@keyframes shimmer-sweep \{[^}]*\}\s*to \{\s*background-position: 0% center;/,
    );
    expect(label.className).not.toMatch(/bg-position|bg-(left|right|center)/);
  });
});
