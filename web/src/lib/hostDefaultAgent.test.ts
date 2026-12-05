import { describe, expect, it } from "vitest";
import type { AvailableAgent } from "@/hooks/useAvailableAgents";
import type { Host } from "@/hooks/useHosts";
import { findHostDefaultAgent, resolveHostDefaultAgent } from "./hostDefaultAgent";

const CLAUDE_NATIVE: AvailableAgent = {
  id: "ag_claude_native",
  name: "claude-native-ui",
  display_name: "Claude Code",
  description: null,
  harness: "claude-native",
  skills: [],
};

const CLAUDE_CLOUD: AvailableAgent = {
  id: "ag_claude_cloud",
  name: "claude-cloud",
  display_name: "Claude Cloud",
  description: null,
  harness: "acp:claude-cloud",
  acpHarness: true,
  skills: [],
};

const CODEX_NATIVE: AvailableAgent = {
  id: "ag_codex_native",
  name: "codex-native-ui",
  display_name: "Codex",
  description: null,
  harness: "codex-native",
  skills: [],
};

const AGENTS: AvailableAgent[] = [CLAUDE_NATIVE, CLAUDE_CLOUD, CODEX_NATIVE];

function makeHost(overrides: Partial<Host> = {}): Host {
  return {
    host_id: "host_1",
    name: "bridge-1",
    owner: "alice",
    status: "online",
    configured_harnesses: {
      "claude-native": true,
      "codex-native": true,
    },
    ...overrides,
  };
}

describe("findHostDefaultAgent", () => {
  it("matches by registered name, id, native key, or harness", () => {
    expect(findHostDefaultAgent("claude-cloud", AGENTS)).toBe(CLAUDE_CLOUD);
    expect(findHostDefaultAgent("ag_claude_cloud", AGENTS)).toBe(CLAUDE_CLOUD);
    expect(findHostDefaultAgent("claude", AGENTS)).toBe(CLAUDE_NATIVE);
    expect(findHostDefaultAgent("claude-native", AGENTS)).toBe(CLAUDE_NATIVE);
    expect(findHostDefaultAgent("codex", AGENTS)).toBe(CODEX_NATIVE);
    expect(findHostDefaultAgent("unknown-agent", AGENTS)).toBeNull();
  });
});

describe("resolveHostDefaultAgent", () => {
  it("returns none when the host has no default_agent", () => {
    expect(resolveHostDefaultAgent(makeHost({ default_agent: null }), AGENTS)).toEqual({
      status: "none",
    });
    expect(resolveHostDefaultAgent(makeHost({ default_agent: "  " }), AGENTS)).toEqual({
      status: "none",
    });
  });

  it("returns ready for a configured cloud agent on an online host", () => {
    const res = resolveHostDefaultAgent(makeHost({ default_agent: "claude-cloud" }), AGENTS);
    expect(res).toEqual({
      status: "ready",
      agent: CLAUDE_CLOUD,
      configuredName: "claude-cloud",
    });
  });

  it("returns unavailable with reason when the default harness is not ready on the host", () => {
    const host = makeHost({
      default_agent: "claude",
      configured_harnesses: { "claude-native": "binary-missing", "codex-native": true },
    });
    const res = resolveHostDefaultAgent(host, AGENTS);
    expect(res.status).toBe("unavailable");
    if (res.status === "unavailable") {
      expect(res.agent).toBe(CLAUDE_NATIVE);
      expect(res.reason).toBe("Harness is not installed");
    }
  });

  it("returns unavailable when the configured agent is missing after agents finish loading", () => {
    const host = makeHost({ default_agent: "missing-agent" });
    expect(resolveHostDefaultAgent(host, AGENTS, { agentsLoaded: false })).toEqual({
      status: "none",
    });
    const res = resolveHostDefaultAgent(host, AGENTS, { agentsLoaded: true });
    expect(res.status).toBe("unavailable");
    if (res.status === "unavailable") {
      expect(res.agent).toBeNull();
      expect(res.reason).toContain("missing-agent");
    }
  });
});
