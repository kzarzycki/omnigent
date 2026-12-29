import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { GrantsPage } from "./GrantsPage";
import type { ApprovalAuditEvent, ApprovalGrant } from "@/lib/approvalsApi";

const mockHostFetch = vi.fn();
vi.mock("@/lib/host", () => ({
  hostFetch: (...args: unknown[]) => mockHostFetch(...args),
}));

const GRANTS: ApprovalGrant[] = [
  {
    id: "grant_1",
    user_id: "alice",
    action_kind: "mcp_tool",
    target_pattern: "tracker__read_ticket",
    scope_type: "host",
    scope_value: "host_alpha",
    duration_kind: "1h",
    passkey_id: "pk_1",
    request_id: "apr_1",
    signed_token: "eyJ.sig.1",
    created_at: 1700000000,
    expires_at: 1700003600,
    revoked_at: null,
    last_used_at: 1700000100,
    use_count: 2,
  },
  {
    id: "grant_2",
    user_id: "alice",
    action_kind: "sudo",
    target_pattern: "/usr/bin/systemctl status nginx",
    scope_type: "host",
    scope_value: "host_alpha",
    duration_kind: "until_revoked",
    passkey_id: "pk_1",
    request_id: "apr_2",
    signed_token: "eyJ.sig.2",
    created_at: 1700000200,
    expires_at: null,
    revoked_at: null,
    last_used_at: null,
    use_count: 0,
    exec_constraints: {
      hid: "host_alpha",
      argv: ["/usr/bin/systemctl", "status", "nginx"],
      cwd: "/srv/app",
      ruid: 0,
      rgid: 0,
    },
  },
  {
    id: "grant_3",
    user_id: "alice",
    action_kind: "sudo",
    target_pattern: "template:docker-ps@1",
    template: { label: "docker ps", description: "List containers; from any directory" },
    scope_type: "host",
    scope_value: "host_alpha",
    duration_kind: "until_revoked",
    passkey_id: "pk_1",
    request_id: "apr_3",
    signed_token: "eyJ.sig.3",
    created_at: 1700000300,
    expires_at: null,
    revoked_at: null,
    last_used_at: null,
    use_count: 0,
    exec_constraints: { hid: "host_alpha", ruid: 0, rgid: 0 },
  },
];

const AUDIT_EVENTS: ApprovalAuditEvent[] = [
  {
    id: "evt_1",
    event_type: "approved",
    request_id: "apr_1",
    grant_id: "grant_1",
    action_kind: "mcp_tool",
    target: "tracker__read_ticket",
    session_id: "conv_1",
    host_id: "host_alpha",
    harness: "claude",
    detail: null,
    created_at: 1700000000,
  },
];

describe("GrantsPage", () => {
  beforeEach(() => {
    mockHostFetch.mockReset();
  });

  afterEach(() => {
    cleanup();
  });

  it("lists live grants (including sudo cwd) and revokes one", async () => {
    mockHostFetch.mockImplementation((url: string, init?: RequestInit) => {
      if (url === "/v1/approvals/grants" && (!init || init.method === undefined)) {
        return Promise.resolve(
          new Response(JSON.stringify({ data: GRANTS }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        );
      }
      if (url.startsWith("/v1/approvals/audit")) {
        return Promise.resolve(
          new Response(JSON.stringify({ data: AUDIT_EVENTS }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        );
      }
      if (url === "/v1/approvals/grants/grant_1" && init?.method === "DELETE") {
        return Promise.resolve(
          new Response(JSON.stringify({ grant: { ...GRANTS[0], revoked_at: 1700000500 } }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        );
      }
      return Promise.reject(new Error(`Unexpected fetch: ${url}`));
    });

    render(
      <MemoryRouter>
        <GrantsPage />
      </MemoryRouter>,
    );

    const row1 = await screen.findByTestId("grant-row-grant_1");
    expect(within(row1).getByText("tracker__read_ticket")).toBeTruthy();
    expect(within(row1).getByText(/Host: host_alpha/)).toBeTruthy();

    const row2 = screen.getByTestId("grant-row-grant_2");
    expect(within(row2).getByText("/usr/bin/systemctl status nginx")).toBeTruthy();
    expect(within(row2).getByText("/srv/app")).toBeTruthy();
    expect(within(row2).getByText(/Until revoked/)).toBeTruthy();

    // A template grant reads as the command it covers, with what that allows.
    const row3 = screen.getByTestId("grant-row-grant_3");
    expect(within(row3).getByText("docker ps")).toBeTruthy();
    expect(within(row3).getByText("List containers; from any directory")).toBeTruthy();
    expect(within(row3).queryByText(/cwd:/)).toBeNull();

    fireEvent.click(within(row1).getByRole("button", { name: /^revoke$/i }));

    await waitFor(() => {
      expect(screen.queryByTestId("grant-row-grant_1")).toBeNull();
    });
    expect(screen.getByTestId("grant-row-grant_2")).toBeTruthy();
    expect(mockHostFetch).toHaveBeenCalledWith(
      "/v1/approvals/grants/grant_1",
      expect.objectContaining({ method: "DELETE" }),
    );
  });
});
