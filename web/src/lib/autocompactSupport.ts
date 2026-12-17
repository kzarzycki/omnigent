import { nativeCodingAgentForHarness } from "@/lib/nativeCodingAgents";

/**
 * Harnesses whose runner handles Omnigent-driven autocompaction (`sys_compact`).
 * Mirrors `COMPACT_HARNESSES` in `omnigent/runner/session_compact.py`; any other
 * harness answers `supported: false`, so the autocompact limit does not apply.
 */
const AUTOCOMPACT_HARNESSES: ReadonlySet<string> = new Set([
  "claude-native",
  "claude-sdk",
  "codex-native",
  "opencode-native",
  "cursor-native",
  "pi-native",
  "hermes-native",
  "qwen-native",
  "devin-native",
]);

/**
 * Whether the Omnigent autocompact limit applies to a session on this harness.
 * Native aliases are canonicalized first. A missing harness (not yet known)
 * keeps the limit so the meter does not flicker while the session loads.
 */
export function harnessSupportsAutocompact(harness: string | null | undefined): boolean {
  if (!harness) return true;
  const canonical = nativeCodingAgentForHarness(harness)?.harness ?? harness;
  return AUTOCOMPACT_HARNESSES.has(canonical);
}
