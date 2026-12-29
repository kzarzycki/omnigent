import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { HardApprovalCard } from "./HardApprovalCard";
import type { PendingHardApproval } from "@/lib/approvalsApi";
import type * as Reauth from "@/lib/reauth";

const mockHostFetch = vi.fn();
vi.mock("@/lib/host", () => ({
  hostFetch: (...args: unknown[]) => mockHostFetch(...args),
}));
const mockGoToSignIn = vi.hoisted(() => vi.fn());
vi.mock("@/lib/reauth", async (importOriginal) => ({
  ...(await importOriginal<typeof Reauth>()),
  goToSignIn: mockGoToSignIn,
}));

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const OPTIONS = {
  challenge: "Y2hhbGxlbmdl",
  rpId: "omnigent.example.test",
  allowCredentials: [{ id: "Y3JlZDE", type: "public-key" }],
  userVerification: "required",
};

/** Answer the whole flow: begin, finish, approve. */
function serveApproval() {
  mockHostFetch.mockImplementation(async (url: string) => {
    if (url === "/auth/reauth/begin") {
      return jsonResponse({
        challenge_id: "reauth_1",
        methods: ["passkey", "oidc", "password"],
        options: OPTIONS,
        login_url: "/auth/login?reauth_challenge=reauth_1",
      });
    }
    if (url === "/auth/reauth/finish") return jsonResponse({ proof: "proof_1", expires_in: 60 });
    return jsonResponse({ status: "approved", grant: { id: "g" } });
  });
}

/** Every request made, as `[url, body]`. */
function requests(): [string, Record<string, unknown>][] {
  return mockHostFetch.mock.calls.map(([url, init]) => [
    url as string,
    JSON.parse((init as RequestInit).body as string) as Record<string, unknown>,
  ]);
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
            host_id: "raw-host-id",
            host_name: "dev-box",
          }}
        />
      </MemoryRouter>,
    );
    const host = screen.getByTestId("hard-approval-host");
    expect(host.textContent).toBe("Host: dev-box");
    expect(host.getAttribute("title")).toBe("raw-host-id");
    expect(screen.queryByText("raw-host-id")).toBeNull();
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
    serveApproval();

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

    // The proof is asked for, and spent on, exactly the chosen duration and scope.
    const choice = { duration: "1h", scope: "host" };
    const [begin, finish, approve] = requests();
    expect(begin).toEqual([
      "/auth/reauth/begin",
      { purpose: "approval", request_id: "apr_test123", ...choice },
    ]);
    expect(finish[0]).toBe("/auth/reauth/finish");
    expect(finish[1]).toMatchObject({ challenge_id: "reauth_1", credential: { id: "Y3JlZDE" } });
    expect(approve).toEqual([
      "/v1/approvals/requests/apr_test123/approve",
      { ...choice, reauth_proof: "proof_1" },
    ]);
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

describe("HardApprovalCard advisory hints", () => {
  afterEach(() => {
    cleanup();
  });

  const hint = {
    code: "shell_output_filter",
    severity: "warning" as const,
    message: "Filter outside.",
  };
  const attribution = {
    code: "unattributed_caller",
    severity: "warning" as const,
    message: "Caller could not be traced.",
  };

  const show = (risk_warnings: (typeof hint)[]) =>
    render(
      <MemoryRouter>
        <HardApprovalCard request={{ ...SAMPLE_REQUEST, risk_warnings }} />
      </MemoryRouter>,
    );

  it("shows a lone hint without the security warning banner", () => {
    show([hint]);
    expect(screen.getByTestId("hard-approval-hints").textContent).toContain("Filter outside.");
    expect(screen.queryByTestId("hard-approval-risk-warnings")).toBeNull();
  });

  it("keeps the hint out of the security warning banner beside a real warning", () => {
    show([hint, attribution]);
    const banner = screen.getByTestId("hard-approval-risk-warnings");
    expect(banner.textContent).toContain("Caller could not be traced.");
    expect(banner.textContent).not.toContain("Filter outside.");
    expect(screen.getByTestId("hard-approval-hints").textContent).toContain("Filter outside.");
  });

  it("shows no hint box for security warnings alone", () => {
    show([attribution]);
    expect(screen.queryByTestId("hard-approval-hints")).toBeNull();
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
    serveApproval();
    render(
      <MemoryRouter>
        <HardApprovalCard request={{ ...SAMPLE_REQUEST, step_up_methods: ["oidc"] }} />
      </MemoryRouter>,
    );
    expect(screen.queryByRole("button", { name: /approve with passkey/i })).toBeNull();
    fireEvent.click(screen.getByRole("radio", { name: "1 hour" }));
    fireEvent.click(screen.getByRole("button", { name: /approve with sign-in/i }));

    await waitFor(() =>
      expect(mockGoToSignIn).toHaveBeenCalledWith("/auth/login?reauth_challenge=reauth_1"),
    );
    const action = {
      purpose: "approval",
      request_id: "apr_test123",
      duration: "1h",
      scope: "session",
    };
    expect(requests()).toEqual([["/auth/reauth/begin", action]]);
    expect(JSON.parse(sessionStorage.getItem("omnigent.reauth.reauth_1") ?? "null")).toEqual(
      action,
    );
  });

  it("finishes the approval with the step-up when the IdP sends the browser back", async () => {
    sessionStorage.setItem(
      "omnigent.reauth.reauth_2",
      JSON.stringify({
        purpose: "approval",
        request_id: "apr_test123",
        duration: "1h",
        scope: "host",
      }),
    );
    window.history.replaceState(null, "", "/inbox?reauth=reauth_2");
    serveApproval();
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
    expect(requests()).toEqual([
      ["/auth/reauth/finish", { challenge_id: "reauth_2" }],
      [
        "/v1/approvals/requests/apr_test123/approve",
        { duration: "1h", scope: "host", reauth_proof: "proof_1" },
      ],
    ]);
    expect(window.location.search).toBe("");
    expect(sessionStorage.getItem("omnigent.reauth.reauth_2")).toBeNull();
  });

  it("ignores a step-up that belongs to another card", async () => {
    sessionStorage.setItem(
      "omnigent.reauth.reauth_3",
      JSON.stringify({
        purpose: "approval",
        request_id: "apr_other",
        duration: "once",
        scope: "session",
      }),
    );
    window.history.replaceState(null, "", "/inbox?reauth=reauth_3");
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
    serveApproval();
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
    const choice = { duration: "once", scope: "session" };
    expect(requests()).toEqual([
      ["/auth/reauth/begin", { purpose: "approval", request_id: "apr_test123", ...choice }],
      ["/auth/reauth/finish", { challenge_id: "reauth_1", password: "hunter2" }],
      ["/v1/approvals/requests/apr_test123/approve", { ...choice, reauth_proof: "proof_1" }],
    ]);
  });

  it("shows why the server refused, sends no approval, and lets the user try again", async () => {
    mockHostFetch.mockImplementation(async (url: string) =>
      url === "/auth/reauth/begin"
        ? jsonResponse({ challenge_id: "reauth_1", methods: ["password"] })
        : jsonResponse({ detail: "Too many attempts. Try again in a few minutes." }, 429),
    );
    render(
      <MemoryRouter>
        <HardApprovalCard request={{ ...SAMPLE_REQUEST, step_up_methods: ["password"] }} />
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByRole("button", { name: /approve with password/i }));
    fireEvent.change(screen.getByLabelText("Account password"), { target: { value: "guess" } });
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    expect((await screen.findByRole("alert")).textContent).toContain("Too many attempts");
    expect(requests().map(([url]) => url)).toEqual(["/auth/reauth/begin", "/auth/reauth/finish"]);
    await waitFor(() =>
      expect(screen.getByRole<HTMLButtonElement>("button", { name: "Confirm" }).disabled).toBe(
        false,
      ),
    );
  });
});

describe("HardApprovalCard network egress", () => {
  const EGRESS_REQUEST: PendingHardApproval = {
    ...SAMPLE_REQUEST,
    id: "apr_net1",
    action_kind: "egress",
    target: "GET api.github.com/repos/x/y",
    reason: "Network request outside the session's egress rules",
    arguments_preview: "GET api.github.com/repos/x/y",
    available_scopes: ["session", "host", "everywhere"],
    default_duration: "1h",
    default_scope: "session",
    step_up_methods: ["password"],
    target_options: [
      { kind: "exact", label: "This request", target_pattern: "GET api.github.com/repos/x/y" },
      { kind: "host", label: "Any GET to api.github.com", target_pattern: "GET api.github.com/*" },
    ],
  };

  beforeEach(() => {
    mockHostFetch.mockReset();
    sessionStorage.clear();
  });

  afterEach(() => {
    cleanup();
  });

  async function approveWithPassword() {
    fireEvent.click(screen.getByRole("button", { name: /approve with password/i }));
    fireEvent.change(screen.getByLabelText("Account password"), { target: { value: "hunter2" } });
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
  }

  it("shows the request, preselects 1 hour for this session, and offers only this request or the host for the same method", () => {
    render(
      <MemoryRouter>
        <HardApprovalCard request={EGRESS_REQUEST} />
      </MemoryRouter>,
    );
    expect(screen.getByText("Network egress")).toBeTruthy();
    expect(screen.getByText("GET api.github.com/repos/x/y", { selector: "code" })).toBeTruthy();
    expect(screen.getByRole("radio", { name: "1 hour" }).getAttribute("aria-checked")).toBe("true");
    expect(screen.getByRole("radio", { name: "This session" }).getAttribute("aria-checked")).toBe(
      "true",
    );
    const covers = screen.getAllByRole("radio").filter((node) => {
      return node.closest('[aria-label="Grant covers"]') !== null;
    });
    expect(covers.map((node) => node.textContent)).toEqual([
      "This request",
      "Any GET to api.github.com",
    ]);
    expect(covers[0].getAttribute("aria-checked")).toBe("true");
  });

  it("approves the exact request by default", async () => {
    serveApproval();
    const onResolved = vi.fn();
    render(
      <MemoryRouter>
        <HardApprovalCard request={EGRESS_REQUEST} onResolved={onResolved} />
      </MemoryRouter>,
    );
    await approveWithPassword();
    await waitFor(() => expect(onResolved).toHaveBeenCalledWith("apr_net1", "approved"));
    const choice = {
      duration: "1h",
      scope: "session",
      target_pattern: "GET api.github.com/repos/x/y",
    };
    expect(requests()[0][1]).toEqual({ purpose: "approval", request_id: "apr_net1", ...choice });
    expect(requests()[2][1]).toEqual({ ...choice, reauth_proof: "proof_1" });
  });

  it("widens to the whole host for the same method only", async () => {
    serveApproval();
    render(
      <MemoryRouter>
        <HardApprovalCard request={EGRESS_REQUEST} />
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByRole("radio", { name: "Any GET to api.github.com" }));
    await approveWithPassword();
    await waitFor(() => expect(screen.getByTestId("hard-approval-resolved")).toBeTruthy());
    expect(requests()[0][1].target_pattern).toBe("GET api.github.com/*");
    expect(requests()[2][1].target_pattern).toBe("GET api.github.com/*");
    expect(screen.getByTestId("hard-approval-resolved").textContent).toContain(
      "GET api.github.com/*",
    );
  });

  it("offers no choice of coverage when the card has a single option, and sends no pattern for other cards", async () => {
    serveApproval();
    render(
      <MemoryRouter>
        <HardApprovalCard request={{ ...SAMPLE_REQUEST, step_up_methods: ["password"] }} />
      </MemoryRouter>,
    );
    expect(screen.queryByRole("radiogroup", { name: "Grant covers" })).toBeNull();
    await approveWithPassword();
    await waitFor(() => expect(mockHostFetch).toHaveBeenCalledTimes(3));
    for (const [, body] of requests()) expect(body).not.toHaveProperty("target_pattern");
  });

  it("remembers the chosen coverage across the sign-in round trip", async () => {
    serveApproval();
    render(
      <MemoryRouter>
        <HardApprovalCard request={{ ...EGRESS_REQUEST, step_up_methods: ["oidc"] }} />
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByRole("radio", { name: "Any GET to api.github.com" }));
    fireEvent.click(screen.getByRole("button", { name: /approve with sign-in/i }));
    await waitFor(() => expect(mockGoToSignIn).toHaveBeenCalled());
    expect(JSON.parse(sessionStorage.getItem("omnigent.reauth.reauth_1") ?? "null")).toEqual({
      purpose: "approval",
      request_id: "apr_net1",
      duration: "1h",
      scope: "session",
      target_pattern: "GET api.github.com/*",
    });
  });
});

describe("HardApprovalCard command templates", () => {
  const EXACT = "/usr/bin/docker ps -a";
  const TEMPLATE = "template:docker-ps@1";
  const MATCHED: PendingHardApproval = {
    ...SAMPLE_REQUEST,
    id: "apr_tpl1",
    action_kind: "sudo",
    target: EXACT,
    available_scopes: ["session", "host"],
    default_scope: "host",
    allow_wildcard_lasting: false,
    step_up_methods: ["password"],
    target_options: [
      {
        kind: "exact",
        label: "This exact command",
        target_pattern: EXACT,
        available_durations: ["once"],
      },
      {
        kind: "template",
        label: "docker ps",
        description: "List containers; from any directory",
        target_pattern: TEMPLATE,
        available_durations: ["1h", "until_revoked"],
      },
    ],
  };

  beforeEach(() => {
    mockHostFetch.mockReset();
    sessionStorage.clear();
  });

  afterEach(() => {
    cleanup();
  });

  function show(request: PendingHardApproval) {
    render(
      <MemoryRouter>
        <HardApprovalCard request={request} />
      </MemoryRouter>,
    );
  }

  function options(group: string): string[] {
    return within(screen.getByRole("radiogroup", { name: group }))
      .getAllByRole("radio")
      .map(
        (node) => `${node.textContent}${node.getAttribute("aria-checked") === "true" ? "*" : ""}`,
      );
  }

  async function approve(button: string) {
    fireEvent.click(screen.getByRole("button", { name: button }));
    fireEvent.change(screen.getByLabelText("Account password"), { target: { value: "hunter2" } });
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(screen.getByTestId("hard-approval-resolved")).toBeTruthy());
  }

  it("preselects approving the exact command once, beside the template", async () => {
    serveApproval();
    show(MATCHED);
    expect(options("Grant covers")).toEqual(["This exact command*", "docker ps"]);
    expect(options("Grant duration")).toEqual(["Once*"]);
    expect(screen.queryByTestId("hard-approval-target-description")).toBeNull();

    await approve("Approve once with password");
    expect(requests()[2][1]).toEqual({
      duration: "once",
      scope: "host",
      target_pattern: EXACT,
      reauth_proof: "proof_1",
    });
  });

  it("grants the template for 1 hour or until revoked, never once", async () => {
    serveApproval();
    show(MATCHED);
    fireEvent.click(screen.getByRole("radio", { name: "docker ps" }));
    expect(options("Grant duration")).toEqual(["1 hour*", "Until revoked"]);
    expect(options("Grant scope")).toEqual(["This session", "This host*"]);
    expect(screen.getByTestId("hard-approval-target-description").textContent).toBe(
      "List containers; from any directory",
    );
    fireEvent.click(screen.getByRole("radio", { name: "Until revoked" }));

    await approve("Approve docker ps with password");
    const choice = { duration: "until_revoked", scope: "host", target_pattern: TEMPLATE };
    expect(requests()[0][1]).toEqual({ purpose: "approval", request_id: "apr_tpl1", ...choice });
    expect(requests()[2][1]).toEqual({ ...choice, reauth_proof: "proof_1" });
    expect(screen.getByTestId("hard-approval-resolved").textContent).toBe(
      "Approved (Until revoked, This host, docker ps)",
    );
  });

  it("goes back to once when the choice returns to the exact command", () => {
    show(MATCHED);
    fireEvent.click(screen.getByRole("radio", { name: "docker ps" }));
    fireEvent.click(screen.getByRole("radio", { name: "This exact command" }));
    expect(options("Grant duration")).toEqual(["Once*"]);
    expect(screen.getByRole("button", { name: "Approve once with password" })).toBeTruthy();
  });

  it("starts from a duration the exact command allows, whatever the card's default", () => {
    show({ ...MATCHED, default_duration: "1h" });
    expect(options("Grant duration")).toEqual(["Once*"]);
  });

  it("shows only exact options for a command no template matches", () => {
    const { target_options: _none, ...unmatched } = MATCHED;
    show({ ...unmatched, target: "/usr/bin/docker run alpine", default_duration: "1h" });
    expect(screen.queryByRole("radiogroup", { name: "Grant covers" })).toBeNull();
    expect(options("Grant duration")).toEqual(["Once", "1 hour*", "Until revoked"]);
    expect(screen.getByRole("button", { name: "Approve with password" })).toBeTruthy();
  });
});
