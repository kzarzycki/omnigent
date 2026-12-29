import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  beginPasskeyLogin,
  finishPasskeyLogin,
  getMe,
  isPasskeyLoginAvailable,
  login,
  logout,
  signOutOfBrowserSession,
} from "./accountsApi";

const revokePullRequestMetadata = vi.hoisted(() => vi.fn(async () => {}));
vi.mock("@/lib/pullRequestMetadata/lifecycle", () => ({ revokePullRequestMetadata }));

const endSessionRenewal = vi.hoisted(() => vi.fn(async () => {}));
vi.mock("./sessionKeepalive", () => ({ endSessionRenewal }));

const fetchMock = vi.fn();

beforeEach(() => {
  vi.stubGlobal("fetch", fetchMock);
  fetchMock.mockReset();
  endSessionRenewal.mockClear();
  window.__OMNIGENT_BASE_PATH__ = "/proxy/6767";
});

afterEach(() => {
  vi.unstubAllGlobals();
  delete window.__OMNIGENT_BASE_PATH__;
});

function jsonResponse(body: unknown, ok = true): Response {
  return { ok, status: ok ? 200 : 401, json: async () => body } as unknown as Response;
}

describe("accountsApi base path", () => {
  it("prefixes POST /auth/login", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ user: { id: "u1", is_admin: false }, token: "t", expires_in: 1 }),
    );
    await login({ username: "a", password: "b" });
    expect(fetchMock.mock.calls[0][0]).toBe("/proxy/6767/auth/login");
  });

  it("prefixes POST /auth/logout", async () => {
    fetchMock.mockResolvedValue(jsonResponse(null));
    await logout();
    expect(fetchMock.mock.calls[0][0]).toBe("/proxy/6767/auth/logout");
  });

  it("prefixes GET /auth/me", async () => {
    fetchMock.mockResolvedValue(jsonResponse({ id: "u1", is_admin: false }));
    await getMe();
    expect(fetchMock.mock.calls[0][0]).toBe("/proxy/6767/auth/me");
  });
});

describe("passkey login", () => {
  const credential = {
    id: "cred",
    rawId: "cred",
    type: "public-key",
    response: { clientDataJSON: "a", authenticatorData: "b", signature: "c" },
  };

  it("reads availability from the server manifest, and assumes none when unsure", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ passkey_login: true }));
    expect(await isPasskeyLoginAvailable()).toBe(true);
    expect(fetchMock.mock.calls[0][0]).toBe("/proxy/6767/.well-known/omnigent.json");
    fetchMock.mockResolvedValueOnce(jsonResponse({ manifest_version: 1 }));
    expect(await isPasskeyLoginAvailable()).toBe(false);
    fetchMock.mockResolvedValueOnce(jsonResponse({ passkey_login: true }, false));
    expect(await isPasskeyLoginAvailable()).toBe(false);
    fetchMock.mockRejectedValueOnce(new TypeError("offline"));
    expect(await isPasskeyLoginAvailable()).toBe(false);
  });

  it("begins with or without a username and finishes with the credential", async () => {
    fetchMock.mockResolvedValue(jsonResponse({ challenge_id: "c1", options: {} }));
    await beginPasskeyLogin();
    expect(await beginPasskeyLogin("alice")).toEqual({
      ok: true,
      challenge_id: "c1",
      options: {},
    });
    await finishPasskeyLogin({ challenge_id: "c1", credential });
    const calls = fetchMock.mock.calls.map(([url, init]) => [url, JSON.parse(init.body)]);
    expect(calls).toEqual([
      ["/proxy/6767/auth/passkey/begin", {}],
      ["/proxy/6767/auth/passkey/begin", { username: "alice" }],
      ["/proxy/6767/auth/passkey/finish", { challenge_id: "c1", credential }],
    ]);
  });

  it("reports a refusal with the server's message", async () => {
    fetchMock.mockResolvedValue(jsonResponse({ error: "passkey sign-in failed" }, false));
    expect(await finishPasskeyLogin({ challenge_id: "c1", credential })).toEqual({
      ok: false,
      error: "passkey sign-in failed",
      status: 401,
    });
  });
});

describe("signOutOfBrowserSession", () => {
  const originalLocation = window.location;
  beforeEach(() => {
    Object.defineProperty(window, "location", { configurable: true, value: { href: "" } });
  });
  afterEach(() => {
    Object.defineProperty(window, "location", { configurable: true, value: originalLocation });
  });

  it("accounts mode clears the cookie, then opens the login form", async () => {
    fetchMock.mockResolvedValue(jsonResponse(null));
    await signOutOfBrowserSession(true);
    expect(fetchMock.mock.calls[0]).toEqual(["/proxy/6767/auth/logout", { method: "POST" }]);
    expect(window.location.href).toBe("/proxy/6767/login");
  });

  it("revokes the pull request catalog before it navigates, and goes ahead if that fails", async () => {
    fetchMock.mockResolvedValue(jsonResponse(null));
    revokePullRequestMetadata.mockImplementationOnce(async () => {
      expect(window.location.href).toBe("");
    });
    await signOutOfBrowserSession(true);
    expect(revokePullRequestMetadata).toHaveBeenCalled();

    revokePullRequestMetadata.mockRejectedValueOnce(new Error("IndexedDB is unavailable"));
    await signOutOfBrowserSession(false);
    expect(window.location.href).toBe("/proxy/6767/auth/logout");
  });

  it.each([true, false])("lets a renewal finish first (accounts: %s)", async (accounts) => {
    fetchMock.mockResolvedValue(jsonResponse(null));
    let finish!: () => void;
    endSessionRenewal.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    const signingOut = signOutOfBrowserSession(accounts);
    await vi.waitFor(() => expect(endSessionRenewal).toHaveBeenCalled());
    await new Promise((resolve) => {
      setTimeout(resolve);
    });
    expect(fetchMock).not.toHaveBeenCalled();
    expect(window.location.href).toBe("");
    finish();
    await signingOut;
    expect(window.location.href).toBe(`/proxy/6767${accounts ? "/login" : "/auth/logout"}`);
  });

  it("OIDC follows the server's logout redirect", async () => {
    await signOutOfBrowserSession(false);
    expect(fetchMock).not.toHaveBeenCalled();
    expect(window.location.href).toBe("/proxy/6767/auth/logout");
  });
});
