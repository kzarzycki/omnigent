import type { AvailableAgent } from "@/hooks/useAvailableAgents";
import type { Host } from "@/hooks/useHosts";
import { harnessReadinessOnHost } from "@/lib/harnessSetup";
import { NATIVE_CODING_AGENTS, nativeCodingAgentForAvailableAgent } from "@/lib/nativeCodingAgents";

export type HostDefaultAgentResolution =
  | { status: "none" }
  | { status: "ready"; agent: AvailableAgent; configuredName: string }
  | {
      status: "unavailable";
      configuredName: string;
      agent: AvailableAgent | null;
      reason: string;
    };

/**
 * Match a host's configured `default_agent` (e.g. `"claude-cloud"`, `"claude"`,
 * `"claude-native"`, or an agent id) against the pickable agent list.
 */
export function findHostDefaultAgent(
  configuredName: string,
  agents: readonly AvailableAgent[],
): AvailableAgent | null {
  const trimmed = configuredName.trim();
  if (!trimmed) return null;

  const byId = agents.find((agent) => agent.id === trimmed);
  if (byId) return byId;

  const byName = agents.find((agent) => agent.name === trimmed);
  if (byName) return byName;

  const native = NATIVE_CODING_AGENTS.find(
    (entry) => entry.key === trimmed || entry.harness === trimmed || entry.agentName === trimmed,
  );
  if (native) {
    const byNative = agents.find(
      (agent) => agent.name === native.agentName || agent.harness === native.harness,
    );
    if (byNative) return byNative;
  }

  return agents.find((agent) => agent.harness === trimmed) ?? null;
}

/**
 * Resolve a host's optional `default_agent` against the available agents and
 * the host's reported harness readiness.
 */
export function resolveHostDefaultAgent(
  host: Host | undefined | null,
  agents: readonly AvailableAgent[],
  options?: { agentsLoaded?: boolean },
): HostDefaultAgentResolution {
  const configuredName = host?.default_agent?.trim() ?? "";
  if (!configuredName) return { status: "none" };

  const matched = findHostDefaultAgent(configuredName, agents);
  if (!matched) {
    if (options?.agentsLoaded === false) return { status: "none" };
    return {
      status: "unavailable",
      configuredName,
      agent: null,
      reason: `Agent “${configuredName}” is not available`,
    };
  }

  const harness = nativeCodingAgentForAvailableAgent(matched)?.harness ?? matched.harness;
  if (harness) {
    const readiness = harnessReadinessOnHost(harness, host);
    if (!readiness.selectable) {
      return {
        status: "unavailable",
        configuredName,
        agent: matched,
        reason: readiness.explanation?.label ?? "Not ready on this host",
      };
    }
  }

  return { status: "ready", agent: matched, configuredName };
}
