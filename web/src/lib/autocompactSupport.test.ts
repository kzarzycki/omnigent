import { describe, expect, it } from "vitest";

import { harnessSupportsAutocompact } from "./autocompactSupport";

describe("harnessSupportsAutocompact", () => {
  it.each([
    "antigravity-native",
    "agy-native",
    "native-agy",
    "native-antigravity",
    "kiro-native",
    "goose-native",
    "kimi-native",
    "acp",
    "acp:kilocode",
  ])("is false for %s", (harness) => {
    expect(harnessSupportsAutocompact(harness)).toBe(false);
  });

  it.each([
    "claude-native",
    "claude-sdk",
    "codex-native",
    "opencode-native",
    "cursor-native",
    "pi-native",
    "hermes-native",
    "qwen-native",
    "devin-native",
    "native-pi",
  ])("is true for %s", (harness) => {
    expect(harnessSupportsAutocompact(harness)).toBe(true);
  });

  it("keeps the limit while the harness is not yet known", () => {
    expect(harnessSupportsAutocompact(null)).toBe(true);
    expect(harnessSupportsAutocompact(undefined)).toBe(true);
  });
});
