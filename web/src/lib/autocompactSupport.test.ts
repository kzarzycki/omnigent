import { describe, expect, it } from "vitest";

import { harnessSupportsAutocompact } from "./autocompactSupport";

describe("harnessSupportsAutocompact", () => {
  it("is false for antigravity-native", () => {
    expect(harnessSupportsAutocompact("antigravity-native")).toBe(false);
  });
  it("is true for claude-native, unknown and missing harnesses", () => {
    expect(harnessSupportsAutocompact("claude-native")).toBe(true);
    expect(harnessSupportsAutocompact(null)).toBe(true);
    expect(harnessSupportsAutocompact(undefined)).toBe(true);
  });
});
