/**
 * Browser WebAuthn helpers built directly on `navigator.credentials.create` and `.get`.
 *
 * Converts base64url challenge/credential fields between server JSON payloads
 * and browser ArrayBuffers with no third-party WebAuthn client dependency.
 */

export function base64UrlToBuffer(value: string): ArrayBuffer {
  const padded =
    value.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - (value.length % 4)) % 4);
  const binary = atob(padded);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes.buffer;
}

export function bufferToBase64Url(buffer: ArrayBuffer | ArrayBufferView): string {
  const bytes =
    buffer instanceof ArrayBuffer
      ? new Uint8Array(buffer)
      : new Uint8Array(buffer.buffer, buffer.byteOffset, buffer.byteLength);
  let binary = "";
  for (let i = 0; i < bytes.length; i += 1) {
    binary += String.fromCharCode(bytes[i]!);
  }
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}

export function isWebAuthnSupported(): boolean {
  return (
    typeof navigator !== "undefined" &&
    typeof navigator.credentials !== "undefined" &&
    typeof navigator.credentials.create === "function" &&
    typeof navigator.credentials.get === "function"
  );
}

interface ServerCredentialDescriptor {
  id: string;
  type: PublicKeyCredentialType;
  transports?: AuthenticatorTransport[];
}

export interface ServerRegistrationOptions {
  rp: PublicKeyCredentialRpEntity;
  user: { id: string; name: string; displayName: string };
  challenge: string;
  pubKeyCredParams: PublicKeyCredentialParameters[];
  timeout?: number;
  excludeCredentials?: ServerCredentialDescriptor[];
  authenticatorSelection?: AuthenticatorSelectionCriteria;
  attestation?: AttestationConveyancePreference;
}

export interface ServerAuthenticationOptions {
  challenge: string;
  rpId?: string;
  timeout?: number;
  allowCredentials?: ServerCredentialDescriptor[];
  userVerification?: UserVerificationRequirement;
}

export interface SerializedRegistrationCredential {
  id: string;
  rawId: string;
  type: string;
  response: {
    clientDataJSON: string;
    attestationObject: string;
    transports?: string[];
  };
}

export interface SerializedAuthenticationCredential {
  id: string;
  rawId: string;
  type: string;
  response: {
    clientDataJSON: string;
    authenticatorData: string;
    signature: string;
    userHandle?: string | null;
  };
}

export async function createPasskeyCredential(
  serverOptions: ServerRegistrationOptions,
): Promise<SerializedRegistrationCredential> {
  if (!isWebAuthnSupported()) {
    throw new Error("Passkeys (WebAuthn) are not supported in this browser");
  }
  const publicKey: PublicKeyCredentialCreationOptions = {
    rp: serverOptions.rp,
    user: {
      id: base64UrlToBuffer(serverOptions.user.id),
      name: serverOptions.user.name,
      displayName: serverOptions.user.displayName,
    },
    challenge: base64UrlToBuffer(serverOptions.challenge),
    pubKeyCredParams: serverOptions.pubKeyCredParams,
    timeout: serverOptions.timeout,
    attestation: serverOptions.attestation,
    authenticatorSelection: serverOptions.authenticatorSelection,
    excludeCredentials: serverOptions.excludeCredentials?.map((cred) => ({
      ...cred,
      id: base64UrlToBuffer(cred.id),
    })),
  };

  const credential = (await navigator.credentials.create({
    publicKey,
  })) as PublicKeyCredential | null;
  if (!credential) {
    throw new Error("Passkey registration was cancelled");
  }
  const response = credential.response as AuthenticatorAttestationResponse;
  const transports =
    typeof response.getTransports === "function" ? response.getTransports() : undefined;
  return {
    id: credential.id,
    rawId: bufferToBase64Url(credential.rawId),
    type: credential.type,
    response: {
      clientDataJSON: bufferToBase64Url(response.clientDataJSON),
      attestationObject: bufferToBase64Url(response.attestationObject),
      ...(transports ? { transports } : {}),
    },
  };
}

export async function getPasskeyAssertion(
  serverOptions: ServerAuthenticationOptions,
): Promise<SerializedAuthenticationCredential> {
  if (!isWebAuthnSupported()) {
    throw new Error("Passkeys (WebAuthn) are not supported in this browser");
  }
  const publicKey: PublicKeyCredentialRequestOptions = {
    challenge: base64UrlToBuffer(serverOptions.challenge),
    rpId: serverOptions.rpId,
    timeout: serverOptions.timeout,
    userVerification: serverOptions.userVerification ?? "required",
    allowCredentials: serverOptions.allowCredentials?.map((cred) => ({
      ...cred,
      id: base64UrlToBuffer(cred.id),
    })),
  };

  const credential = (await navigator.credentials.get({
    publicKey,
  })) as PublicKeyCredential | null;
  if (!credential) {
    throw new Error("Passkey verification was cancelled");
  }
  const response = credential.response as AuthenticatorAssertionResponse;
  return {
    id: credential.id,
    rawId: bufferToBase64Url(credential.rawId),
    type: credential.type,
    response: {
      clientDataJSON: bufferToBase64Url(response.clientDataJSON),
      authenticatorData: bufferToBase64Url(response.authenticatorData),
      signature: bufferToBase64Url(response.signature),
      ...(response.userHandle ? { userHandle: bufferToBase64Url(response.userHandle) } : {}),
    },
  };
}
