# Per-User Harness Credentials for Dynamic Kubernetes Hosts

> **Status:** Design & working spike for `kzarzycki/omnigent#2230`.
> **Scope:** Subscription-based logins for `claude` (`claude-native`), `codex`
> (`codex-native`), and `antigravity` (`agy` / `antigravity-native`), plus
> extensibility to per-user provider API keys (`anthropic`, `openai`, `gemini`, …).

## 1. Problem

Dynamically provisioned per-user Kubernetes hosts (`provider: kubernetes` and
`provider: agent_sandbox`, including warm pools) boot with an empty `$HOME`.
Today, Kubernetes runner Pods only accept cluster-wide static credentials via
`sandbox.kubernetes.secret_name` (`envFrom`) or static `secret_mounts`. Users
cannot pre-store their own harness subscriptions (`agy`, Claude, Codex) or
personal API keys so that each private dynamic Pod starts already authenticated.

## 2. Reuse Audit — What Omnigent Already Has

Omnigent already ships most of the required infrastructure for per-user
integration credentials (GitHub, Databricks, MCP). Rather than inventing a
parallel secret store or putting user tokens into Kubernetes `Secret` objects,
we build directly on these existing primitives:

| Existing Primitive | Location | What We Reuse | Gap for Harness Subscriptions |
| --- | --- | --- | --- |
| Encrypted `connections` table & `CredentialStore` | `omnigent/db/db_models.py` (`SqlConnection`), `omnigent/stores/credential_store/sqlalchemy_store.py` | Composite PK `(workspace_id, user_id, provider, account_id)`, per-row encryption context, `require_active_account`, account-deletion cascade (`accounts_store.py`). | Only used by `github`, `databricks`, and `mcp:*`; no harness façade or CAS version/lease tracking. |
| `SecretCipher` port (`kms` / `vault`) | `omnigent/stores/credential_store/secret_cipher.py`, `vault_cipher.py` | Cloud-agnostic encryption port with mandatory per-row `context` and soft-fail vs misconfig split. | 1. **`KmsSecretCipher` hard-caps plaintext at 4,096 bytes**, while a live Codex `auth.json` is **~4,353 bytes**.<br>2. No self-hosted K8s cipher backend when neither AWS KMS nor HashiCorp Vault is deployed. |
| Provider-generic Host Credential Broker | `omnigent/server/routes/host_credentials.py`, `omnigent/server/connections_registry.py` | Launch-token auth (`X-Omnigent-Host-Token` → `host_store.resolve_launch_token` → `managed.user_id`), `Cache-Control: no-store`, works with **Warm Pools** without K8s Secret mounts. | Read-only (`GET`) today; no harness providers registered; no authenticated CAS write-back (`PUT`) or refresh lease. |
| Host-side sandbox materializer + background refresher | `omnigent/host/connect.py`, `omnigent/git_credential_github.py` (`configure_host_gh`, `start_host_gh_refresh`), `omnigent/host/databricks_credential.py` | `IS_SANDBOX=1` gating, atomic `mkstemp(0o600)` + `os.replace`, periodic daemon refresh thread. | Only materializes `git`/`gh` and Databricks; no harness credential sync or active revocation wipe. |
| Harness auth detectors & readiness probes | `omnigent/onboarding/ambient.py`, `gemini_auth.py`, `harness_install.py` | Canonical Linux file paths, JSON validators, `claude auth status` / `codex login status` / `agy models`. | `antigravity_native/bridge.py` copies `antigravity-oauth-token` once into per-session `agy-home` instead of symlinking like `codex_staging.py` (goes stale after 1h). |
| Per-Pod K8s isolation & Warm Pools | `omnigent/onboarding/sandboxes/kubernetes.py`, `agent_sandbox_warm_pool.py`, `omnigent/host/warm_bootstrap.py` | Separate `omnigent-sandboxes` namespace, powerless runner SA (`automountServiceAccountToken: false`), non-root UID, `RuntimeDefault` seccomp, per-Job launch-token Secret or memory-backed warm activation. | Harness creds currently rely on static `secret_name` (`envFrom`). |
| Secretless L7 Egress Credential Proxy | `omnigent/inner/credential_proxy.py`, `omnigent/inner/egress/proxy.py`, `designs/SANDBOX_CREDENTIAL_PROXY.md` | Proven `oa_cred_*` placeholder + MITM swap-on-access with wrong-host 403 leak guard. | Scoped to local `linux_bwrap`/`darwin_seatbelt` `os_env` tool sandboxes; not yet a K8s Pod-level LLM sidecar proxy. |

## 3. Empirical Harness Auth Profile (Verified Live)

| Harness | Linux Path (`0600`) | Observed Size | Access Token TTL | Refresh Token Rotation | Works Access-Token-Only (No Refresh Token in Pod)? |
| --- | --- | --- | --- | --- | --- |
| **Claude** (`claude-native`) | `~/.claude/.credentials.json` (`claudeAiOauth`) | ~700 B | ~8 hours | **Yes (rotating)** | **Yes** — strip `refreshToken` & `refreshTokenExpiresAt`; `claude auth status` returns `loggedIn: true` and `claude -p` authenticates live with zero onboarding prompts. |
| **Codex** (`codex-native`) | `~/.codex/auth.json` (`tokens`) | **~4,353 B** (>4 KB!) | ~10 days | **Yes (rotating)** | **Yes** — must set `"refresh_token": ""` (empty string; omitting the field fails Rust JSON deserialization); `codex login status` exits 0 and `codex exec` authenticates live. |
| **Antigravity** (`agy` / `antigravity-native`) | `~/.gemini/antigravity-cli/antigravity-oauth-token` (`token`) | ~587 B | ~1 hour (3599 s) | **No (Google OAuth2 reusable)** | **Yes** — strip `refresh_token`; `agy models` returns the live model list and `agy -p` succeeds end-to-end. |

## 4. Architecture

### 4.1 Storage & Encryption at Rest

**Zero DB schema changes.** Reuse `SqlConnection` (`connections` table) with
primary key `(workspace_id, user_id, provider, account_id)`:

- Subscription credentials: `provider = "harness:claude" | "harness:codex" | "harness:antigravity"`
- Provider API keys (extensible): `provider = "apikey:anthropic" | "apikey:openai" | "apikey:gemini"` (etc.)
- Multiple accounts per user/provider fit naturally into `account_id` (`""` = default).
- `secret_enc`: encrypted JSON payload (full credential including refresh token or API key).
- `metadata_json` (non-secret, safe for UI status endpoints without decrypting):
  - `version` (monotonic integer, starts at 1, incremented on every upsert/refresh)
  - `auth_kind` (`"subscription"` / `"chatgpt"` / `"apikey"`)
  - `access_expires_at`, `refresh_expires_at`, `last_refresh_at`, `last_refresh_error`
  - `has_refresh_token`, `account_label` (or masked `key_hint` for API keys)
  - `refresh_lease_host_id`, `refresh_lease_expires_at`

**Lifting the 4 KB KMS Limit & Supporting Self-Hosted K8s:**

1. **AWS KMS Envelope Encryption (`oskmsv2:`):** Because Codex `auth.json` (~4.35 KB)
   exceeds `kms:Encrypt`'s 4,096-byte plaintext limit, upgrade `KmsSecretCipher`
   to transparent envelope encryption (`kms:GenerateDataKey` AES-256 + local
   AES-256-GCM using `context` as both KMS `EncryptionContext` and GCM AAD),
   remaining backward-compatible with existing raw base64 direct ciphertexts.
2. **Vault Transit:** Already supports payloads well over 4 KB via `VaultSecretCipher`.
3. **Self-Hosted K8s (`LocalKeySecretCipher`, `OMNIGENT_CREDENTIAL_CIPHER=local_key`):**
   For clusters without AWS KMS or Vault, mount a 256-bit KEK (or JSON keyring
   for zero-downtime key rotation) from a K8s `Secret` in the `omnigent` server
   namespace via `OMNIGENT_CREDENTIAL_KEY_FILE`. Derives a per-row, per-encryption
   key via HKDF-SHA256 bound to `(nonce, canonical_context)` and encrypts with
   AES-256-GCM (AAD = `canonical_context`), enveloping the key ID as
   `oslocalv1:<b64url(kid)>:<b64url(nonce)>:<b64url(ct+tag)>`. Opt-in only (no
   silent fallback when unconfigured).

### 4.2 Why Broker-Pulled Delivery Beats Per-User K8s Secrets

```mermaid
sequenceDiagram
    participant User
    participant Server as Omnigent Server (omnigent ns)
    participant DB as DB + SecretCipher (KMS/Vault/KEK)
    participant Pod as User Pod (omnigent-sandboxes ns)
    participant Vendor as Harness OAuth / LLM API

    User->>Server: PUT /v1/credentials/harnesses/{harness}
    Server->>DB: Encrypt with context=(workspace,user,provider,account)
    Note over Pod: Pod boots with empty HOME + per-Pod launch token
    Pod->>Server: GET /v1/hosts/{host_id}/credentials/harness/{harness}<br/>X-Omnigent-Host-Token: <launch_token>
    Server->>Server: Resolve launch_token -> managed.user_id
    Server->>DB: Decrypt owner's row; refresh server-side if near expiry
    Server-->>Pod: Access-token-only payload (refresh_token stripped)
    Pod->>Pod: Atomic mkstemp(0600) + os.replace into $HOME
    Pod->>Vendor: Harness CLI authenticates directly (ready at boot)
```

| Criterion | Per-User K8s `Secret` Mount | **Host Credential Broker (Recommended)** | Sidecar L7 Egress Proxy (Future Hardening) |
| --- | --- | --- | --- |
| User secrets in `etcd` / Pod specs | Yes (high blast radius) | **No** (only ephemeral launch token) | **No** |
| Works with Agent-Sandbox Warm Pools | **No** (Pods boot before user assignment) | **Yes** (works identically across K8s, Warm Pools, Docker, Modal, Fly, Daytona) | Yes (with sidecar in template) |
| Extra K8s RBAC required | Yes (`secrets` per user/pod) | **None** | Sidecar networking / NetworkPolicy |
| Live token refresh & active revocation | Requires Pod restart or kubelet sync lag | **Immediate** via periodic host sync + file wipe | **Immediate** (in-memory rewrite table) |
| Secret visible inside agent container | Yes (mounted file/env) | Short-lived **access token only** (no refresh token) | **No** (placeholder `oa_cred_*` only) |
| Compatibility with Go/Rust/Node CLIs | 100% native | **100% native** | Requires TLS MITM CA trust (`SSL_CERT_FILE`) & breaks on cert-pinning/HTTP3 |

**Recommendation:** Ship **Host Credential Broker + Access-Token-Only
Materialization** (Tier 1) + **Lease-Gated CAS Write-Back** (Tier 2) first. Keep
**Sidecar L7 Egress Proxy** (Tier 3, reusing `omnigent/inner/egress/proxy.py`)
as an opt-in high-security overlay for untrusted-code sandboxes.

### 4.3 Token Refresh & Multi-Pod Safety (Preventing Rotation Collisions)

Rotating refresh tokens (Claude, Codex) break immediately if two pods for the
same user both hold the raw `refresh_token` and refresh independently.

We combine two complementary mechanisms behind the same broker API:

1. **Primary Mode — Server-Side Broker Refresh (Claude, Codex):**
   - The `refresh_token` **never leaves the Omnigent server**.
   - On `GET /v1/hosts/{host_id}/credentials/harness/{harness}`, if
     `access_expires_at <= now + refresh_margin`, the server acquires a
     per-`(workspace_id, user_id, provider)` lock (plus DB row lock / version
     check across replicas), calls the provider's public PKCE OAuth token
     endpoint (`https://auth.openai.com/oauth/token` for Codex using
     `oauth_provenance.client_id`; Anthropic's OAuth token endpoint for Claude),
     persists the rotated tokens atomically, and vends **only the access token**
     to pods.
   - Inside each pod, `omnigent host` runs a lightweight background refresher
     (mirroring `start_host_gh_refresh`) that re-fetches and atomically replaces
     the `0600` file before expiry.
2. **Fallback Mode — Single-Writer Refresh Lease + CAS Write-Back (`agy` / opaque vendor clients):**
   - Some CLIs (such as `agy` today) embed vendor-managed OAuth client details
     that Omnigent should not hardcode.
   - When an access token is expired or near expiry and the server has no native
     refresher for that provider, one pod requests `?include_refresh=true`.
   - `HarnessCredentialStore.acquire_refresh_lease()` grants a short-lived
     (e.g. 120s) **exclusive lease** to at most **one** `host_id` per
     `(user_id, harness)`. All sibling pods receive `lease_granted: false` with
     an access-token-only payload.
   - After the CLI refreshes locally, the leased host daemon pushes the updated
     payload back via `PUT /v1/hosts/{host_id}/credentials/harness/{harness}`
     with `expected_version`.
   - The server enforces:
     1. Host token resolves to the row's owning `user_id` (no cross-user writes).
     2. `expected_version == current_version` (else `409 Conflict`).
     3. Active lease ownership (if leased, only the lease holder may write).
     4. Non-regressing `access_expires_at` (prevents a stale pod overwriting a newer token).
     5. Schema validation before encrypting and incrementing `version`.
   - Sibling pods pick up `version + 1` (access-token-only) on their next sync!

**Harness-Specific Refresh Detail (`antigravity-native`):**
`omnigent/harnesses/antigravity_native/bridge.py` currently *copies*
`antigravity-oauth-token` into each per-session `agy-home/.gemini` directory at
launch. In managed sandboxes (`IS_SANDBOX=1`), switching this to a symlink (or
syncing active session dirs on refresh), matching `omnigent/inner/codex_staging.py`,
ensures long-running sessions (>1h) seamlessly observe atomic refreshes.

### 4.4 Per-User Isolation Boundaries

1. **Database & Cryptographic Binding:** Every row is keyed by
   `(workspace_id, user_id, provider, account_id)` and encrypted under that
   exact identity as AAD / derived key context. A ciphertext transplanted to
   another user's row cannot decrypt (`decrypt()` returns `None`).
2. **Broker Authentication:** Pods authenticate exclusively with their per-Pod
   `X-Omnigent-Host-Token` (SHA-256 hashed in `hosts`, expiry-bound, rotated on
   resume). The server derives `managed.user_id` from the token — pods never
   supply a `user_id` parameter.
3. **Kubernetes Pod & Network Isolation:**
   - Server, DB, and KEK/KMS IRSA credentials live in the `omnigent` namespace.
   - Runner Pods live in `omnigent-sandboxes` under the powerless `omnigent-runner`
     ServiceAccount (`automountServiceAccountToken: false`), non-root UID,
     `drop: ["ALL"]`, `seccompProfile: RuntimeDefault`, per-Pod `HOME`.
   - Cluster `NetworkPolicy` restricts runner Pods to only the Omnigent server
     ClusterIP Service + required external APIs, blocking pod-to-pod and
     pod-to-DB/Vault/metadata-service access.

### 4.5 Enrollment, API-Key Extensibility & Revocation UX

- **Enrollment paths:**
  1. **CLI push (fastest for subscriptions today):** `omnigent credentials push`
     reads the user's workstation logins (including macOS Keychain via CLI/security
     helpers) and uploads over TLS to `PUT /v1/credentials/harnesses/{harness}`.
  2. **Server-driven Device Code / OAuth (Web UI):** Reuse `CodexLoginSession`
     (`chatgptDeviceCode`) and OAuth PKCE flows directly from Settings.
  3. **Web UI API Keys:** Write-only paste form backed by
     `PUT /v1/credentials/api-keys/{family}` (displays only `key_hint`, never raw key).
- **API-key extensibility:** Stored in the exact same `connections` table under
  `provider="apikey:<family>"`, vended via
  `GET /v1/hosts/{host_id}/credentials/apikey/{family}` (or materialized into
  the sandbox's `~/.omnigent/config.yaml` / `apiKeyHelper` without colliding
  with subscription rows). A user can store both a subscription and an API key.
- **Revocation & Expiry UX:**
  - `DELETE /v1/credentials/harnesses/{harness}` removes the DB row immediately.
  - Broker immediately returns `{"connected": false}` (`Cache-Control: no-store`).
  - Active pods track broker-managed files in a non-secret manifest
    (`~/.omnigent/.broker-managed-harnesses.json`); on confirmed `connected: false`,
    the host refresher unlinks the materialized `0600` file immediately.
  - Account deletion already cascades to `SqlConnection` and revokes host launch
    tokens (`designs/ACCOUNT_REVOCATION.md`).
  - Settings UI surfaces `access_expires_at`, `refresh_expires_at`, `expired`,
    and `last_refresh_error` from `metadata_json` without decrypting secrets.

## 5. Phased Rollout Plan

1. **Phase 1 (Foundation — Storage & Cipher):**
   - Add KMS envelope encryption (`oskmsv2:`) to lift the 4 KB limit for Codex.
   - Add `LocalKeySecretCipher` (`OMNIGENT_CREDENTIAL_KEY_FILE`) for self-hosted K8s.
   - Ship `HarnessCredentialStore` (`omnigent/connections/harness/`) on top of `CredentialStore`.
2. **Phase 2 (Broker, Host Sync & CLI Enrollment):**
   - Wire `harness_credentials` routes into `create_app` (gated on configured `SecretCipher`).
   - Call `configure_host_harnesses` + `start_host_harness_refresh` from `omnigent/host/connect.py` alongside `configure_host_gh` / `configure_host_databricks`.
   - Symlink `antigravity-oauth-token` in `antigravity_native/bridge.py` under `IS_SANDBOX=1`.
   - Add `omnigent credentials push|status|revoke` CLI subcommands.
3. **Phase 3 (Server-Side OAuth Refresh & Web UI):**
   - Implement server-side PKCE token refreshers for Codex and Claude (under per-user lock + DB CAS).
   - Keep single-writer lease + CAS write-back for `agy` and future opaque CLIs.
   - Add Settings → Harness Credentials UI (status badges, expiry warnings, API key form, disconnect button, Codex device-code connect).
4. **Phase 4 (Optional Zero-Secret-in-Pod Hardening):**
   - Optional K8s egress sidecar container reusing `omnigent/inner/egress/proxy.py` (`oa_cred_*` placeholder swap) for untrusted-code execution environments.
