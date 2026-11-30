import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { authenticatedFetch } from "@/lib/identity";
import { apiErrorFromResponse } from "@/lib/sessionsApi";

export const SUBSCRIPTION_CREDENTIAL_KINDS = ["claude", "codex", "antigravity"] as const;
export const API_KEY_CREDENTIAL_KINDS = ["anthropic", "openai", "gemini"] as const;
export type CredentialKind =
  (typeof SUBSCRIPTION_CREDENTIAL_KINDS)[number] | (typeof API_KEY_CREDENTIAL_KINDS)[number];

export function isApiKeyKind(kind: CredentialKind): boolean {
  return (API_KEY_CREDENTIAL_KINDS as readonly string[]).includes(kind);
}

/** Non-secret status of one credential. The server never returns secret values. */
export interface CredentialStatus {
  connected: boolean;
  version?: number;
  access_expires_at?: number | null;
  auth_kind?: string;
  /** The server's background refresh found the login dead; the user must enroll again. */
  needs_reauth?: boolean;
  account_label?: string | null;
  key_hint?: string | null;
  base_url?: string | null;
}

export interface CredentialsReport {
  harnesses: Record<string, CredentialStatus>;
  api_keys: Record<string, CredentialStatus>;
}

const QUERY_KEY = ["harness-credentials"] as const;
const PATH = "/v1/credentials/harnesses";

/** `null` data means the server has no credential store configured (404). */
export function useHarnessCredentials() {
  return useQuery({
    queryKey: QUERY_KEY,
    queryFn: async ({ signal }): Promise<CredentialsReport | null> => {
      const res = await authenticatedFetch(PATH, { signal });
      if (res.status === 404) return null;
      if (!res.ok) throw await apiErrorFromResponse(res);
      return res.json();
    },
    retry: false,
  });
}

/** Parse pasted/uploaded text into the API payload for `kind` (throws a user-facing Error). */
export function buildCredentialPayload(
  kind: CredentialKind,
  text: string,
  baseUrl?: string,
): Record<string, unknown> {
  const trimmed = text.trim();
  if (!trimmed) throw new Error("Paste a credential or choose a file.");
  if (kind === "claude" && trimmed.startsWith("sk-ant-oat01-")) {
    // A bare long-lived token from `claude setup-token`.
    if (/\s/.test(trimmed)) throw new Error("A setup token is a single token without spaces.");
    return { setup_token: trimmed };
  }
  if (!isApiKeyKind(kind)) {
    let parsed: unknown;
    try {
      parsed = JSON.parse(trimmed);
    } catch {
      throw new Error("This must be the JSON login file written by the CLI.");
    }
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
      throw new Error("This must be a JSON object.");
    }
    return parsed as Record<string, unknown>;
  }
  if (/\s/.test(trimmed)) throw new Error("An API key is a single token without spaces.");
  const url = baseUrl?.trim();
  return url ? { api_key: trimmed, base_url: url } : { api_key: trimmed };
}

export function useSaveCredential() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async (input: { kind: CredentialKind; payload: Record<string, unknown> }) => {
      const res = await authenticatedFetch(`${PATH}/${input.kind}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ payload: input.payload }),
      });
      if (!res.ok) throw await apiErrorFromResponse(res);
    },
    onSuccess: () => client.invalidateQueries({ queryKey: QUERY_KEY }),
  });
}

export function useRevokeCredential() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async (kind: CredentialKind) => {
      const res = await authenticatedFetch(`${PATH}/${kind}`, { method: "DELETE" });
      if (!res.ok) throw await apiErrorFromResponse(res);
    },
    onSuccess: () => client.invalidateQueries({ queryKey: QUERY_KEY }),
  });
}
