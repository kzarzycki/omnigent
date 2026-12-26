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

/** Copy of `obj` without `undefined`/`null` members (Android Credential Manager and password-manager shims choke on them). */
function compact<T extends object>(obj: T): T {
  return Object.fromEntries(
    Object.entries(obj).filter(([, v]) => v !== undefined && v !== null),
  ) as T;
}

interface JsonParsers {
  parseCreationOptionsFromJSON?: (json: unknown) => PublicKeyCredentialCreationOptions;
  parseRequestOptionsFromJSON?: (json: unknown) => PublicKeyCredentialRequestOptions;
}

function nativeParsers(): JsonParsers {
  return (typeof PublicKeyCredential !== "undefined" ? PublicKeyCredential : {}) as JsonParsers;
}

function toDescriptors(creds: ServerCredentialDescriptor[]): PublicKeyCredentialDescriptor[] {
  return creds.map((cred) => compact({ ...cred, id: base64UrlToBuffer(cred.id) }));
}

/** Build creation options with no `undefined` keys; prefers the native WebAuthn L3 JSON parser. */
export function buildCreationOptions(
  serverOptions: ServerRegistrationOptions,
): PublicKeyCredentialCreationOptions {
  const json = compact({
    ...serverOptions,
    excludeCredentials: serverOptions.excludeCredentials?.length
      ? serverOptions.excludeCredentials
      : undefined,
  });
  const native = nativeParsers().parseCreationOptionsFromJSON;
  if (typeof native === "function") {
    try {
      return native.call(PublicKeyCredential, json);
    } catch {
      // fall through to the manual conversion
    }
  }
  return compact({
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
    excludeCredentials: serverOptions.excludeCredentials?.length
      ? toDescriptors(serverOptions.excludeCredentials)
      : undefined,
  });
}

/** Build request options with no `undefined` keys; prefers the native WebAuthn L3 JSON parser. */
export function buildRequestOptions(
  serverOptions: ServerAuthenticationOptions,
): PublicKeyCredentialRequestOptions {
  const userVerification = serverOptions.userVerification ?? "required";
  const json = compact({
    ...serverOptions,
    userVerification,
    allowCredentials: serverOptions.allowCredentials?.length
      ? serverOptions.allowCredentials
      : undefined,
  });
  const native = nativeParsers().parseRequestOptionsFromJSON;
  if (typeof native === "function") {
    try {
      return native.call(PublicKeyCredential, json);
    } catch {
      // fall through to the manual conversion
    }
  }
  return compact({
    challenge: base64UrlToBuffer(serverOptions.challenge),
    rpId: serverOptions.rpId,
    timeout: serverOptions.timeout,
    userVerification,
    allowCredentials: serverOptions.allowCredentials?.length
      ? toDescriptors(serverOptions.allowCredentials)
      : undefined,
  });
}

export async function createPasskeyCredential(
  serverOptions: ServerRegistrationOptions,
): Promise<SerializedRegistrationCredential> {
  if (!isWebAuthnSupported()) {
    throw new Error("Passkeys (WebAuthn) are not supported in this browser");
  }
  const publicKey = buildCreationOptions(serverOptions);

  const credential = (await navigator.credentials.create({
    publicKey,
  })) as PublicKeyCredential | null;
  if (!credential) {
    throw new Error("Passkey registration was cancelled");
  }
  const response = credential.response as AuthenticatorAttestationResponse;
  let transports: string[] | undefined;
  try {
    transports =
      typeof response.getTransports === "function" ? response.getTransports() : undefined;
  } catch {
    transports = undefined;
  }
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

/** Whether the browser can offer passkeys in a username field's autofill (conditional UI). */
export async function isPasskeyAutofillSupported(): Promise<boolean> {
  if (!isWebAuthnSupported() || typeof PublicKeyCredential === "undefined") return false;
  try {
    return (await PublicKeyCredential.isConditionalMediationAvailable?.()) ?? false;
  } catch {
    return false;
  }
}

export async function getPasskeyAssertion(
  serverOptions: ServerAuthenticationOptions,
  request: Pick<CredentialRequestOptions, "mediation" | "signal"> = {},
): Promise<SerializedAuthenticationCredential> {
  if (!isWebAuthnSupported()) {
    throw new Error("Passkeys (WebAuthn) are not supported in this browser");
  }
  const publicKey = buildRequestOptions(serverOptions);

  const credential = (await navigator.credentials.get({
    ...request,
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

export type PasskeyStep = "begin" | "create" | "finish" | "proof";

export class PasskeyStepError extends Error {
  readonly step: PasskeyStep;
  override readonly cause: unknown;
  constructor(step: PasskeyStep, cause: unknown) {
    const name = cause instanceof Error ? cause.name : "Error";
    const message = cause instanceof Error ? cause.message : String(cause);
    super(`${stepLabel(step)} failed (${name}: ${message})`);
    this.name = "PasskeyStepError";
    this.step = step;
    this.cause = cause;
  }
}

function stepLabel(step: PasskeyStep): string {
  switch (step) {
    case "begin":
      return "Starting enrolment";
    case "proof":
      return "Confirming with an existing passkey";
    case "create":
      return "Creating the passkey on this device";
    case "finish":
      return "Saving the passkey on the server";
  }
}

/** Whether the page runs in an Android app's WebView, which marks its User-Agent with `; wv`. */
function isAndroidWebView(): boolean {
  return typeof navigator !== "undefined" && /Android.*;\s*wv\)/.test(navigator.userAgent);
}

/** Friendly recovery advice for browser/authenticator errors raised during `navigator.credentials.*`. */
export function passkeyRecoveryHint(step: PasskeyStep, cause: unknown): string | null {
  if (step !== "create" && step !== "proof") return null;
  const name = cause instanceof Error ? cause.name : "";
  const message = cause instanceof Error ? cause.message : "";
  if (name === "NotAllowedError") {
    return "The request was cancelled or timed out. Try again and approve the prompt.";
  }
  if (name === "InvalidStateError") {
    return "A passkey for this account already exists on this device. Use a different authenticator or remove the old one.";
  }
  const noWebAuthnService = /web authentication service/i.test(message);
  // No provider setting helps: the WebView refuses before it asks one.
  if (noWebAuthnService && isAndroidWebView()) {
    return "This app's built-in browser can use passkeys only when the server is set up for the app on port 443. Open this server in Chrome and add the passkey there, or update the app, which then opens Chrome for you.";
  }
  if (name === "UnknownError" || name === "NotSupportedError" || noWebAuthnService) {
    return "Your device's passkey provider could not complete the request. Retry; if it keeps failing, check Android Settings → Passwords & passkeys (or your password manager's passkey setting), pick a provider, or use the device's built-in passkey.";
  }
  return null;
}
