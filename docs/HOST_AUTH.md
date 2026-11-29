# Persistent Host Authentication

Persistent `omnigent host` daemons (managed by systemd or launchd) can authenticate using a scoped, revocable, non-expiring per-host token instead of an interactive user login grant (`~/.omnigent/auth_tokens.json`).

## Minting a per-host token

From an authenticated CLI session on the host (or with `--host-id` from any authenticated machine):

```bash
umask 077
omnigent host token create --server https://omnigent.example.com > ~/.config/omnigent/host.token
chmod 600 ~/.config/omnigent/host.token
```

The server stores only the SHA-256 digest in `hosts.token_hash` with `token_expires_at = NULL`. Re-running `omnigent host token create` rotates the token atomically and immediately invalidates the previous token.

## Configuring `omnigent host`

Set either environment variable on the host service (prefer `OMNIGENT_HOST_TOKEN_FILE` so raw secrets stay out of unit/plist files and process environments):

- `OMNIGENT_HOST_TOKEN_FILE=/path/to/host.token` — path to a `0600` file containing the raw token (re-read on reconnect so rotation requires no restart).
- `OMNIGENT_HOST_TOKEN=<token>` — raw token directly (e.g. via a `0600` systemd `EnvironmentFile`).

### Linux (systemd user service)

Add a drop-in override (`systemctl --user edit omnigent-host.service`):

```ini
[Service]
Environment="OMNIGENT_HOST_TOKEN_FILE=%h/.config/omnigent/host.token"
```

Then reload and restart:

```bash
systemctl --user daemon-reload
systemctl --user restart omnigent-host.service
```

### macOS (launchd LaunchAgent)

Add `OMNIGENT_HOST_TOKEN_FILE` to `EnvironmentVariables` in `~/Library/LaunchAgents/ai.omnigent.host.plist` pointing at the `0600` token file, then reload the agent:

```bash
launchctl kickstart -k "gui/$(id -u)/ai.omnigent.host"
```

## Revoking a token

```bash
omnigent host token revoke --server https://omnigent.example.com --host-id <host-id>
```

Revocation clears the stored digest and immediately closes any active host-token tunnel for that host on the serving replica.

## Security scope

- Bound to one `host_id` and its owner; rejected for any other `host_id` and after account deletion.
- Grants access only to `WSS /v1/hosts/{host_id}/tunnel` and `GET /v1/sessions/{session_id}/agent/contents` for sessions bound to that host.
- Never grants general user/admin APIs, never unlocks managed-sandbox credential brokering (`/v1/hosts/{host_id}/credentials/{provider}`), and is never inherited by spawned runners (runners mint short-lived delegated tokens via `/v1/runners/{id}/token`).

## Alternative: sliding renewal for interactive logins

If you continue authenticating hosts with `omnigent login`, setting `OMNIGENT_GRANT_SLIDING_RENEWAL=1` on the server restarts each login grant's idle clock (`OMNIGENT_GRANT_IDLE_DAYS`, default 30) on every hourly refresh. Unlike per-host tokens, login grants retain full user authority and are invalidated by password resets or idle expiry.
