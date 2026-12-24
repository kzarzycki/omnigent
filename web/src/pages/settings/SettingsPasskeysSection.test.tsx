import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SettingsPasskeysSection } from "./SettingsPasskeysSection";

const api = vi.hoisted(() => ({
  beginPasskeyEnrolment: vi.fn(),
  deletePasskey: vi.fn(),
  finishPasskeyEnrolment: vi.fn(),
  listPasskeys: vi.fn(),
}));
const reauth = vi.hoisted(() => ({
  forgetReturnedReauth: vi.fn(),
  goToSignIn: vi.fn(),
  proveWithPasskey: vi.fn(),
  proveWithPassword: vi.fn(),
  proveWithSignIn: vi.fn(),
  returnedReauth: vi.fn(),
  startSignIn: vi.fn(),
}));
vi.mock("@/lib/approvalsApi", () => api);
vi.mock("@/lib/reauth", () => reauth);
vi.mock("@/lib/routing", () => ({
  Link: ({ children }: { children: React.ReactNode }) => <a href="/grants">{children}</a>,
}));
vi.mock("@/lib/webauthn", () => ({
  createPasskeyCredential: vi.fn().mockResolvedValue({ id: "new" }),
  isWebAuthnSupported: () => true,
  passkeyRecoveryHint: () => null,
  PasskeyStepError: class extends Error {},
}));

const ENROL = { purpose: "passkey_enrol" };
const EXISTING = {
  id: "pk1",
  name: "Mac",
  transports: [],
  created_at: 1,
  last_used_at: null,
};

beforeEach(() => {
  [...Object.values(api), ...Object.values(reauth)].forEach((m) => m.mockReset());
  reauth.returnedReauth.mockReturnValue(null);
  reauth.proveWithPasskey.mockResolvedValue("proof_passkey");
  reauth.proveWithPassword.mockResolvedValue("proof_password");
  reauth.proveWithSignIn.mockResolvedValue("proof_sign_in");
  api.listPasskeys.mockResolvedValue({
    data: [EXISTING],
    first_enrolment_method: "password",
    additional_password_allowed: true,
  });
  api.beginPasskeyEnrolment.mockResolvedValue({ challenge_id: "c", options: {} });
  api.finishPasskeyEnrolment.mockResolvedValue({
    passkey: { ...EXISTING, id: "pk2", name: "Pixel" },
  });
});
afterEach(cleanup);

describe("SettingsPasskeysSection add another passkey", () => {
  it("defaults to account password and asks for no passkey", async () => {
    render(<SettingsPasskeysSection />);
    const pw = await screen.findByLabelText("Account password");
    fireEvent.change(pw, { target: { value: "hunter2" } });
    fireEvent.click(screen.getByRole("button", { name: /Enrol passkey/ }));
    await waitFor(() => expect(api.finishPasskeyEnrolment).toHaveBeenCalled());
    expect(reauth.proveWithPassword).toHaveBeenCalledWith(ENROL, "hunter2");
    expect(api.beginPasskeyEnrolment).toHaveBeenCalledWith({
      name: "Passkey",
      reauth_proof: "proof_password",
    });
    expect(reauth.proveWithPasskey).not.toHaveBeenCalled();
  });

  it("offers the existing-passkey step-up as the alternative", async () => {
    render(<SettingsPasskeysSection />);
    await screen.findByLabelText("Account password");
    fireEvent.click(screen.getByRole("radio", { name: "Existing passkey" }));
    expect(screen.getByText(/Step 1: Verify with an existing passkey/)).toBeTruthy();
    expect(screen.queryByLabelText("Account password")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Enrol passkey/ }));
    await waitFor(() => expect(api.finishPasskeyEnrolment).toHaveBeenCalled());
    expect(reauth.proveWithPasskey).toHaveBeenCalledWith(ENROL);
    expect(api.beginPasskeyEnrolment).toHaveBeenCalledWith({
      name: "Passkey",
      reauth_proof: "proof_passkey",
    });
  });

  it("enrols a first passkey with a one-time code where the account has no password", async () => {
    api.listPasskeys.mockResolvedValue({ data: [], first_enrolment_method: "enrolment_code" });
    render(<SettingsPasskeysSection />);
    fireEvent.change(await screen.findByLabelText("One-time enrolment code"), {
      target: { value: " code-1 " },
    });
    fireEvent.click(screen.getByRole("button", { name: /Enrol passkey/ }));
    await waitFor(() => expect(api.finishPasskeyEnrolment).toHaveBeenCalled());
    expect(api.beginPasskeyEnrolment).toHaveBeenCalledWith({
      name: "Passkey",
      enrolment_code: "code-1",
    });
  });
});

describe("SettingsPasskeysSection SSO step-up", () => {
  it("adds a passkey on a passwordless OIDC account by signing in again", async () => {
    api.listPasskeys.mockResolvedValue({
      data: [EXISTING],
      first_enrolment_method: "enrolment_code",
      additional_password_allowed: false,
      oidc_step_up_allowed: true,
    });
    reauth.startSignIn.mockResolvedValue("/auth/login?reauth_challenge=reauth_1");
    render(<SettingsPasskeysSection />);
    const sso = await screen.findByRole("radio", { name: "Sign in again" });
    expect(sso.getAttribute("aria-checked")).toBe("true");
    expect(screen.queryByRole("radio", { name: "Account password" })).toBeNull();
    fireEvent.change(screen.getByLabelText("Passkey label"), { target: { value: "Pixel" } });
    fireEvent.click(screen.getByRole("button", { name: /Enrol passkey/ }));
    await waitFor(() =>
      expect(reauth.goToSignIn).toHaveBeenCalledWith("/auth/login?reauth_challenge=reauth_1"),
    );
    expect(reauth.startSignIn).toHaveBeenCalledWith({ ...ENROL, name: "Pixel" });
    expect(api.beginPasskeyEnrolment).not.toHaveBeenCalled();
  });

  it("finishes the enrolment with the step-up after coming back from sign-in", async () => {
    api.listPasskeys.mockResolvedValue({
      data: [],
      first_enrolment_method: "enrolment_code",
      additional_password_allowed: false,
      oidc_step_up_allowed: true,
    });
    reauth.returnedReauth.mockReturnValue({
      challengeId: "reauth_9",
      pending: { ...ENROL, name: "Pixel" },
    });
    render(<SettingsPasskeysSection />);
    await waitFor(() => expect(reauth.forgetReturnedReauth).toHaveBeenCalledWith("reauth_9"));
    fireEvent.click(await screen.findByRole("button", { name: /Finish adding passkey/ }));
    await waitFor(() => expect(api.finishPasskeyEnrolment).toHaveBeenCalled());
    expect(api.beginPasskeyEnrolment).toHaveBeenCalledWith({
      name: "Pixel",
      reauth_proof: "proof_sign_in",
    });
    expect(reauth.proveWithSignIn).toHaveBeenCalledWith("reauth_9");
  });
});
