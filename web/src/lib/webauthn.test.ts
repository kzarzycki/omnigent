import { afterEach, describe, expect, it, vi } from "vitest";
import {
  buildCreationOptions,
  buildRequestOptions,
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

describe("passkeyRecoveryHint", () => {
  it("hints for UnknownError at create", () => {
    const e = new Error("Error connecting to Web Authentication service.");
    e.name = "UnknownError";
    expect(passkeyRecoveryHint("create", e)).toMatch(/Passwords & passkeys/);
  });
  it("gives no hint for server steps", () => {
    expect(passkeyRecoveryHint("finish", new Error("x"))).toBeNull();
  });
});
