# Hard-Enforced Approval Broker (Stage 1)

The Stage 1 approval broker gates policy `ASK` decisions on the registry MCP
gateway (and `osudo`) behind a fresh re-authentication of the owner and
Ed25519-signed approval grants. When enabled, gated calls fail closed if the
owner has no way to re-authenticate, pass immediately when covered by a live
verified grant, or park until the owner approves (or denies/times out) from
the Inbox.

## Step-up: fresh re-authentication for every approval

Approving a card never trusts the session cookie alone, nor does enrolling a
passkey. The owner first re-authenticates through one flow, `/auth/reauth`, with
whichever method Omnigent's auth offers them (a card lists them in
`step_up_methods`, fastest first), and gets a single-use **proof** to send with
the action:

- **Passkey** (when one is enrolled, unless `OMNIGENT_APPROVAL_STEP_UP=oidc`):
  a 1-tap WebAuthn assertion with user verification, from the server's own origin
  (or an Android app it vouches for) and RP ID. Its challenge is the binding below.
- **OIDC / SSO** (`oidc` auth, not GitHub OAuth, not with
  `OMNIGENT_OIDC_REAUTH_PROMPT=0`): a sign-in the IdP is asked to make now
  (`prompt=login&max_age=0`). `/auth/callback` accepts it only when the id_token's
  identity is the owner and its `auth_time` is not older than the demand (always
  checked here, even with `OMNIGENT_OIDC_REQUIRE_REAUTH=0`), and mints no session.
  `OMNIGENT_OIDC_REAUTH_MAX_AGE` doesn't apply here. An IdP that ends the id_token at
  `auth_time + max_age` (Microsoft Entra ID) leaves the browser 60 seconds to return.
- **Password** (`accounts` auth): the account password. Five wrong ones within
  5 minutes answer `429` until the window passes; a right one clears the count.

| Call | Body | Answer |
| --- | --- | --- |
| `POST /auth/reauth/begin` | `purpose`: `approval` (with `request_id`, `duration`, `scope`, `target_pattern`) or `passkey_enrol` | `challenge_id`, `methods`, the WebAuthn `options`, the SSO `login_url` |
| `POST /auth/reauth/finish` | `challenge_id` and a `credential` or `password`; neither after an SSO sign-in | `proof` |
| `POST /v1/approvals/requests/{id}/approve` | the same options and `reauth_proof` | the grant |
| `POST /v1/passkeys/enrol/begin` | `name` and `reauth_proof` | the registration options |

Rules every method follows:

- **Bound.** Challenge and proof are tied by a SHA-256 digest to the user, the
  approval, everything it would grant (command, working directory, duration, scope,
  target) and a random nonce. A proof tried on anything else is refused and used up.
- **Once, within a minute.** A challenge lasts 60 seconds, and a proof 60 seconds
  from the authentication. Each is spent atomically, so of two concurrent uses one
  fails. An SSO sign-in may take 5 minutes at the IdP, like any other; meanwhile its
  challenge accepts nothing else.
- **For the person, never the agent.** Every route here refuses an agent's runner
  credentials, and requests from a foreign `Origin`.
- **In the browser that asked**, for SSO: an HttpOnly cookie
  (`omnigent_step_up_browser`, or `__Host-omnigent_step_up_browser` with `Secure` when
  the configured OIDC/accounts origin is HTTPS) must come along to `/auth/login`,
  `/auth/callback` and `finish`, so a challenge an agent starts can't be completed by
  luring the owner to a link. The server alone picks the page the browser comes back to.

`auth_time` checks allow 5 seconds of IdP clock skew.

### From a mobile app

A WebView can't always run a passkey or an SSO sign-in, so an app may send the user
through a system browser tab (Android Auth Tab, iOS `ASWebAuthenticationSession`):

1. In its own session, the app calls `begin` with `redirect_uri` (an `omnigent://` link,
   nothing else) and a PKCE `code_challenge` with `code_challenge_method=S256` added. The
   answer has a `url`.
2. It opens that `url` on the server's origin in the tab. The page needs no sign-in. It says
   which account is confirming what, and the first browser to open it keeps it.
3. The tab follows the app's link with `code` added. The app posts it with its
   `code_verifier` to `POST /auth/reauth/exchange`, in the same user's session, and gets the
   `proof`. The code works for one attempt, and the detour adds no time to the proof's minute.

The Android app confirms a new passkey this way when the account password isn't used, and creates
the passkey in a tab too (`/create-passkey`). That page returns the browser's credential, not a
code, and the app's page posts it to `/v1/passkeys/enrol/finish` in its own session.

Whichever proof is used, the broker mints the same Ed25519 grant. A grant's
`passkey_id` names the passkey, or `step_up:oidc` / `step_up:password`, and
the `approved` audit event records `step_up_method`.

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
  approval requests (default `1800`, i.e. 30 minutes; maximum `14400`, i.e.
  4 hours). A larger value is lowered to the maximum; an unreadable or
  non-positive one falls back to the default. A request may set its own
  `timeout_seconds` within the same range.
- `OMNIGENT_APPROVAL_STEP_UP` — Unset by default (passkeys alongside the
  deployment's sign-in). `oidc` confirms approvals by a fresh SSO sign-in only:
  see [SSO-only step-up](#sso-only-step-up). The value is trimmed and
  case-insensitive, and blank counts as unset. It is read once at startup, and
  only on a server where the approval broker is set up (see
  [Enabling and configuring](#enabling-and-configuring)); there an unknown
  value stops the server. A server without the broker never reads it, since it
  has no approvals or passkeys to turn off.

### SSO-only step-up

With `OMNIGENT_APPROVAL_STEP_UP=oidc` the server turns passkeys off, for
approval and for enrolment, even for owners who enrolled one before:

- Cards never list `passkey` in `step_up_methods`; on an `oidc` server they
  list only `oidc`.
- A passkey on `/auth/reauth/finish`, re-authenticating to enrol one, and
  `/v1/passkeys/enrol/begin` (including a one-time enrolment code) and `…/finish`
  answer `403` naming the setting. Listing and removing passkeys still work.
- `omnigent passkeys enroll-code` refuses to mint a code when the variable is
  set in its environment.

The OIDC step-up is unchanged. The setting removes only the passkey: on a
server whose sign-in cannot force a fresh OIDC login (GitHub OAuth,
`OMNIGENT_OIDC_REAUTH_PROMPT=0`), an `accounts` deployment still confirms
approvals with the account password, and any other deployment has no method
left, so its approvals fail closed. Check that your IdP's id_token carries
`auth_time`, since a step-up without it is refused.

### Passkey enrolment

Passkeys are optional: they make approvals a single tap (unless
`OMNIGENT_APPROVAL_STEP_UP=oidc` turns them off). Owners enrol them via
**Settings → Passkeys** (`/settings/passkeys`) or manage them with
`omnigent passkeys`. Enrolling one needs the same re-authentication (the account
password, an existing passkey or a fresh SSO sign-in), so an OIDC-only account
with no password can enrol a passkey on each of its devices. The first passkey of
an account without a password can use a one-time enrolment code instead. Reusable
grants can be inspected and revoked from the **Grants** page or
`/v1/approvals/grants`.

### Passkey sign-in (accounts mode)

On an `accounts` server with the approval broker on, the passkeys enrolled in
Settings also sign in: `/login` shows **Sign in with passkey** and offers
passkeys in the username field's autofill. `/.well-known/omnigent.json`
reports `passkey_login: true`. New passkeys are enrolled as discoverable, so
they need no username; type the username first for an older one that isn't.
Deleting an account deletes its passkeys. A password change or reset keeps
them, so remove a passkey you no longer trust in Settings.

- `POST /auth/passkey/begin` (`{"username"?}`) returns `challenge_id` and the
  WebAuthn `options`; `POST /auth/passkey/finish` (`{"challenge_id",
  "credential"}`) answers like `POST /auth/login`.
- A mobile app whose WebView can't use the passkey opens
  `/login?mobile_handoff=1&redirect_uri=omnigent://...&code_challenge=...&code_challenge_method=S256`
  in a system browser tab. After the sign-in the tab opens that link with
  `code` added, and the WebView posts it to `POST /auth/mobile-handoff/exchange`
  (`{"code", "code_verifier"}`) for its session cookie. A code works for one
  attempt, within 60 seconds. The redirect must be an `omnigent://` link; put a
  random `state` in its query and check it on return. PKCE (RFC 7636) is
  required, `S256` only: another app can claim the same scheme and receive the
  code, but can't redeem it without the verifier. The app makes a fresh random
  `code_verifier` (43 to 128 characters) for each sign-in and keeps it to itself.
- `OMNIGENT_ANDROID_ASSET_LINKS_SHA256` (see `web/android/README.md`) also lets
  the apps signed with those certificates run the ceremony themselves: their
  `android:apk-key-hash:...` origin is accepted beside the server's own.

## Trust boundary and Stage 1 deployment assumptions

- **Agent isolation boundary:** Stage 1's hard-enforcement boundary holds only
  when the agent cannot reach the server's filesystem, database, or Ed25519
  grant signing key — that is, when the agent runs on a separate host,
  container, or sandbox rather than same-user local mode sharing the server's
  data directory and database.
- **Explicit WebAuthn origin in production:** Always configure
  `OMNIGENT_WEBAUTHN_ORIGIN` explicitly in production deployments instead of
  relying on the request `Origin` header.
- **Single-process in-memory state:** Pending approval requests, re-authentication
  challenges and proofs, and mobile one-time codes are stored in server
  process memory in Stage 1. Multi-replica deployments are not supported for in-flight approval
  requests or re-authentications without routing all approval and
  `/auth/*` traffic to a single server process.

## Stage 2: Passkey-gated `sudo` (`osudo` + `omnigent-sudo-gate`)

Host-side `sudo` gating uses stock `/usr/bin/sudo` (`/etc/sudoers.d/omnigent`)
together with `/usr/local/libexec/omnigent-sudo-gate` and a dedicated
least-privilege per-host `osudo` token (`POST/DELETE /v1/hosts/{host_id}/osudo-token`).
See [`docs/OSUDO.md`](OSUDO.md) for the two-layer trust model, installation,
[command templates](OSUDO.md#command-templates) and verification details.

## Stage 3: network egress asks the owner (`egress_ask_owner`)

A sandboxed session's egress proxy (`omnigent/inner/egress/proxy.py`) answers `403` to a request
no `egress_rules` entry allows. With `egress_ask_owner` on, that request instead becomes an Inbox
card (action kind `egress`, target `METHOD host/path`) and the proxy holds the client's connection
for up to 90 s while the owner decides.

### Enabling it

One feature flag, off by default, needs `approval_broker`:

```bash
OMNIGENT_FEATURES=approval_broker,egress_ask_owner
```

Set it on the **server** (it gates `POST /v1/approvals/egress-requests`, 404 without both flags)
and on every **runner** or host that runs sandboxed sessions (it gates whether the proxy asks).
A runner with the flag and a server without it fails closed: `403`, as today.

### Behaviour

- Order of checks: a static egress rule allows it; a live grant covers it (matched on the server
  per request, so a revoked grant stops at the next request); otherwise ask.
- The destination guard runs first: private, loopback and metadata hosts, credential-bound hosts and
  HTTP/2 passthrough stay hard `403`s and never raise a card.
- The card preselects **1 hour, this session**, and offers this exact request or the whole host for
  the **same HTTP method** (`GET api.github.com/*`), never a wider method. A path with an encoded
  `/`, `.` or `*` can be asked exactly but never matches a wildcard grant.
- Identical pending requests share one card; a deny is remembered for 60 s; at most 10 pending
  egress cards per session.
- Deny, hold timeout, broker timeout or an unreachable broker all answer `403` with the reason.
- The proxies of terminal panes, runner-owned `sys_os_*` environments, and Claude/Codex SDK workers
  all ask (SDK worker proxies relay through the runner to the approval broker).
