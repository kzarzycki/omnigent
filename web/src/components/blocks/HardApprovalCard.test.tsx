import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { HardApprovalCard } from "./HardApprovalCard";
import type * as ApprovalsApi from "@/lib/approvalsApi";
import type { PendingHardApproval } from "@/lib/approvalsApi";

const mockHostFetch = vi.fn();
vi.mock("@/lib/host", () => ({
  hostFetch: (...args: unknown[]) => mockHostFetch(...args),
}));
const mockGoToSignIn = vi.hoisted(() => vi.fn());
vi.mock("@/lib/approvalsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof ApprovalsApi>()),
  goToSignIn: mockGoToSignIn,
}));

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const SAMPLE_REQUEST: PendingHardApproval = {
  id: "apr_test123",
  action_kind: "mcp_tool",
  target: "tracker__delete_ticket",
  session_id: "conv_session1",
  host_id: "host_alpha",
  harness: "claude",
  reason: "Deleting a ticket requires passkey confirmation",
  arguments_preview: '{"ticket_id": 42}',
  created_at: 1700000000,
  expires_at: 1700000300,
  available_durations: ["once", "1h", "until_revoked"],
  available_scopes: ["session", "host", "everywhere"],
  default_duration: "once",
  default_scope: "session",
  allow_wildcard_lasting: true,
};

function makeBuffer(text: string): ArrayBuffer {
  const bytes = new Uint8Array(text.length);
  for (let i = 0; i < text.length; i += 1) bytes[i] = text.charCodeAt(i);
  return bytes.buffer;
}

describe("HardApprovalCard", () => {
  const mockCredentialsGet = vi.fn();
  const mockCredentialsCreate = vi.fn();

  beforeEach(() => {
    mockHostFetch.mockReset();
    mockCredentialsGet.mockReset();
    mockCredentialsCreate.mockReset();
    Object.defineProperty(navigator, "credentials", {
      configurable: true,
      value: {
        get: mockCredentialsGet,
        create: mockCredentialsCreate,
      },
    });
  });

  afterEach(() => {
    cleanup();
  });

  it("shows the host's friendly name with the raw id as a tooltip", () => {
    render(
      <MemoryRouter>
        <HardApprovalCard
          request={{
            ...SAMPLE_REQUEST,
            host_id: "4673a77ef6ad4a169d5e86c10bafc5ee",
            host_name: "dev-box",
          }}
        />
      </MemoryRouter>,
    );
    const host = screen.getByTestId("hard-approval-host");
    expect(host.textContent).toBe("Host: dev-box");
    expect(host.getAttribute("title")).toBe("4673a77ef6ad4a169d5e86c10bafc5ee");
    expect(screen.queryByText("4673a77ef6ad4a169d5e86c10bafc5ee")).toBeNull();
  });

  it("falls back to the raw host id when the host has no known name", () => {
    render(
      <MemoryRouter>
        <HardApprovalCard request={{ ...SAMPLE_REQUEST, host_name: null }} />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("hard-approval-host").textContent).toBe("Host: host_alpha");
  });

  it("renders request details, defaults to Once / This session, and invokes browser passkey prompt on Approve", async () => {
    const onResolved = vi.fn();
    mockHostFetch
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            challenge_id: "ach_123",
            options: {
              challenge: "Y2hhbGxlbmdl",
              rpId: "omnigent.example.test",
              allowCredentials: [{ id: "Y3JlZDE", type: "public-key" }],
              userVerification: "required",
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            request_id: "apr_test123",
            status: "approved",
            grant: { id: "grant_1" },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      );

    mockCredentialsGet.mockResolvedValueOnce({
      id: "Y3JlZDE",
      rawId: makeBuffer("cred1"),
      type: "public-key",
      response: {
        clientDataJSON: makeBuffer('{"type":"webauthn.get"}'),
        authenticatorData: makeBuffer("authdata"),
        signature: makeBuffer("sig"),
      },
    });

    render(
      <MemoryRouter>
        <HardApprovalCard request={SAMPLE_REQUEST} onResolved={onResolved} />
      </MemoryRouter>,
    );

    expect(screen.getByText("tracker__delete_ticket")).toBeTruthy();
    expect(screen.getByText("Deleting a ticket requires passkey confirmation")).toBeTruthy();
    expect(screen.getByText("conv_session1")).toBeTruthy();
    expect(screen.getByText("host_alpha")).toBeTruthy();

    // Defaults: Once + This session.
    expect(screen.getByRole("radio", { name: "Once" }).getAttribute("aria-checked")).toBe("true");
    expect(screen.getByRole("radio", { name: "This session" }).getAttribute("aria-checked")).toBe(
      "true",
    );

    // Switch to 1 hour + This host before approving.
    fireEvent.click(screen.getByRole("radio", { name: "1 hour" }));
    fireEvent.click(screen.getByRole("radio", { name: "This host" }));
    fireEvent.click(screen.getByRole("button", { name: /approve with passkey/i }));

    await waitFor(() => {
      expect(mockCredentialsGet).toHaveBeenCalledTimes(1);
    });
    await waitFor(() => {
      expect(onResolved).toHaveBeenCalledWith("apr_test123", "approved");
    });

    // Verify challenge and approve endpoints received chosen duration/scope.
    const [challengeUrl, challengeInit] = mockHostFetch.mock.calls[0] as [string, RequestInit];
    expect(challengeUrl).toBe("/v1/approvals/requests/apr_test123/challenge");
    expect(JSON.parse(challengeInit.body as string)).toEqual({
      duration: "1h",
      scope: "host",
    });

    const [approveUrl, approveInit] = mockHostFetch.mock.calls[1] as [string, RequestInit];
    expect(approveUrl).toBe("/v1/approvals/requests/apr_test123/approve");
    const approveBody = JSON.parse(approveInit.body as string);
    expect(approveBody.challenge_id).toBe("ach_123");
    expect(approveBody.duration).toBe("1h");
    expect(approveBody.scope).toBe("host");
    expect(approveBody.credential.id).toBe("Y3JlZDE");
  });

  it("denies without calling the browser passkey prompt", async () => {
    const onResolved = vi.fn();
    mockHostFetch.mockResolvedValueOnce(
      new Response(JSON.stringify({ request_id: "apr_test123", status: "denied" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );

    render(
      <MemoryRouter>
        <HardApprovalCard request={SAMPLE_REQUEST} onResolved={onResolved} />
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole("button", { name: /deny/i }));

    await waitFor(() => {
      expect(onResolved).toHaveBeenCalledWith("apr_test123", "denied");
    });
    expect(mockCredentialsGet).not.toHaveBeenCalled();
  });

  it("renders sudo argv, cwd, caller metadata, and writable-path warning while hiding disallowed durations and Everywhere scope", () => {
    const sudoRequest: PendingHardApproval = {
      id: "apr_sudo_1",
      action_kind: "sudo",
      target: "/tmp/deploy.sh --apply",
      session_id: "conv_session1",
      host_id: "host_alpha",
      harness: "claude",
      reason: "Sudo requested by alice",
      arguments_preview: '{"argv":["/tmp/deploy.sh","--apply"],"cwd":"/srv/app"}',
      created_at: 1700000000,
      expires_at: 1700000300,
      available_durations: ["once"],
      available_scopes: ["session", "host"],
      default_duration: "once",
      default_scope: "session",
      allow_wildcard_lasting: false,
      exec_constraints: {
        hid: "host_alpha",
        argv: ["/tmp/deploy.sh", "--apply"],
        cwd: "/srv/app",
        ruid: 0,
        rgid: 0,
      },
      risk_warnings: [
        {
          code: "writable_executable",
          severity: "high",
          message: "Target executable is writable by caller uid 1000",
          path: "/tmp/deploy.sh",
        },
      ],
      caller_uid: 1000,
      caller_pid: 4321,
    };

    render(
      <MemoryRouter>
        <HardApprovalCard request={sudoRequest} />
      </MemoryRouter>,
    );

    expect(screen.getByText("/tmp/deploy.sh --apply")).toBeTruthy();
    expect(screen.getByTestId("hard-approval-cwd").textContent).toBe("/srv/app");
    expect(screen.getByText(/root \(uid 0\)/)).toBeTruthy();
    expect(screen.getByText("1000")).toBeTruthy();
    expect(screen.getByText("4321")).toBeTruthy();

    const warningBanner = screen.getByTestId("hard-approval-risk-warnings");
    expect(warningBanner.textContent).toContain("Target executable is writable by caller uid 1000");
    expect(warningBanner.textContent).toContain("/tmp/deploy.sh");

    expect(screen.getByRole("radio", { name: "Once" })).toBeTruthy();
    expect(screen.queryByRole("radio", { name: "1 hour" })).toBeNull();
    expect(screen.queryByRole("radio", { name: "Until revoked" })).toBeNull();
    expect(screen.queryByRole("radio", { name: "Everywhere" })).toBeNull();
  });
});

describe("HardApprovalCard step-up without a passkey", () => {
  beforeEach(() => {
    mockHostFetch.mockReset();
    mockGoToSignIn.mockReset();
    sessionStorage.clear();
    window.history.replaceState(null, "", "/inbox");
  });

  afterEach(() => {
    cleanup();
  });

  it("offers sign-in (not a passkey) and leaves for the IdP with the chosen options remembered", async () => {
    mockHostFetch.mockResolvedValueOnce(
      jsonResponse({ step_up_id: "stepup_1", login_url: "/auth/login?reauth=1&step_up=stepup_1" }),
    );
    render(
      <MemoryRouter>
        <HardApprovalCard request={{ ...SAMPLE_REQUEST, step_up_methods: ["oidc"] }} />
      </MemoryRouter>,
    );
    expect(screen.queryByRole("button", { name: /approve with passkey/i })).toBeNull();
    fireEvent.click(screen.getByRole("radio", { name: "1 hour" }));
    fireEvent.click(screen.getByRole("button", { name: /approve with sign-in/i }));

    await waitFor(() =>
      expect(mockGoToSignIn).toHaveBeenCalledWith("/auth/login?reauth=1&step_up=stepup_1"),
    );
    const [url, init] = mockHostFetch.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/approvals/requests/apr_test123/step-up/oidc");
    expect(JSON.parse(init.body as string)).toEqual({
      duration: "1h",
      scope: "session",
      return_to: "/inbox",
    });
    expect(JSON.parse(sessionStorage.getItem("omnigent.stepUp.stepup_1") ?? "null")).toEqual({
      purpose: "approval",
      request_id: "apr_test123",
      duration: "1h",
      scope: "session",
    });
  });

  it("finishes the approval with the step-up when the IdP sends the browser back", async () => {
    sessionStorage.setItem(
      "omnigent.stepUp.stepup_2",
      JSON.stringify({
        purpose: "approval",
        request_id: "apr_test123",
        duration: "1h",
        scope: "host",
      }),
    );
    window.history.replaceState(null, "", "/inbox?step_up=stepup_2");
    mockHostFetch.mockResolvedValueOnce(
      jsonResponse({ request_id: "apr_test123", status: "approved", grant: { id: "g" } }),
    );
    const onResolved = vi.fn();
    render(
      <MemoryRouter>
        <HardApprovalCard
          request={{ ...SAMPLE_REQUEST, step_up_methods: ["oidc"] }}
          onResolved={onResolved}
        />
      </MemoryRouter>,
    );
    await waitFor(() => expect(onResolved).toHaveBeenCalledWith("apr_test123", "approved"));
    const [url, init] = mockHostFetch.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/approvals/requests/apr_test123/approve");
    expect(JSON.parse(init.body as string)).toEqual({
      duration: "1h",
      scope: "host",
      step_up_id: "stepup_2",
    });
    expect(window.location.search).toBe("");
    expect(sessionStorage.getItem("omnigent.stepUp.stepup_2")).toBeNull();
  });

  it("ignores a step-up that belongs to another card", async () => {
    sessionStorage.setItem(
      "omnigent.stepUp.stepup_3",
      JSON.stringify({
        purpose: "approval",
        request_id: "apr_other",
        duration: "once",
        scope: "session",
      }),
    );
    window.history.replaceState(null, "", "/inbox?step_up=stepup_3");
    render(
      <MemoryRouter>
        <HardApprovalCard request={{ ...SAMPLE_REQUEST, step_up_methods: ["oidc"] }} />
      </MemoryRouter>,
    );
    await new Promise((resolve) => {
      setTimeout(resolve, 20);
    });
    expect(mockHostFetch).not.toHaveBeenCalled();
  });

  it("approves with the account password", async () => {
    mockHostFetch.mockResolvedValueOnce(
      jsonResponse({ request_id: "apr_test123", status: "approved", grant: { id: "g" } }),
    );
    const onResolved = vi.fn();
    render(
      <MemoryRouter>
        <HardApprovalCard
          request={{ ...SAMPLE_REQUEST, step_up_methods: ["password"] }}
          onResolved={onResolved}
        />
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByRole("button", { name: /approve with password/i }));
    fireEvent.change(screen.getByLabelText("Account password"), { target: { value: "hunter2" } });
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(onResolved).toHaveBeenCalledWith("apr_test123", "approved"));
    const [url, init] = mockHostFetch.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/approvals/requests/apr_test123/approve");
    expect(JSON.parse(init.body as string)).toEqual({
      duration: "once",
      scope: "session",
      password: "hunter2",
    });
  });
});
