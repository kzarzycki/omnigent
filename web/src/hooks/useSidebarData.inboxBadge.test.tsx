// The sidebar Inbox badge number in each mode, with every source it can count non-zero.
// This pins `approvals_only` to pending questions and approval cards alone, so an
// upstream sync that rewrites the sum cannot quietly bring comments, automations or
// suggestions back into it.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import { sessionRowsPage } from "@/lib/sidebarData";
import type { Conversation } from "./useConversations";
import { SidebarDataProvider, useSidebarData } from "./useSidebarData";

vi.mock("./useViewerId", () => ({ useViewerId: () => "alice" }));
vi.mock("./useSessionUpdatesConnected", () => ({ useSessionUpdatesConnected: () => true }));
vi.mock("./useCommentInbox", () => ({
  useCommentInbox: () => ({ items: [{}, {}, {}], isLoading: false, failedCount: 0 }),
}));
vi.mock("./useAutomationInbox", () => ({
  useAutomationInbox: () => ({ items: [{}, {}], hasNextPage: true }),
}));
vi.mock("./useProactiveInbox", () => ({
  useProactiveInbox: () => ({ unreadCount: 4, unreadCountCapped: true }),
}));
vi.mock("./useHardApprovals", () => ({ useHardApprovals: () => ({ data: [{ id: "apr_1" }] }) }));

const fetchMock = vi.fn();
let client: QueryClient;

const row = (id: string): Conversation => ({
  id,
  permission_level: 4,
  object: "conversation",
  title: id,
  labels: {},
  created_at: 1,
  updated_at: 1,
  pending_elicitations_count: 1,
});

// Two session questions + one approval card = 3 waiting on a decision; with 3 comments,
// 2 automation runs and 4 suggestions on top, everything unread is 12.
const APPROVALS_ONLY = 3;
const ALL_UNREAD = 12;

function mockServer(stored: unknown) {
  fetchMock.mockImplementation((url: string) => {
    if (String(url).includes("/v1/settings/inbox-badge")) {
      return Promise.resolve(
        stored === "fail"
          ? { ok: false, status: 500, json: async () => ({}) }
          : { ok: true, json: async () => ({ mode: stored }) },
      );
    }
    const shared = new URL(url, "http://localhost").searchParams.get("visibility") === "shared";
    return Promise.resolve({
      ok: true,
      json: async () => sessionRowsPage(shared ? [] : [row("a"), row("b")]),
    });
  });
}

function renderBadge(info: Partial<ServerInfo>) {
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, ...info }}>
        <SidebarDataProvider>{children}</SidebarDataProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
  return renderHook(useSidebarData, { wrapper });
}

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  client.clear();
  vi.unstubAllGlobals();
});

it("counts everything unread when the server sets no default, as upstream does", async () => {
  mockServer(null);
  const { result } = renderBadge({});

  await waitFor(() => expect(result.current.pendingApprovalCount).toBe(APPROVALS_ONLY));
  expect(result.current.inboxBadgeMode).toBe("all");
  expect(result.current.inboxCount).toBe(ALL_UNREAD);
});

it("counts only questions and approvals when the setup default is approvals_only", async () => {
  mockServer(null);
  const { result } = renderBadge({ inbox_badge_default: "approvals_only" });

  await waitFor(() => expect(result.current.pendingApprovalCount).toBe(APPROVALS_ONLY));
  expect(result.current.inboxBadgeMode).toBe("approvals_only");
  expect(result.current.inboxCount).toBe(APPROVALS_ONLY);
});

it("is zero in approvals_only mode when nothing waits on a decision", async () => {
  fetchMock.mockImplementation((url: string) =>
    Promise.resolve({
      ok: true,
      json: async () =>
        sessionRowsPage(
          String(url).includes("visibility=shared")
            ? []
            : [{ ...row("a"), pending_elicitations_count: 0 }],
        ),
    }),
  );
  const { result } = renderBadge({ inbox_badge_default: "approvals_only" });

  await waitFor(() => expect(result.current.loadedRows.length).toBe(1));
  expect(result.current.pendingApprovalCount).toBe(1); // the approval card
  expect(result.current.inboxCount).toBe(1);
});

it("lets a user's stored all override an approvals_only setup default", async () => {
  mockServer("all");
  const { result } = renderBadge({
    inbox_badge_setting: true,
    inbox_badge_default: "approvals_only",
  });

  await waitFor(() => expect(result.current.inboxCount).toBe(ALL_UNREAD));
  expect(result.current.inboxBadgeMode).toBe("all");
});

it("lets a user's stored approvals_only override an all default", async () => {
  mockServer("approvals_only");
  const { result } = renderBadge({ inbox_badge_setting: true, inbox_badge_default: "all" });

  await waitFor(() => expect(result.current.inboxCount).toBe(APPROVALS_ONLY));
  expect(result.current.inboxBadgeMode).toBe("approvals_only");
});

it("stays on the setup default when the setting call fails", async () => {
  mockServer("fail");
  const { result } = renderBadge({
    inbox_badge_setting: true,
    inbox_badge_default: "approvals_only",
  });

  await waitFor(() => expect(result.current.pendingApprovalCount).toBe(APPROVALS_ONLY));
  expect(result.current.inboxCount).toBe(APPROVALS_ONLY);
});
