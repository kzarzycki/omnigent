# Hard-Enforced Approval Broker (Stage 1)

The Stage 1 approval broker gates policy `ASK` decisions on the registry MCP
gateway behind WebAuthn passkeys and Ed25519-signed approval grants. When
enabled, gated calls fail closed if the owner has no enrolled passkey, pass
immediately when covered by a live verified grant, or park until the owner
approves with a passkey assertion (or denies/times out) from the Inbox.

## Enabling and configuring

Enable the feature flag on the server process:

```bash
OMNIGENT_FEATURES=approval_broker
```

### Environment variables

- `OMNIGENT_WEBAUTHN_ORIGIN` — **Set this explicitly in production** (for
  example `https://omnigent.example.com`) rather than relying on the incoming
  request `Origin` header or base-URL fallback. WebAuthn requires `https://`
  outside `http://localhost` / loopback development.
- `OMNIGENT_WEBAUTHN_RP_ID` — Optional WebAuthn Relying Party ID override
  (defaults to the hostname of `OMNIGENT_WEBAUTHN_ORIGIN`).
- `OMNIGENT_WEBAUTHN_RP_NAME` — Optional display name shown in passkey prompts
  (default `Omnigent`).
- `OMNIGENT_APPROVAL_SIGNING_KEY` — Optional Ed25519 private key (PEM or
  base64url 32-byte seed) used to sign approval grants. When unset, the server
  persists a `0600` key at `<data_dir>/approval-signing-key.pem` on first run.
- `OMNIGENT_APPROVAL_TIMEOUT_SECONDS` — Optional timeout in seconds for pending
  approval requests (default `300`).

### Passkey enrolment

Owners enrol at least one passkey via **Settings → Passkeys**
(`/settings/passkeys`) or manage passkeys with `omnigent passkeys`. Reusable
grants can be inspected and revoked from the **Grants** page or
`/v1/approvals/grants`.

## Trust boundary and Stage 1 deployment assumptions

- **Agent isolation boundary:** Stage 1's hard-enforcement boundary holds only
  when the agent cannot reach the server's filesystem, database, or Ed25519
  grant signing key — that is, when the agent runs on a separate host,
  container, or sandbox rather than same-user local mode sharing the server's
  data directory and database.
- **Explicit WebAuthn origin in production:** Always configure
  `OMNIGENT_WEBAUTHN_ORIGIN` explicitly in production deployments instead of
  relying on the request `Origin` header.
- **Single-process in-memory state:** Pending approval requests and WebAuthn
  challenges are stored in server process memory in Stage 1. Multi-replica
  deployments are not supported for in-flight approval requests or WebAuthn
  challenges without routing all approval traffic to a single server process.

## Stage 2: Passkey-gated `sudo` (`osudo` + `omnigent-sudo-gate`)

Host-side `sudo` gating uses stock `/usr/bin/sudo` (`/etc/sudoers.d/omnigent`)
together with `/usr/local/libexec/omnigent-sudo-gate` and a dedicated
least-privilege per-host `osudo` token (`POST/DELETE /v1/hosts/{host_id}/osudo-token`).
See [`docs/OSUDO.md`](OSUDO.md) for the two-layer trust model, installation,
and verification details.

