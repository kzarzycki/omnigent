/**
 * Harnesses whose terminal has no Omnigent-driven autocompaction (`sys_compact`
 * answers `supported: false`), so the autocompact limit does not apply to them.
 * Their context meter shows the model window directly.
 */
const NO_AUTOCOMPACT_HARNESSES: ReadonlySet<string> = new Set(["antigravity-native", "agy-native"]);

/** Whether the Omnigent autocompact limit applies to a session on this harness. */
export function harnessSupportsAutocompact(harness: string | null | undefined): boolean {
  return !harness || !NO_AUTOCOMPACT_HARNESSES.has(harness);
}
