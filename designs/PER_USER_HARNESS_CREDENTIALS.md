# Per-User Harness Credentials for Dynamic Execution Hosts

## 1. Problem

Dynamically spawned per-user execution hosts (Kubernetes Pods, Agent-Sandbox
Warm Pools, Docker/Compose containers, burst VMs, cloud sandboxes, etc.) start
with an empty `$HOME`, forcing users to manually authenticate each coding
harness (`claude`, `codex`, `antigravity`) inside every new host.

We need a **provider-agnostic**, per-user credential storage, brokering, and
materialization architecture that:

- Supports subscription-based logins (`claude`, `codex`, `antigravity`) and
  extends cleanly to provider API keys (`anthropic`, `openai`, `gemini`).
- Works identically across **every** dynamic host backend (Kubernetes,
  Docker/Compose, burst VMs, cloud sandboxes, and warm pools) — Kubernetes is
  only one example, never a hard dependency.
- Keeps long-lived refresh tokens and raw credentials out of container/VM
  specifications, orchestration secret stores (`etcd`, Compose files, VM user
  data), and environment variables.
- Prevents cross-user access and rotating refresh-token collisions across
  concurrent hosts for the same user, and supports immediate active revocation.

## 2. Reuse Audit of Existing Omnigent Primitives

| Existing Primitive | Location | What We Reuse | Gap Closed in Phase 1 |
| --- | --- | --- | --- |
| Encrypted `CredentialStore` (`connections` table) | `omnigent/stores/credential_store/sqlalchemy_store.py`, `omnigent/db/db_models.py` | PK `(workspace_id, user_id, provider, account_id)`, per-row encryption context, account-deletion cascade. **Zero DB schema changes.** | Atomic metadata conditional update & CAS secret update helpers for race-free leases and write-back. |
| `SecretCipher` port | `omnigent/stores/credential_store/secret_cipher.py`, `vault_cipher.py` | AWS KMS + HashiCorp Vault Transit behind one port. | Transparent KMS envelope encryption (`oskmsv2:` via `GenerateDataKey` + AES-256-GCM) to lift the 4,096 B `kms:Encrypt` limit for ~4.35 KB Codex payloads; `LocalKeySecretCipher` (`oslocalv1:`) for self-hosted deployments without KMS/Vault. |
| Launch-Token Host Credential Broker | `omnigent/server/routes/host_credentials.py`, `omnigent/stores/host_store.py` | `X-Omnigent-Host-Token` → `managed.user_id` constant-time SHA-256 lookup, expiry checks, `Cache-Control: no-store`. | Dedicated harness & API-key management + broker routes with access-token-only vending, refresh leases, and CAS write-back. |
| Host-Side Credential Materializer | `omnigent/git_credential_github.py`, `omnigent/host/databricks_credential.py`, `omnigent/host/identity_env.py` | `IS_SANDBOX=1` gate, `resolve_host_token()` (`OMNIGENT_HOST_TOKEN` or `OMNIGENT_HOST_TOKEN_FILE`), atomic `mkstemp(0o600)` + `os.replace`, periodic refresher thread. | Harness file materializer (`omnigent/host/harness_credentials.py`) + non-secret manifest for active revocation wiping without touching ambient user files. |

## 3. Empirical Harness Auth Profile

| Harness | Linux Path (`0600`) | Observed Size | Access Token TTL | Refresh Token Rotation | Works Access-Token-Only (No Refresh Token on Host Disk)? |
| --- | --- | --- | --- | --- | --- |
| **Claude** (`claude-native`) | `~/.claude/.credentials.json` (`claudeAiOauth`) | ~700 B | ~8 hours | **Yes (rotating)** | **Yes** — strip `refreshToken` and `refreshTokenExpiresAt`. |
| **Codex** (`codex-native`) | `~/.codex/auth.json` (`tokens`) | **~4,353 B** (>4 KB) | ~10 days | **Yes (rotating)** | **Yes** — set `"refresh_token": ""` (Codex's Rust JSON deserializer requires the field as a string, not omitted). |
| **Antigravity** (`agy` / `antigravity-native`) | `~/.gemini/antigravity-cli/antigravity-oauth-token` (`token`) | ~587 B | ~1 hour | **No (reusable)** | **Yes** — strip `token.refresh_token` and top-level `refresh_token`. |

## 4. Architecture

### 4.1 Storage & Encryption at Rest

**Zero DB schema changes.** Reuse `SqlConnection` (`connections` table) keyed
by `(workspace_id, user_id, provider, account_id)`:

- Subscription credentials: `provider = "harness:claude" | "harness:codex" | "harness:antigravity"`
- Provider API keys: `provider = "apikey:anthropic" | "apikey:openai" | "apikey:gemini"`
- Multiple accounts per user/provider fit naturally into `account_id` (`""` = default).
- `secret_enc`: encrypted JSON payload (full credential including refresh token or API key).
- `metadata_json` (non-secret, safe for status endpoints without decrypting):
  - `version` (monotonic integer, starting at `1`, incremented atomically on every upsert/refresh)
  - `auth_kind`, `access_expires_at`, `refresh_expires_at`, `last_refresh_at`
  - `has_refresh_token`, `account_label` (or masked `key_hint` for API keys)
  - `refresh_lease_host_id`, `refresh_lease_expires_at`

**Encryption Backends (all bound to canonical row context `(workspace_id, user_id, provider, account_id)`):**

1. **AWS KMS (`kms`, `OMNIGENT_CREDENTIAL_KMS_KEY_ID`):**
   - Payloads `<= 4,096` UTF-8 bytes use direct `kms:Encrypt` (standard base64, 100% backwards compatible).
   - Payloads `> 4,096` UTF-8 bytes transparently switch to envelope encryption (`oskmsv2:<b64url(wrapped_dek)>:<b64url(nonce)>:<b64url(ct+tag)>`) using `kms:GenerateDataKey` (`AES_256`) + AES-256-GCM with the canonical row identity as both KMS `EncryptionContext` and GCM AAD.
2. **HashiCorp Vault Transit (`vault`, `OMNIGENT_CREDENTIAL_VAULT_KEY`):**
   - Already supports payloads >4 KB with derived per-context keys.
3. **Self-Hosted Local Keyring (`local_key`, `OMNIGENT_CREDENTIAL_KEY_FILE`):**
   - Provider-agnostic for any self-hosted server (Docker/Compose secret, `0600` file on a VM/bare-metal host, or Kubernetes `Secret` mounted into the server namespace).
   - Supports raw 32-byte keys, base64/hex keys, and JSON keyrings (`{"primary": "v2", "keys": {"v1": "...", "v2": "..."}}`) for zero-downtime rotation.
   - Derives a unique per-row, per-encryption 256-bit key via HKDF-SHA256 (`salt=nonce`, `info=canonical_context`) + AES-256-GCM (`aad=canonical_context`), stored as `oslocalv1:<b64url(key_id)>:<b64url(nonce)>:<b64url(ct+tag)>`.
   - Unknown `key_id` raises `ValueError` (store-wide misconfiguration) instead of silently degrading to disconnected.

### 4.2 Provider-Agnostic Broker Flow

```mermaid
sequenceDiagram
    participant User
    participant Server as Omnigent Server
    participant DB as DB + SecretCipher (KMS/Vault/LocalKey)
    participant Host as Dynamic Execution Host (K8s / Docker / VM / Sandbox)
    participant Vendor as Harness OAuth / LLM API

    User->>Server: PUT /v1/credentials/harnesses/{harness}
    Server->>DB: Encrypt with context=(workspace,user,provider,account)
    Note over Host: Host boots with empty HOME + per-host launch token
    Host->>Server: GET /v1/hosts/{host_id}/credentials/harness/{harness}<br/>X-Omnigent-Host-Token: <launch_token>
    Server->>Server: Resolve launch_token -> managed.user_id
    Server->>DB: Decrypt owner's row
    Server-->>Host: Access-token-only payload (refresh_token stripped)
    Host->>Host: Atomic mkstemp(0600) + os.replace into $HOME
    Host->>Vendor: Harness CLI authenticates directly
```

Because credentials are pulled over the existing launch-token-authenticated
HTTP broker rather than injected by a cluster-specific secret volume, the exact
same implementation works across Kubernetes Jobs, Agent-Sandbox Warm Pools,
Docker/Compose containers, burst VMs, and cloud sandboxes with zero backend
secret-store coupling.

### 4.3 Multi-Host Refresh Safety & Active Revocation

1. **Access-Token-Only Default Vending:** `GET /v1/hosts/{host_id}/credentials/harness/{harness}`
   strips refresh tokens by default (`claude` drops `refreshToken`/`refreshTokenExpiresAt`,
   `codex` sets `"refresh_token": ""`, `antigravity` drops `refresh_token`), so
   concurrent hosts cannot race on rotating refresh tokens and a compromised host
   cannot exfiltrate long-lived refresh grants.
2. **Single-Writer Refresh Lease + Atomic CAS Write-Back:** For CLIs that refresh
   locally (`?include_refresh=true`), `HarnessCredentialStore.acquire_refresh_lease()`
   atomically grants an exclusive time-bounded lease to at most one `host_id` per
   `(user_id, harness)`. By default, host-side refresh (`?include_refresh=true`
   and host `PUT` write-back) is permitted **only** for `antigravity`
   (`DEFAULT_HOST_REFRESH_HARNESSES`); rotating-token harnesses (`claude`,
   `codex`) return `403 Forbidden` unless explicitly opted in via server
   configuration (`harness_host_refresh_harnesses` /
   `OMNIGENT_HARNESS_HOST_REFRESH_HARNESSES`). CLI-refreshed harnesses receive
   their refresh token while leased and therefore remain within the sandbox
   trust boundary when leased. Sibling hosts fall back to access-token-only
   payloads (`lease_granted: false`). Write-back via
   `PUT /v1/hosts/{host_id}/credentials/harness/{harness}` enforces atomic CAS
   on `expected_version`, active lease ownership, refresh-token preservation,
   and non-regressing `access_expires_at` (`409 Conflict` on violation).
3. **Active Revocation:** `DELETE /v1/credentials/harnesses/{harness}` deletes the
   row immediately. On its next sync tick, the host materializer sees definitive
   `{"connected": false}` and unlinks any file tracked in its non-secret manifest
   (`~/.omnigent/.broker-managed-harnesses.json`), while leaving user-managed
   ambient files untouched. Operational or decrypt backend errors (KMS/Vault
   outages, unknown `key_id`, transient DB failures) return `503 Service
   Unavailable` rather than `{"connected": false}`, keeping existing files
   intact until the backend recovers.

## 5. Phased Rollout

1. **Phase 1 (This PR — Foundation, Broker & Host Materializer):**
   - `KmsSecretCipher` transparent envelope encryption (`oskmsv2:`) + `LocalKeySecretCipher` (`oslocalv1:`) with key-ID rotation.
   - Atomic metadata/CAS primitives in `CredentialStore` and typed `HarnessCredentialStore`.
   - Provider-agnostic user management & Host Credential Broker routes wired into `create_app` / `omnigent server`.
   - Host-side `0600` atomic materializer, active revocation wiper, and periodic refresher wired into `omnigent host`.
2. **Phase 2 (CLI Enrollment & Long-Lived Session Symlink):**
   - `omnigent credentials push|status|revoke` CLI subcommands.
   - Symlink `antigravity-oauth-token` in `antigravity_native/bridge.py` under `IS_SANDBOX=1` so long-lived sessions observe atomic refreshes.
3. **Phase 3 (Server-Side OAuth Refresh & Web UI):**
   - Server-side PKCE OAuth refreshers for rotating-token providers (`claude`, `codex`) under per-user lock + CAS.
   - Settings UI for harness credential status, expiry badges, API keys, and revocation.
4. **Phase 4 (Optional Zero-Secret Egress Proxy):**
   - Opt-in L7 egress proxy overlay reusing `omnigent/inner/egress/proxy.py` for untrusted-code environments.
