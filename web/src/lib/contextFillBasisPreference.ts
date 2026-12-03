// Persisted, per-device choice of what the composer context ring measures
// against: the autocompaction window (default — how close the session is to
// being compacted) or the model's full context window.

import { createStoredChoicePreference } from "./storedChoicePreference";

export type ContextFillBasis = "compaction" | "model";

const preference = createStoredChoicePreference<ContextFillBasis>(
  "omnigent:context-fill-basis",
  ["compaction", "model"],
  "compaction",
);

/** Read the persisted basis; the default (compaction) when unset or malformed. */
export function readContextFillBasis(): ContextFillBasis {
  return preference.read();
}

/** Persist the basis and notify mounted readers. */
export function writeContextFillBasis(value: ContextFillBasis): void {
  preference.write(value);
}

/** Live basis, including changes from another window. */
export function useContextFillBasis(): ContextFillBasis {
  return preference.use();
}
