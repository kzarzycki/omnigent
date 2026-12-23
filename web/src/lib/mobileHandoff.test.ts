import { describe, expect, it } from "vitest";
import { handoffUrl, readMobileHandoff } from "./mobileHandoff";

function redirectFor(redirect: string): string | null | undefined {
  return readMobileHandoff(new URLSearchParams({ mobile_handoff: "1", redirect_uri: redirect }))
    ?.redirectUri;
}

describe("readMobileHandoff", () => {
  it("is null for an ordinary login", () => {
    expect(readMobileHandoff(new URLSearchParams("redirect_uri=omnigent://auth/callback"))).toBe(
      null,
    );
    expect(readMobileHandoff(new URLSearchParams("mobile_handoff=0"))).toBe(null);
  });

  it.each([
    "omnigent://auth/callback",
    "omnigent://auth",
    "omnigent://host.example:6767/auth/callback?state=a.b-c_d%20e&x=1",
  ])("accepts the app link %s", (redirect) => {
    expect(redirectFor(redirect)).toBe(redirect);
  });

  it.each([
    "",
    "omnigent:",
    "omnigent://",
    "omnigent:/auth/callback",
    "omnigent:auth",
    "omnigents://auth/callback",
    "https://evil.example/omnigent://auth/callback",
    "https://evil.example",
    "javascript:alert(1)//omnigent://auth",
    "intent://auth#Intent;scheme=omnigent;end",
    " omnigent://auth/callback",
    "omnigent://auth/callback\n",
    "omnigent://user@auth/callback",
    "omnigent://auth\\callback",
    "omnigent://auth/callback#fragment",
    "omnigent://auth/callback?code=planted",
    "omnigent://auth/callback?a=1&%63ode=planted",
  ])("refuses %j", (redirect) => {
    expect(redirectFor(redirect)).toBe(null);
  });
});

describe("handoffUrl", () => {
  it("adds the code, keeping the app's own query", () => {
    expect(handoffUrl("omnigent://auth/callback", "a+b")).toBe(
      "omnigent://auth/callback?code=a%2Bb",
    );
    expect(handoffUrl("omnigent://auth/callback?state=x", "c")).toBe(
      "omnigent://auth/callback?state=x&code=c",
    );
  });
});
