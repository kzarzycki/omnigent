import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { StrictMode } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as Reauth from "@/lib/reauth";
import { ReauthPage } from "./ReauthPage";

const mockHostFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/host", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  hostFetch: (...args: unknown[]) => mockHostFetch(...args),
}));
const mockGoToSignIn = vi.hoisted(() => vi.fn());
vi.mock("@/lib/reauth", async (importOriginal) => ({
  ...(await importOriginal<typeof Reauth>()),
  goToSignIn: mockGoToSignIn,
}));
const mockAssertion = vi.hoisted(() => vi.fn());
vi.mock("@/lib/webauthn", () => ({ getPasskeyAssertion: mockAssertion }));
vi.mock("@/lib/branding", () => ({ useAppName: () => "Omnigent" }));
vi.mock("@/pages/onboarding/AuthCardShell", () => ({
  AuthCardShell: ({ children }: { children: React.ReactNode }) => <main>{children}</main>,
}));

const APP_LINK = "omnigent://reauth/callback?state=s1&code=one-time";
const APPROVAL = {
  challenge_id: "reauth_1",
  methods: ["passkey", "oidc", "password"],
  options: { challenge: "Y2g" },
  login_url: "/auth/login?reauth_challenge=reauth_1",
  user_id: "alice",
  purpose: "approval",
  action: {
    action_kind: "sudo",
    target: "/usr/bin/systemctl restart web",
    target_pattern: "/usr/bin/systemctl restart web",
    cwd: "/srv/app",
    reason: "Sudo command execution",
    duration: "1h",
    scope: "host",
    risk_warnings: [{ code: "writable_executable", message: "Target is writable by its caller" }],
  },
  sso_verified: false,
};

function reply(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status });
}

function serve(opened: unknown, finish: () => Response = () => reply({ redirect_url: APP_LINK })) {
  mockHostFetch.mockImplementation(async (url: string) =>
    url === "/auth/reauth/open" ? reply(opened) : finish(),
  );
}

function requests(): [string, unknown][] {
  return mockHostFetch.mock.calls.map(([url, init]) => [
    url as string,
    JSON.parse((init as RequestInit).body as string),
  ]);
}

function open(url = "/auth/reauth?challenge=reauth_1") {
  render(
    <StrictMode>
      <MemoryRouter initialEntries={[url]}>
        <ReauthPage />
      </MemoryRouter>
    </StrictMode>,
  );
}

describe("ReauthPage", () => {
  beforeEach(() => {
    [mockHostFetch, mockGoToSignIn, mockAssertion].forEach((mock) => mock.mockReset());
    // jsdom can't navigate; the page's own assignment is observed on this stand-in.
    vi.stubGlobal("location", { href: "http://localhost/", search: "", pathname: "/auth/reauth" });
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("says who is confirming what, and claims the challenge once", async () => {
    serve(APPROVAL);
    open();
    expect(await screen.findByText("/usr/bin/systemctl restart web")).toBeTruthy();
    for (const text of ["alice", "/srv/app", "Target is writable by its caller"]) {
      expect(screen.getByText(text)).toBeTruthy();
    }
    expect(screen.getByText("Sudo, 1 hour, This host", { exact: false })).toBeTruthy();
    // A second claim would come from a browser without the first one's cookie, and be refused.
    expect(requests()).toEqual([["/auth/reauth/open", { challenge_id: "reauth_1" }]]);
  });

  it("names the command template being approved instead of its id", async () => {
    const template = { label: "systemctl status", description: "Show units; from any directory" };
    const action = {
      ...APPROVAL.action,
      target_pattern: "template:systemctl-status@1",
      template,
    };
    serve({ ...APPROVAL, action });
    open();
    expect(await screen.findByText("systemctl status")).toBeTruthy();
    expect(screen.getByText(/Show units; from any directory/)).toBeTruthy();
    expect(screen.queryByText("template:systemctl-status@1")).toBeNull();
  });

  it("confirms with a passkey and follows the app's link", async () => {
    serve(APPROVAL);
    mockAssertion.mockResolvedValue({ id: "cred" });
    open();
    fireEvent.click(await screen.findByRole("button", { name: "Confirm with passkey" }));
    const link = await screen.findByRole("link", { name: "Open the app" });
    expect(link.getAttribute("href")).toBe(APP_LINK);
    expect(window.location.href).toBe(APP_LINK);
    expect(mockAssertion).toHaveBeenCalledWith(APPROVAL.options);
    expect(requests()[1]).toEqual([
      "/auth/reauth/finish",
      { challenge_id: "reauth_1", credential: { id: "cred" } },
    ]);
  });

  it("takes the password, and lets the user correct a wrong one", async () => {
    let tries = 0;
    serve(APPROVAL, () =>
      (tries += 1) === 1
        ? reply({ detail: "Incorrect account password" }, 403)
        : reply({ redirect_url: APP_LINK }),
    );
    open();
    fireEvent.click(await screen.findByRole("button", { name: "Confirm with password" }));
    fireEvent.change(screen.getByLabelText("Account password"), { target: { value: "typo" } });
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    expect(await screen.findByText("Incorrect account password")).toBeTruthy();
    expect(window.location.href).toBe("http://localhost/");

    fireEvent.change(screen.getByLabelText("Account password"), { target: { value: "right" } });
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await screen.findByRole("link", { name: "Open the app" });
    expect(requests()[2][1]).toEqual({ challenge_id: "reauth_1", password: "right" });
  });

  it("leaves for an SSO sign-in, and finishes by itself when it comes back", async () => {
    serve(APPROVAL);
    open();
    fireEvent.click(await screen.findByRole("button", { name: "Confirm with sign-in" }));
    expect(mockGoToSignIn).toHaveBeenCalledWith(APPROVAL.login_url);
    cleanup();

    mockHostFetch.mockClear();
    serve({ ...APPROVAL, sso_verified: true });
    open();
    await screen.findByRole("link", { name: "Open the app" });
    expect(requests()[1]).toEqual(["/auth/reauth/finish", { challenge_id: "reauth_1" }]);
  });

  it("names a passkey enrolment", async () => {
    serve({ ...APPROVAL, purpose: "passkey_enrol", action: {}, methods: ["password"] });
    open();
    expect(await screen.findByText("Add a passkey to this account")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Confirm with passkey" })).toBeNull();
  });

  it("offers nothing on a link that is expired, taken or incomplete", async () => {
    mockHostFetch.mockResolvedValue(reply({ detail: "Re-authentication request is missing" }, 403));
    open();
    expect(await screen.findByText("Re-authentication request is missing")).toBeTruthy();
    expect(screen.queryByRole("button")).toBeNull();
    cleanup();

    mockHostFetch.mockClear();
    open("/auth/reauth");
    expect(screen.getByText("This link is incomplete.")).toBeTruthy();
    await waitFor(() => expect(mockHostFetch).not.toHaveBeenCalled());
  });
});
