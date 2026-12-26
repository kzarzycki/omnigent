import { createHash } from "node:crypto";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  createPasskeyInTab,
  passkeyTabLink,
  proveInTab,
  readPasskeyTabRequest,
} from "./passkeyTab";
import type { SerializedRegistrationCredential, ServerRegistrationOptions } from "./webauthn";

const mockHostFetch = vi.hoisted(() => vi.fn());
vi.mock("./host", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  hostFetch: (...args: unknown[]) => mockHostFetch(...args),
}));

const OPTIONS: ServerRegistrationOptions = {
  rp: { id: "example.test", name: "Omnigent" },
  user: { id: "dXNlcg", name: "zoë@example.test", displayName: "Zoë" },
  challenge: "Y2hhbGw",
  pubKeyCredParams: [{ type: "public-key", alg: -7 }],
  excludeCredentials: [{ id: "b2xk", type: "public-key" }],
};
const CREDENTIAL: SerializedRegistrationCredential = {
  id: "bmV3",
  rawId: "bmV3",
  type: "public-key",
  response: { clientDataJSON: "e30", attestationObject: "o2M", transports: ["internal", "hybrid"] },
};
const S256_RE = /^[A-Za-z0-9_-]{43}$/;

const openBrowserTab = vi.fn<(url: string, state: string) => Promise<string | null>>();

beforeEach(() => {
  mockHostFetch.mockReset();
  openBrowserTab.mockReset();
  vi.stubGlobal("omnigentNative", { kind: "android", openBrowserTab });
});
afterEach(() => {
  vi.unstubAllGlobals();
  delete window.__OMNIGENT_BASE_PATH__;
});

describe("createPasskeyInTab", () => {
  it("hands the tab the options and returns the credential the tab made", async () => {
    window.__OMNIGENT_BASE_PATH__ = "/proxy/6767";
    let opened: URL | undefined;
    openBrowserTab.mockImplementation(async (url, state) => {
      opened = new URL(url);
      const request = readPasskeyTabRequest(opened.hash);
      expect(request).toEqual({ state, options: OPTIONS });
      return passkeyTabLink(state, CREDENTIAL);
    });

    expect(await createPasskeyInTab(OPTIONS)).toEqual(CREDENTIAL);
    expect(opened?.origin).toBe(window.location.origin);
    expect(opened?.pathname).toBe("/proxy/6767/create-passkey");
    // The server never sees the options in its logs.
    expect(opened?.search).toBe("");
    expect(openBrowserTab.mock.calls[0]![1]).toMatch(S256_RE);
  });

  it("uses a new state for each tab", async () => {
    openBrowserTab.mockImplementation(async (_url, state) => passkeyTabLink(state, CREDENTIAL));
    await createPasskeyInTab(OPTIONS);
    await createPasskeyInTab(OPTIONS);
    const [first, second] = openBrowserTab.mock.calls.map(([, state]) => state);
    expect(first).not.toBe(second);
  });

  it("fails when the tab was closed", async () => {
    openBrowserTab.mockResolvedValue(null);
    await expect(createPasskeyInTab(OPTIONS)).rejects.toThrow(/browser closed/);
  });

  it.each([
    ["another tab's state", () => passkeyTabLink("other", CREDENTIAL)],
    [
      "another link",
      (state: string) => passkeyTabLink(state, CREDENTIAL).replace("//auth/passkey", "//evil/x"),
    ],
  ])("refuses an answer with %s", async (_case, link) => {
    openBrowserTab.mockImplementation(async (_url, state) => link(state));
    await expect(createPasskeyInTab(OPTIONS)).rejects.toThrow(/something else/);
  });
});

describe("proveInTab", () => {
  it("opens the re-authentication page and redeems its code with the PKCE verifier", async () => {
    const sent: Record<string, Record<string, string>> = {};
    mockHostFetch.mockImplementation(async (path: string, init: RequestInit) => {
      sent[path] = JSON.parse(init.body as string);
      const reply = path.endsWith("begin")
        ? { url: "/auth/reauth?challenge=reauth_1" }
        : { proof: "proof_1" };
      return new Response(JSON.stringify(reply));
    });
    openBrowserTab.mockImplementation(
      async (_url, state) => `omnigent://auth/passkey?state=${state}&code=one-time`,
    );

    expect(await proveInTab({ purpose: "passkey_enrol" })).toBe("proof_1");

    const [url, state] = openBrowserTab.mock.calls[0]!;
    expect(url).toBe(`${window.location.origin}/auth/reauth?challenge=reauth_1`);
    const begin = sent["/auth/reauth/begin"]!;
    expect(begin).toMatchObject({
      purpose: "passkey_enrol",
      redirect_uri: `omnigent://auth/passkey?state=${state}`,
      code_challenge_method: "S256",
    });
    const exchange = sent["/auth/reauth/exchange"]!;
    expect(exchange.code).toBe("one-time");
    expect(createHash("sha256").update(exchange.code_verifier!).digest("base64url")).toBe(
      begin.code_challenge,
    );
  });
});

describe("readPasskeyTabRequest", () => {
  const encode = (value: unknown) => Buffer.from(JSON.stringify(value)).toString("base64url");
  it.each([
    ["nothing", ""],
    ["no options", "#state=s1"],
    ["no state", `#options=${encode(OPTIONS)}`],
    ["a state that would add to the app's link", `#state=a%26code%3Dx&options=${encode(OPTIONS)}`],
    ["options that aren't JSON", "#state=s1&options=%%%"],
    ["options without an account", `#state=s1&options=${encode({ challenge: "x", rp: {} })}`],
    ["null options", `#state=s1&options=${encode(null)}`],
  ])("refuses a link with %s", (_case, hash) => {
    expect(readPasskeyTabRequest(hash)).toBeNull();
  });
});
