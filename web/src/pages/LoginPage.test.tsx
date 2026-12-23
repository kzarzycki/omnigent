import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LoginPage } from "./LoginPage";
import * as accountsApi from "@/lib/accountsApi";

// The authenticated auto-bounce path is the simplest way to observe the
// sanitized return_to reaching the navigation sink: getMe() resolving to an
// account makes the mount effect assign sanitizeReturnTo(return_to) straight
// to window.location.href.
vi.mock("@/lib/accountsApi", () => ({
  getMe: vi.fn(),
  login: vi.fn(),
  isPasskeyLoginAvailable: vi.fn(),
  beginPasskeyLogin: vi.fn(),
  finishPasskeyLogin: vi.fn(),
}));

const ORIGIN = "https://app.example.com";

let hrefWrites: string[];
let originalLocation: Location;

function renderLoginAt(returnTo: string) {
  const path = `/login?return_to=${returnTo}`;
  return render(
    <MemoryRouter initialEntries={[path]}>
      <LoginPage />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  hrefWrites = [];
  originalLocation = window.location;
  // Capture href writes without navigating jsdom. origin must be defined so
  // sanitizeReturnTo can resolve relative paths against it.
  Object.defineProperty(window, "location", {
    configurable: true,
    value: {
      origin: ORIGIN,
      set href(value: string) {
        hrefWrites.push(value);
      },
      get href() {
        return hrefWrites[hrefWrites.length - 1] ?? `${ORIGIN}/login`;
      },
    },
  });
  vi.mocked(accountsApi.getMe).mockResolvedValue({
    id: "alice",
    is_admin: false,
    created_at: null,
    last_login_at: null,
  });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  // Restore the real location so the stub never leaks to other test files
  // (several read window.location.origin).
  Object.defineProperty(window, "location", {
    configurable: true,
    value: originalLocation,
  });
});

describe("LoginPage sanitizeReturnTo open-redirect defense", () => {
  it("replaces a backslash protocol-relative payload with the safe default", async () => {
    // %2F%5Cevil.com decodes to /\evil.com — passes a naive
    // startsWith("/") + !startsWith("//") check, but WHATWG URL parsing
    // resolves it to https://evil.com/. Must be neutralized to "/".
    renderLoginAt("%2F%5Cevil.com");
    await waitFor(() => expect(hrefWrites.length).toBeGreaterThan(0));
    expect(hrefWrites[0]).toBe("/");
    expect(hrefWrites[0]).not.toContain("evil.com");
  });

  it.each([
    ["//evil.com", "protocol-relative"],
    ["/%5Cevil.com", "backslash variant (/\\evil.com)"],
    ["https://evil.com", "absolute off-origin URL"],
    ["%5C%5Cevil.com", "double backslash (\\\\evil.com)"],
  ])("rejects %s (%s) → '/'", async (payload) => {
    renderLoginAt(payload);
    await waitFor(() => expect(hrefWrites.length).toBeGreaterThan(0));
    expect(hrefWrites[0]).toBe("/");
    expect(hrefWrites[0]).not.toContain("evil.com");
  });

  it("preserves a legitimate same-origin path with query and fragment", async () => {
    renderLoginAt("%2Fsessions%2Fabc%3Ftab%3Dlogs%23top");
    await waitFor(() => expect(hrefWrites.length).toBeGreaterThan(0));
    expect(hrefWrites[0]).toBe("/sessions/abc?tab=logs#top");
  });

  it("also sanitizes return_to on the post-login success navigation", async () => {
    // The submit sink (L113) is separate from the auto-bounce sink (L81).
    // Force the not-yet-authed branch so the form submit drives navigation,
    // then confirm the malicious return_to is neutralized there too.
    vi.mocked(accountsApi.getMe).mockResolvedValue(null);
    vi.mocked(accountsApi.login).mockResolvedValue({
      ok: true,
      user: { id: "alice", is_admin: false },
      token: "t",
      expires_in: 3600,
    });

    renderLoginAt("%2F%5Cevil.com");
    fireEvent.change(screen.getByLabelText(/username/i), { target: { value: "alice" } });
    fireEvent.change(screen.getByLabelText(/password/i), { target: { value: "pw" } });
    fireEvent.click(screen.getByRole("button", { name: /sign in/i }));

    await waitFor(() => expect(hrefWrites.length).toBeGreaterThan(0));
    expect(hrefWrites[0]).toBe("/");
    expect(hrefWrites[0]).not.toContain("evil.com");
  });
});

describe("LoginPage return_to under a base path", () => {
  beforeEach(() => {
    window.__OMNIGENT_BASE_PATH__ = "/proxy/6767";
  });
  afterEach(() => {
    delete window.__OMNIGENT_BASE_PATH__;
  });

  it("defaults to the base root (not origin root) when no return_to is given", async () => {
    renderLoginAt("");
    await waitFor(() => expect(hrefWrites.length).toBeGreaterThan(0));
    expect(hrefWrites[0]).toBe("/proxy/6767/");
  });

  it("falls back to the base root for an off-origin return_to", async () => {
    renderLoginAt("https://evil.com");
    await waitFor(() => expect(hrefWrites.length).toBeGreaterThan(0));
    expect(hrefWrites[0]).toBe("/proxy/6767/");
    expect(hrefWrites[0]).not.toContain("evil.com");
  });

  it("preserves a legitimate base-prefixed return_to unchanged", async () => {
    // The captured return_to already carries the base prefix; it must be used
    // as-is so the post-reload BrowserRouter (basename) matches the route.
    renderLoginAt("%2Fproxy%2F6767%2Fsessions%2Fabc");
    await waitFor(() => expect(hrefWrites.length).toBeGreaterThan(0));
    expect(hrefWrites[0]).toBe("/proxy/6767/sessions/abc");
  });

  it("prefixes a legitimate same-origin return_to that isn't already base-prefixed", async () => {
    // A server-issued redirect (e.g. the device-authorization consent bounce)
    // may not know about the deployment base path — it must still land under
    // it, not at the bare domain root where the reverse proxy has no route.
    renderLoginAt("%2Foauth%2Fdevice%3Fuser_code%3DABCD-2345");
    await waitFor(() => expect(hrefWrites.length).toBeGreaterThan(0));
    expect(hrefWrites[0]).toBe("/proxy/6767/oauth/device?user_code=ABCD-2345");
  });
});

describe("LoginPage v2 (?login-v2=1) flow", () => {
  function renderLoginV2(extra = "") {
    return render(
      <MemoryRouter initialEntries={[`/login?login-v2=1${extra}`]}>
        <LoginPage />
      </MemoryRouter>,
    );
  }

  it("renders the sign-in form inside the v2 card", async () => {
    vi.mocked(accountsApi.getMe).mockResolvedValue(null);
    renderLoginV2();
    expect(await screen.findByLabelText(/username/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /sign in/i })).toBeInTheDocument();
  });

  it("signs in and navigates on success", async () => {
    vi.mocked(accountsApi.getMe).mockResolvedValue(null);
    vi.mocked(accountsApi.login).mockResolvedValue({
      ok: true,
      user: { id: "alice", is_admin: false },
      token: "t",
      expires_in: 3600,
    });
    renderLoginV2();
    fireEvent.change(await screen.findByLabelText(/username/i), { target: { value: "alice" } });
    fireEvent.change(screen.getByLabelText(/password/i), { target: { value: "hunter2!" } });
    fireEvent.click(screen.getByRole("button", { name: /sign in/i }));

    await waitFor(() =>
      expect(accountsApi.login).toHaveBeenCalledWith({
        username: "alice",
        password: "hunter2!", // pragma: allowlist secret
      }),
    );
    await waitFor(() => expect(hrefWrites[0]).toBe("/"));
  });

  it("shows the server error and does not navigate on failure", async () => {
    vi.mocked(accountsApi.getMe).mockResolvedValue(null);
    vi.mocked(accountsApi.login).mockResolvedValue({
      ok: false,
      error: "Invalid credentials",
      status: 401,
    });
    renderLoginV2();
    fireEvent.change(await screen.findByLabelText(/username/i), { target: { value: "alice" } });
    fireEvent.change(screen.getByLabelText(/password/i), { target: { value: "wrongpass" } });
    fireEvent.click(screen.getByRole("button", { name: /sign in/i }));

    expect(await screen.findByRole("alert")).toHaveTextContent("Invalid credentials");
    expect(hrefWrites).toHaveLength(0);
  });
});

describe("LoginPage forced re-auth (?reauth=1)", () => {
  it("does NOT auto-bounce an already-signed-in user — shows the form", async () => {
    // getMe resolves to an account (beforeEach default), which normally
    // auto-returns to return_to. Under reauth=1 (device-grant consent), that
    // shortcut must be suppressed so the user re-enters their password.
    render(
      <MemoryRouter
        initialEntries={["/login?reauth=1&return_to=%2Foauth%2Fdevice%3Fuser_code%3DABCD"]}
      >
        <LoginPage />
      </MemoryRouter>,
    );
    // The password form is shown…
    await waitFor(() => expect(screen.getByLabelText(/password/i)).toBeInTheDocument());
    // …and no auto-navigation happened despite an existing session.
    expect(hrefWrites).toHaveLength(0);
    expect(accountsApi.getMe).not.toHaveBeenCalled();
  });

  it("navigates to return_to only after a fresh submit under reauth=1", async () => {
    vi.mocked(accountsApi.login).mockResolvedValue({
      ok: true,
      user: { id: "alice", is_admin: false },
      token: "t",
      expires_in: 3600,
    });
    render(
      <MemoryRouter
        initialEntries={["/login?reauth=1&return_to=%2Foauth%2Fdevice%3Fuser_code%3DABCD"]}
      >
        <LoginPage />
      </MemoryRouter>,
    );
    await waitFor(() => expect(screen.getByLabelText(/password/i)).toBeInTheDocument());
    expect(hrefWrites).toHaveLength(0); // still no auto-bounce

    fireEvent.change(screen.getByLabelText(/username/i), { target: { value: "alice" } });
    fireEvent.change(screen.getByLabelText(/password/i), { target: { value: "pw" } });
    fireEvent.click(screen.getByRole("button", { name: /sign in/i }));

    await waitFor(() => expect(hrefWrites.length).toBeGreaterThan(0));
    expect(hrefWrites[0]).toBe("/oauth/device?user_code=ABCD");
  });
});

/** A browser with WebAuthn, whose passkey requests are answered by `get`. */
function stubPasskeys(
  get: (request: CredentialRequestOptions) => Promise<unknown>,
  autofill = false,
) {
  const credentials = { create: vi.fn(), get: vi.fn(get) };
  vi.stubGlobal("navigator", { ...window.navigator, credentials });
  vi.stubGlobal("PublicKeyCredential", {
    isConditionalMediationAvailable: () => Promise.resolve(autofill),
  });
  return credentials.get;
}

const ASSERTION = {
  id: "cred",
  rawId: new Uint8Array([1]).buffer,
  type: "public-key",
  response: {
    clientDataJSON: new Uint8Array([2]).buffer,
    authenticatorData: new Uint8Array([3]).buffer,
    signature: new Uint8Array([4]).buffer,
    userHandle: new Uint8Array([5]).buffer,
  },
};

const SESSION = {
  ok: true as const,
  user: { id: "alice", is_admin: false },
  token: "t",
  expires_in: 3600,
};

function renderLogin(query = "") {
  return render(
    <MemoryRouter initialEntries={[`/login${query}`]}>
      <LoginPage />
    </MemoryRouter>,
  );
}

describe("LoginPage passkey sign-in", () => {
  beforeEach(() => {
    window.localStorage.clear();
    vi.mocked(accountsApi.getMe).mockResolvedValue(null);
    vi.mocked(accountsApi.isPasskeyLoginAvailable).mockResolvedValue(true);
    vi.mocked(accountsApi.beginPasskeyLogin).mockResolvedValue({
      ok: true,
      challenge_id: "login_1",
      options: { challenge: "AAAA" },
    });
    vi.mocked(accountsApi.finishPasskeyLogin).mockResolvedValue(SESSION);
  });
  afterEach(() => vi.unstubAllGlobals());

  const passkeyButton = () => screen.findByRole("button", { name: "Sign in with passkey" });

  it("signs in with any passkey when no username is typed", async () => {
    const get = stubPasskeys(() => Promise.resolve(ASSERTION));
    renderLogin("?return_to=%2Fsessions%2Fabc");
    fireEvent.click(await passkeyButton());

    await waitFor(() => expect(hrefWrites).toEqual(["/sessions/abc"]));
    expect(accountsApi.beginPasskeyLogin).toHaveBeenCalledWith(undefined);
    expect(get).toHaveBeenCalledTimes(1);
    expect(accountsApi.finishPasskeyLogin).toHaveBeenCalledWith({
      challenge_id: "login_1",
      credential: expect.objectContaining({
        id: "cred",
        response: expect.objectContaining({ userHandle: "BQ" }),
      }),
    });
  });

  it("limits the prompt to the typed account", async () => {
    stubPasskeys(() => Promise.resolve(ASSERTION));
    renderLogin();
    const button = await passkeyButton();
    fireEvent.change(screen.getByLabelText(/username/i), { target: { value: " alice " } });
    fireEvent.click(button);
    await waitFor(() => expect(accountsApi.beginPasskeyLogin).toHaveBeenCalledWith("alice"));
  });

  it("explains a cancelled prompt and lets the user try again", async () => {
    stubPasskeys(() => Promise.reject(Object.assign(new Error("no"), { name: "NotAllowedError" })));
    renderLogin();
    fireEvent.click(await passkeyButton());
    expect(await screen.findByRole("alert")).toHaveTextContent(/cancelled or timed out/);
    expect(await passkeyButton()).toBeEnabled();
    expect(hrefWrites).toHaveLength(0);
  });

  it("shows the server's refusal", async () => {
    stubPasskeys(() => Promise.resolve(ASSERTION));
    vi.mocked(accountsApi.finishPasskeyLogin).mockResolvedValue({
      ok: false,
      error: "passkey sign-in failed",
      status: 401,
    });
    renderLogin();
    fireEvent.click(await passkeyButton());
    expect(await screen.findByRole("alert")).toHaveTextContent("passkey sign-in failed");
    expect(hrefWrites).toHaveLength(0);
  });

  it("offers no passkey button where the server or the browser has none", async () => {
    // jsdom has no WebAuthn: the server isn't even asked.
    renderLogin();
    expect(accountsApi.isPasskeyLoginAvailable).not.toHaveBeenCalled();
    expect(screen.getByLabelText(/username/i)).toHaveAttribute("autocomplete", "username");
    cleanup();

    stubPasskeys(() => Promise.resolve(ASSERTION));
    vi.mocked(accountsApi.isPasskeyLoginAvailable).mockResolvedValue(false);
    renderLogin();
    await waitFor(() => expect(accountsApi.isPasskeyLoginAvailable).toHaveBeenCalled());
    expect(screen.queryByRole("button", { name: "Sign in with passkey" })).toBeNull();
  });

  it("signs in with a passkey picked from the username field's autofill", async () => {
    const get = stubPasskeys(() => Promise.resolve(ASSERTION), true);
    renderLogin();
    await waitFor(() => expect(hrefWrites).toEqual(["/"]));
    expect(screen.getByLabelText(/username/i)).toHaveAttribute("autocomplete", "username webauthn");
    expect(get.mock.calls[0]![0].mediation).toBe("conditional");
  });

  it("withdraws the autofill offer before opening the passkey prompt", async () => {
    let offerWithdrawn: boolean | undefined;
    let offer: AbortSignal | undefined;
    const get = stubPasskeys((request) => {
      if (request.mediation === "conditional") {
        offer = request.signal!;
        return new Promise(() => {});
      }
      offerWithdrawn = offer?.aborted;
      return Promise.resolve(ASSERTION);
    }, true);
    renderLogin();
    await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
    fireEvent.click(await passkeyButton());
    await waitFor(() => expect(hrefWrites).toEqual(["/"]));
    expect(offerWithdrawn).toBe(true);
  });
});

describe("LoginPage mobile handoff", () => {
  const CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"; // pragma: allowlist secret
  const PKCE = `&code_challenge=${CHALLENGE}&code_challenge_method=S256`;
  const HANDOFF = "?mobile_handoff=1&redirect_uri=";
  const HANDOFF_FIELDS = {
    mobile_handoff: true,
    code_challenge: CHALLENGE,
    code_challenge_method: "S256",
  };
  const APP_LINK = encodeURIComponent("omnigent://auth/callback?state=xyz");

  beforeEach(() => {
    vi.mocked(accountsApi.isPasskeyLoginAvailable).mockResolvedValue(true);
    vi.mocked(accountsApi.beginPasskeyLogin).mockResolvedValue({
      ok: true,
      challenge_id: "login_1",
      options: { challenge: "AAAA" },
    });
  });
  afterEach(() => vi.unstubAllGlobals());

  it("sends the app the one-time code of a passkey login", async () => {
    stubPasskeys(() => Promise.resolve(ASSERTION));
    vi.mocked(accountsApi.finishPasskeyLogin).mockResolvedValue({
      ok: true,
      handoff_code: "one-time",
      expires_in: 60,
    });
    // getMe resolves to a signed-in account here, and must not bounce the tab away.
    renderLogin(HANDOFF + APP_LINK + PKCE);
    fireEvent.click(await screen.findByRole("button", { name: "Sign in with passkey" }));

    const link = "omnigent://auth/callback?state=xyz&code=one-time";
    await waitFor(() => expect(hrefWrites).toEqual([link]));
    expect(accountsApi.finishPasskeyLogin).toHaveBeenCalledWith(
      expect.objectContaining(HANDOFF_FIELDS),
    );
    expect(accountsApi.getMe).not.toHaveBeenCalled();
    expect(await screen.findByRole("link", { name: "Open the app" })).toHaveAttribute("href", link);
  });

  it("sends the app the one-time code of a password login", async () => {
    vi.mocked(accountsApi.login).mockResolvedValue({
      ok: true,
      handoff_code: "one-time",
      expires_in: 60,
    });
    renderLogin(HANDOFF + encodeURIComponent("omnigent://auth/callback") + PKCE);
    fireEvent.change(screen.getByLabelText(/username/i), { target: { value: "alice" } });
    fireEvent.change(screen.getByLabelText(/password/i), { target: { value: "pw" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    await waitFor(() => expect(hrefWrites).toEqual(["omnigent://auth/callback?code=one-time"]));
    expect(accountsApi.login).toHaveBeenCalledWith({
      username: "alice",
      password: "pw", // pragma: allowlist secret
      ...HANDOFF_FIELDS,
    });
  });

  it.each([
    PKCE,
    encodeURIComponent("https://evil.example/cb") + PKCE,
    encodeURIComponent("javascript:alert(1)") + PKCE,
    encodeURIComponent("omnigent-evil://auth/callback") + PKCE,
    APP_LINK,
    `${APP_LINK}&code_challenge=${CHALLENGE}`,
    `${APP_LINK}&code_challenge=${CHALLENGE}&code_challenge_method=plain`,
    `${APP_LINK}&code_challenge=short&code_challenge_method=S256`,
  ])("refuses to sign in for the link %j", async (link) => {
    stubPasskeys(() => Promise.resolve(ASSERTION));
    renderLogin(HANDOFF + link);
    expect(await screen.findByRole("alert")).toHaveTextContent(/isn't valid/);
    fireEvent.change(screen.getByLabelText(/username/i), { target: { value: "alice" } });
    fireEvent.change(screen.getByLabelText(/password/i), { target: { value: "pw" } });
    const signIn = screen.getByRole("button", { name: /sign in/i });
    expect(signIn).toBeDisabled();
    fireEvent.submit(signIn.closest("form")!);
    expect(screen.queryByRole("button", { name: "Sign in with passkey" })).toBeNull();
    expect(accountsApi.login).not.toHaveBeenCalled();
    expect(accountsApi.beginPasskeyLogin).not.toHaveBeenCalled();
    expect(hrefWrites).toHaveLength(0);
  });
});
