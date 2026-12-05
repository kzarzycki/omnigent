# Per-user harness credentials: enroll, sync, revoke

Dynamic hosts (containers, VMs, sandboxes) start with an empty `$HOME`. This feature
lets each user enroll their coding-harness logins once; hosts that user owns then start
already signed in. Architecture and threat model: `designs/PER_USER_HARNESS_CREDENTIALS.md`.

Supported kinds: subscription logins `claude`, `codex`, `antigravity`, and API keys
`anthropic`, `openai`, `gemini`.

## 1. Operator: turn it on

The server stores credentials only when a cipher is configured. With none, the
`/v1/credentials/*` routes are not mounted and the UI/CLI say so.

### Self-hosted / personal: `local_key`

```bash
# 32 random bytes, readable only by the server user
umask 077 && head -c 32 /dev/urandom | base64 > /etc/omnigent/credential.key

export OMNIGENT_CREDENTIAL_CIPHER=local_key
export OMNIGENT_CREDENTIAL_KEY_FILE=/etc/omnigent/credential.key
omnigent server
```

The file may hold a raw, base64 or hex 32-byte key, or a JSON keyring for rotation:
`{"primary": "v2", "keys": {"v1": "<key>", "v2": "<key>"}}`. Add the new key, make it
`primary`, and keep the old one until every row has been re-enrolled. Losing the key
makes stored credentials unreadable (users simply push again). In Docker/Compose or
Kubernetes, mount the key as a secret file and point `OMNIGENT_CREDENTIAL_KEY_FILE` at it.

### Work / Kubernetes: AWS KMS

```bash
export OMNIGENT_CREDENTIAL_CIPHER=kms
export OMNIGENT_CREDENTIAL_KMS_KEY_ID=alias/omnigent-credentials   # key id, ARN or alias
```

The server's role needs `kms:Encrypt`, `kms:Decrypt` and `kms:GenerateDataKey` on that
key (large payloads such as Codex's ~4.3 KB `auth.json` use envelope encryption).
HashiCorp Vault Transit is also supported (`OMNIGENT_CREDENTIAL_CIPHER=vault`,
`OMNIGENT_CREDENTIAL_VAULT_KEY`). Setting more than one backend without
`OMNIGENT_CREDENTIAL_CIPHER` is an error.

Rows are bound to `(workspace, user, provider, account)`: a ciphertext cannot be decrypted
under another user's identity. Rotating-token harnesses (`claude`, `codex`) are vended to
hosts access-token only; host-side refresh stays opt-in via
`OMNIGENT_HARNESS_HOST_REFRESH_HARNESSES`.

## 2. User: enroll and revoke

CLI (never prints secrets; reads the harness's own login file by default):

```bash
omnigent credentials list                     # status and expiry, no secrets
omnigent credentials push claude              # reads ~/.claude/.credentials.json
omnigent credentials push claude --setup-token   # long-lived token from `claude setup-token`
omnigent credentials push codex --file ./auth.json
omnigent credentials push antigravity
cat key.txt | omnigent credentials push anthropic --stdin
omnigent credentials push openai              # prompts, input hidden
omnigent credentials revoke claude            # asks for confirmation; -y to skip
```

On macOS, Claude Code keeps its login in the Keychain (service `Claude Code-credentials`,
account = your macOS user), and `~/.claude/.credentials.json` is a stub with empty tokens.
`omnigent credentials push claude` reads the Keychain item first and falls back to the file.
If `CLAUDE_CONFIG_DIR` is set, the service name gets a `-<first 8 hex of sha256(dir)>` suffix.
It refuses an access token that has already expired and names the expiry. To paste by hand
in the web UI, run `security find-generic-password -s "Claude Code-credentials" -a "$USER" -w`.

Web UI: **Settings → Credentials** lists each kind with status and expiry. Upload or paste a
login file (or an API key, or a `claude setup-token` value), or press **Revoke**. Secrets are write-only: once saved they are
never shown again.

### Long-lived `claude setup-token`

`claude setup-token` prints a one-year `sk-ant-oat01-…` token that does not rotate. It is the
simplest way to give hosts Claude access with no refresh-token conflicts with your laptop:

```bash
claude setup-token                              # prints the token once
omnigent credentials push claude --setup-token  # hidden prompt, or $CLAUDE_CODE_OAUTH_TOKEN, or --stdin
```

The CLI also accepts a file holding only the token (`--file token.txt`), and the REST/UI payload
may be `{"setup_token": "sk-ant-oat01-…"}`. The server stores it in the `claudeAiOauth` login
shape with no refresh token (`auth_kind: "setup_token"`, no expiry tracked), so hosts write the
same `~/.claude/.credentials.json` as for a normal login and nothing is ever refreshed. Revoke it
at claude.ai if it leaks. Tokens are never logged or echoed; bad tokens are rejected without
quoting the input.

### Server-side background refresh (opt-in)

Rotating-token logins (`claude`, `codex`) can be kept fresh by the server, so hosts only ever
receive live access tokens and never hold a refresh token:

| Setting | Effect |
| --- | --- |
| `OMNIGENT_HARNESS_SERVER_REFRESH=1` | turn on the refresher (default: off) |
| `OMNIGENT_HARNESS_REFRESH_LEAD_S` | refresh this many seconds before expiry (default 900) |
| `OMNIGENT_HARNESS_REFRESH_SWEEP_INTERVAL_S` | background sweep period (default 300) |
| `OMNIGENT_CLAUDE_OAUTH_TOKEN_URL`, `OMNIGENT_CODEX_OAUTH_TOKEN_URL` | override the provider token endpoints |

Each refresh takes a per-row database lease, calls the provider, and stores the rotated access
and refresh token with a version check, so concurrent server workers never spend the same
refresh token twice. The broker also refreshes a near-expiry token before vending it. If the
provider answers `invalid_grant` (revoked or already-rotated refresh token), the credential is
marked `needs_reauth` (shown in `omnigent credentials list --json` and Settings), automatic
attempts stop, and nothing is deleted; enroll again to clear it. Transient failures back off
from one minute up to an hour. If the server crashes after the provider rotated the token but
before it was stored, the login is lost and must be enrolled again.

REST (same user-scoped API the CLI and UI use; the caller is the authenticated user and can
never address another user's rows):

| Method | Path | Body | Returns |
| --- | --- | --- | --- |
| GET | `/v1/credentials/harnesses` | | non-secret status of every kind |
| PUT | `/v1/credentials/harnesses/{kind}` | `{"payload": ...}` (login JSON, or `{"api_key", "base_url"?}`) | non-secret status |
| DELETE | `/v1/credentials/harnesses/{kind}` | | `{"revoked": bool}` |

## 3. Hosts: automatic sync

On startup a host that holds a host token pulls its owner's enrolled subscription logins
over the launch-token broker and writes them `0600`, atomically, to the harness's usual
path (`~/.claude/.credentials.json`, `~/.codex/auth.json`,
`~/.gemini/antigravity-cli/antigravity-oauth-token`). It re-syncs every
`OMNIGENT_HARNESS_REFRESH_INTERVAL_S` seconds (default 600).

| Setting | Effect |
| --- | --- |
| `IS_SANDBOX=1` (set by managed sandbox launchers) | sync is on |
| `OMNIGENT_HARNESS_CREDENTIAL_SYNC=1` | sync is on for any other ephemeral host (plain Docker, burst VM) that has `OMNIGENT_HOST_TOKEN` / `OMNIGENT_HOST_TOKEN_FILE` |
| `OMNIGENT_HARNESS_CREDENTIAL_SYNC=0` | sync is off, even in a sandbox |

**Revocation:** revoking removes the server row immediately; on its next sync each host
deletes only the files it wrote itself (tracked in `~/.omnigent/.broker-managed-harnesses.json`).
Files you logged in to by hand are never touched. If the credential backend is unavailable
the server answers `503` and hosts keep their current files rather than wiping them, so
revocation on a host can lag by one sync interval (or longer during an outage).

API keys are stored and vended by the broker (`GET /v1/hosts/{id}/credentials/apikey/{family}`)
but are not written to disk by the host daemon.
