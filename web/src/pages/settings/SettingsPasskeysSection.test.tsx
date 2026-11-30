import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SettingsPasskeysSection } from "./SettingsPasskeysSection";

const api = vi.hoisted(() => ({
  beginPasskeyEnrolment: vi.fn(),
  createAddPasskeyProofChallenge: vi.fn(),
  deletePasskey: vi.fn(),
  finishPasskeyEnrolment: vi.fn(),
  listPasskeys: vi.fn(),
}));
vi.mock("@/lib/approvalsApi", () => api);
vi.mock("@/lib/routing", () => ({
  Link: ({ children }: { children: React.ReactNode }) => <a href="/grants">{children}</a>,
}));
vi.mock("@/lib/webauthn", () => ({
  createPasskeyCredential: vi.fn().mockResolvedValue({ id: "new" }),
  getPasskeyAssertion: vi.fn(),
  isWebAuthnSupported: () => true,
  passkeyRecoveryHint: () => null,
  PasskeyStepError: class extends Error {},
}));

const EXISTING = {
  id: "pk1",
  name: "Mac",
  transports: [],
  created_at: 1,
  last_used_at: null,
};

beforeEach(() => {
  Object.values(api).forEach((m) => m.mockReset());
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
  it("defaults to account password and skips the passkey proof challenge", async () => {
    render(<SettingsPasskeysSection />);
    const pw = await screen.findByLabelText("Account password");
    fireEvent.change(pw, { target: { value: "hunter2" } });
    fireEvent.click(screen.getByRole("button", { name: /Enrol passkey/ }));
    await waitFor(() => expect(api.finishPasskeyEnrolment).toHaveBeenCalled());
    expect(api.beginPasskeyEnrolment).toHaveBeenCalledWith({
      name: "Passkey",
      password: "hunter2",
    });
    expect(api.createAddPasskeyProofChallenge).not.toHaveBeenCalled();
  });

  it("offers the existing-passkey step-up as the alternative", async () => {
    render(<SettingsPasskeysSection />);
    await screen.findByLabelText("Account password");
    fireEvent.click(screen.getByRole("radio", { name: "Existing passkey" }));
    expect(screen.getByText(/Step 1: Verify with an existing passkey/)).toBeTruthy();
    expect(screen.queryByLabelText("Account password")).toBeNull();
  });
});
