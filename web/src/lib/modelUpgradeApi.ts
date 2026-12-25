// Typed client for a newer-model offer in the Inbox
// (`omnigent/server/routes/model_upgrades.py`).

import { authenticatedFetch } from "./identity";
import { apiErrorFromResponse } from "./sessionsApi";

export type ModelUpgradeDecision = "upgrade" | "keep";

/** The offer, as the server posts it in an Inbox item's `model_upgrade` media block. */
export interface ModelUpgradeCardData {
  family: string;
  /** The offered version for people, e.g. `"Opus 5.1"`. */
  label: string;
}

export interface ModelUpgradeResult {
  decision: ModelUpgradeDecision;
  defaults_updated: boolean;
  sessions_updated: number;
}

/** Record the viewer's answer to the offer in Inbox item `itemId`. */
export async function answerModelUpgrade(
  itemId: string,
  decision: ModelUpgradeDecision,
): Promise<ModelUpgradeResult> {
  const res = await authenticatedFetch(`/v1/model-upgrades/${encodeURIComponent(itemId)}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ decision }),
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as ModelUpgradeResult;
}

/** One sentence saying what an answer changed. */
export function describeUpgradeResult(
  card: ModelUpgradeCardData,
  result: ModelUpgradeResult,
): string {
  if (result.decision === "keep") return `Keeping your current version of ${card.family}.`;
  const count = result.sessions_updated;
  const moved = [
    ...(result.defaults_updated ? ["new sessions"] : []),
    ...(count > 0 ? [`${count} open session${count === 1 ? "" : "s"}`] : []),
  ];
  if (moved.length === 0) return `Everything already uses ${card.label}.`;
  return `Moving ${moved.join(" and ")} to ${card.label}.`;
}
