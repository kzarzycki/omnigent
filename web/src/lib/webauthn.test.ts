import { afterEach, describe, expect, it, vi } from "vitest";
import {
  buildCreationOptions,
  buildRequestOptions,
  getPasskeyAssertion,
  isPasskeyAutofillSupported,
  passkeyRecoveryHint,
  type ServerRegistrationOptions,
} from "./webauthn";

const reg: ServerRegistrationOptions = {
  rp: { id: "example.com", name: "Omnigent" },
  user: { id: "dXNlcg", name: "u", displayName: "u" },
  challenge: "Y2hhbGw",
  pubKeyCredParams: [{ type: "public-key", alg: -7 }],
  excludeCredentials: [],
};

afterEach(() => vi.unstubAllGlobals());

describe("webauthn option building", () => {
  it("omits undefined keys and empty excludeCredentials in the fallback", () => {
    vi.stubGlobal("PublicKeyCredential", {});
    const opts = buildCreationOptions(reg);
    expect(Object.keys(opts)).not.toContain("timeout");
    expect(Object.keys(opts)).not.toContain("attestation");
    expect(Object.keys(opts)).not.toContain("authenticatorSelection");
    expect(Object.keys(opts)).not.toContain("excludeCredentials");
    expect(Object.values(opts)).not.toContain(undefined);
  });

  it("prefers the native JSON parser and strips empty fields before calling it", () => {
    const parse = vi.fn(() => ({ native: true }));
    vi.stubGlobal("PublicKeyCredential", { parseCreationOptionsFromJSON: parse });
    expect(buildCreationOptions(reg)).toEqual({ native: true });
    const arg = (parse.mock.calls[0] as unknown[])[0] as Record<string, unknown>;
    expect("excludeCredentials" in arg).toBe(false);
  });

  it("falls back when the native parser throws", () => {
    vi.stubGlobal("PublicKeyCredential", {
      parseCreationOptionsFromJSON: () => {
        throw new Error("boom");
      },
    });
    expect(buildCreationOptions(reg).challenge).toBeInstanceOf(ArrayBuffer);
  });

  it("builds request options without undefined keys", () => {
    vi.stubGlobal("PublicKeyCredential", {});
    const opts = buildRequestOptions({ challenge: "Y2hhbGw" });
    expect(Object.keys(opts).sort()).toEqual(["challenge", "userVerification"]);
  });
});

describe("passkey autofill", () => {
  function stubBrowser(isConditionalMediationAvailable?: () => Promise<boolean>) {
    const get = vi.fn().mockResolvedValue({
      id: "cred",
      rawId: new Uint8Array([1]).buffer,
      type: "public-key",
      response: {
        clientDataJSON: new Uint8Array([2]).buffer,
        authenticatorData: new Uint8Array([3]).buffer,
        signature: new Uint8Array([4]).buffer,
        userHandle: null,
      },
    });
    vi.stubGlobal("navigator", { credentials: { create: vi.fn(), get } });
    vi.stubGlobal("PublicKeyCredential", { isConditionalMediationAvailable });
    return get;
  }

  it("follows the browser's answer, and is off when it has none", async () => {
    stubBrowser(() => Promise.resolve(true));
    expect(await isPasskeyAutofillSupported()).toBe(true);
    stubBrowser(() => Promise.resolve(false));
    expect(await isPasskeyAutofillSupported()).toBe(false);
    stubBrowser(() => Promise.reject(new Error("blocked")));
    expect(await isPasskeyAutofillSupported()).toBe(false);
    stubBrowser(undefined);
    expect(await isPasskeyAutofillSupported()).toBe(false);
    vi.unstubAllGlobals();
    expect(await isPasskeyAutofillSupported()).toBe(false);
  });

  it("passes mediation and the abort signal to the browser beside the options", async () => {
    const get = stubBrowser();
    const { signal } = new AbortController();
    const assertion = await getPasskeyAssertion(
      { challenge: "Y2hhbGw" },
      { mediation: "conditional", signal },
    );
    expect(get).toHaveBeenCalledWith({
      mediation: "conditional",
      signal,
      publicKey: expect.objectContaining({ userVerification: "required" }),
    });
    expect(assertion.response).toEqual({
      clientDataJSON: "Ag",
      authenticatorData: "Aw",
      signature: "BA",
    });
  });
});

describe("passkeyRecoveryHint", () => {
  it("hints for UnknownError at create", () => {
    const e = new Error("Error connecting to Web Authentication service.");
    e.name = "UnknownError";
    expect(passkeyRecoveryHint("create", e)).toMatch(/Passwords & passkeys/);
  });

  const ANDROID_CHROME =
    "Mozilla/5.0 (Linux; Android 16; Pixel 9) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Mobile Safari/537.36";
  const ANDROID_WEBVIEW = ANDROID_CHROME.replace("Pixel 9)", "Pixel 9 Build/BP3A; wv)").replace(
    "Chrome/",
    "Version/4.0 Chrome/",
  );
  const refused = (name: string, message = "Error connecting to Web Authentication service.") =>
    Object.assign(new Error(message), { name });

  it.each(["NotSupportedError", "UnknownError"])(
    "sends an Android WebView that can't reach WebAuthn to Chrome (%s)",
    (name) => {
      vi.stubGlobal("navigator", { userAgent: ANDROID_WEBVIEW });
      for (const step of ["create", "proof"] as const) {
        const hint = passkeyRecoveryHint(step, refused(name));
        expect(hint).toMatch(/Open this server in Chrome/);
        expect(hint).not.toMatch(/Passwords & passkeys/);
      }
    },
  );

  it.each([
    ["Chrome on Android", ANDROID_CHROME],
    ["a desktop browser", "Mozilla/5.0 (X11; Linux x86_64) Chrome/143.0.0.0 Safari/537.36"],
  ])("keeps the provider advice in %s", (_browser, userAgent) => {
    vi.stubGlobal("navigator", { userAgent });
    expect(passkeyRecoveryHint("create", refused("NotSupportedError"))).toMatch(
      /Passwords & passkeys/,
    );
  });

  it("keeps the other hints in an Android WebView", () => {
    vi.stubGlobal("navigator", { userAgent: ANDROID_WEBVIEW });
    expect(passkeyRecoveryHint("create", refused("NotAllowedError", "x"))).toMatch(/cancelled/);
    expect(passkeyRecoveryHint("create", refused("InvalidStateError", "x"))).toMatch(
      /already exists/,
    );
    expect(passkeyRecoveryHint("create", refused("NotSupportedError", "No algorithm"))).toMatch(
      /Passwords & passkeys/,
    );
  });

  it("gives no hint for server steps", () => {
    expect(passkeyRecoveryHint("finish", new Error("x"))).toBeNull();
  });
});
