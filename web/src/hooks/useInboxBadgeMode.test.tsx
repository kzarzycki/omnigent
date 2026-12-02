import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import { useInboxBadgeMode } from "./useInboxBadgeMode";

vi.mock("./useViewerId", () => ({ useViewerId: () => "alice" }));

const fetchMock = vi.fn();
let client: QueryClient;

function renderMode(info: Partial<ServerInfo>) {
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, ...info }}>
        {children}
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
  return renderHook(useInboxBadgeMode, { wrapper });
}

function answerWith(body: unknown, ok = true) {
  fetchMock.mockResolvedValue({ ok, status: ok ? 200 : 500, json: async () => body });
}

const badgeCalls = () =>
  fetchMock.mock.calls.filter(([url]) => String(url).includes("/v1/settings/inbox-badge"));

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  client.clear();
  vi.unstubAllGlobals();
});

describe("useInboxBadgeMode", () => {
  it("is all, upstream's behavior, when the server offers nothing", () => {
    const { result } = renderMode({});

    expect(result.current).toBe("all");
    expect(badgeCalls()).toHaveLength(0);
  });

  it("uses the server default without asking when the setting is not offered", () => {
    const { result } = renderMode({ inbox_badge_default: "approvals_only" });

    expect(result.current).toBe("approvals_only");
    expect(badgeCalls()).toHaveLength(0);
  });

  it("starts on the server default, with no flash, while the user's choice loads", () => {
    fetchMock.mockReturnValue(
      new Promise(() => {
        /* never settles */
      }),
    );
    const { result } = renderMode({
      inbox_badge_setting: true,
      inbox_badge_default: "approvals_only",
    });

    expect(result.current).toBe("approvals_only");
  });

  it("lets the user's choice beat the server default", async () => {
    answerWith({ mode: "all", default: "approvals_only", effective: "all" });
    const { result } = renderMode({
      inbox_badge_setting: true,
      inbox_badge_default: "approvals_only",
    });

    await waitFor(() => expect(result.current).toBe("all"));
  });

  it("follows the server default when the user has not chosen", async () => {
    answerWith({ mode: null, default: "approvals_only", effective: "approvals_only" });
    const { result } = renderMode({
      inbox_badge_setting: true,
      inbox_badge_default: "approvals_only",
    });

    await waitFor(() => expect(badgeCalls()).toHaveLength(1));
    expect(result.current).toBe("approvals_only");
  });

  it("stays on the default when the setting call fails", async () => {
    answerWith({}, false);
    const { result } = renderMode({
      inbox_badge_setting: true,
      inbox_badge_default: "approvals_only",
    });

    await waitFor(() => expect(badgeCalls()).toHaveLength(1));
    expect(result.current).toBe("approvals_only");
  });

  it("treats an unknown stored value as no choice", async () => {
    answerWith({ mode: "questions", default: "all", effective: "all" });
    const { result } = renderMode({ inbox_badge_setting: true, inbox_badge_default: "all" });

    await waitFor(() => expect(badgeCalls()).toHaveLength(1));
    expect(result.current).toBe("all");
  });
});
