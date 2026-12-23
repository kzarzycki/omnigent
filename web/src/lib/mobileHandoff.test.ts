import { describe, expect, it } from "vitest";
import { handoffUrl, readMobileHandoff } from "./mobileHandoff";

const CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"; // pragma: allowlist secret
const LINK = {
  mobile_handoff: "1",
  redirect_uri: "omnigent://auth/callback",
  code_challenge: CHALLENGE,
  code_challenge_method: "S256",
};

function handoffFor(link: Partial<typeof LINK>) {
  return readMobileHandoff(new URLSearchParams(link));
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
    expect(handoffFor({ ...LINK, redirect_uri: redirect })).toEqual({
      redirectUri: redirect,
      loginFields: {
        mobile_handoff: true,
        code_challenge: CHALLENGE,
        code_challenge_method: "S256",
      },
    });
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
  ])("refuses the redirect %j", (redirect) => {
    expect(handoffFor({ ...LINK, redirect_uri: redirect })).toBe("invalid");
  });

  it.each(["", CHALLENGE.slice(1), `${CHALLENGE}=`, `${CHALLENGE}\n`, `+${CHALLENGE.slice(1)}`])(
    "refuses the challenge %j",
    (challenge) => {
      expect(handoffFor({ ...LINK, code_challenge: challenge })).toBe("invalid");
    },
  );

  it.each(["", "plain", "s256"])("refuses the challenge method %j", (method) => {
    expect(handoffFor({ ...LINK, code_challenge_method: method })).toBe("invalid");
  });

  it("refuses a link that leaves out any part", () => {
    for (const part of ["redirect_uri", "code_challenge", "code_challenge_method"] as const) {
      const { [part]: _omitted, ...rest } = LINK;
      expect(handoffFor(rest)).toBe("invalid");
    }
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
