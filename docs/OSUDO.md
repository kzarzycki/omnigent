# Passkey-Gated `sudo` (`osudo` + `omnigent-sudo-gate`)

`omnigent-sudo-gate` lets Omnigent agents request root commands through the
owner's Inbox on **Linux** and **macOS** using stock `/usr/bin/sudo` — with
**zero 24/7 root daemon**, no Unix domain socket, and no systemd or launchd
service.

## Two-layer trust model

1. **Layer 1 — OS-enforced allowlist (`/etc/sudoers.d/omnigent`):**
   An administrator explicitly lists allowed command prefixes in standard
   `sudoers` syntax (default-deny everything else):

   ```sudoers
   Defaults!/usr/local/libexec/omnigent-sudo-gate !requiretty
   alice ALL=(root) NOPASSWD: /usr/local/libexec/omnigent-sudo-gate -- /usr/bin/systemctl *
   ```

   Stock `/usr/bin/sudo` itself rejects any disallowed command before
   `omnigent-sudo-gate` ever runs. Personal `sudo` rules in `/etc/sudoers` and
   other `/etc/sudoers.d/*` files are untouched.

2. **Layer 2 — `omnigent-sudo-gate` + Ed25519 passkey grant:**
   - Thin non-setuid wrapper `/usr/local/bin/osudo <cmd...>` resolves bare
     command names against `SECURE_PATH` and invokes
     `sudo -n /usr/local/libexec/omnigent-sudo-gate -- <cmd...>`.
   - Running as `uid 0` under `sudo`, `/usr/local/libexec/omnigent-sudo-gate`
     runs in Python isolated mode (`-I`) from root-owned
     `/usr/local/lib/omnigent-sudo-gate/`:
     1. Verifies root ownership and strict permissions on `/etc/omnigent/sudo-gate.yaml`
        (`0600`) and validates `SUDO_UID` against `allowed_uids`.
     2. Validates `--`, resolves `argv[0]` strictly against hardcoded `SECURE_PATH`
        (Linux: `/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin`;
        macOS: `/usr/sbin:/usr/bin:/sbin:/bin`, excluding `/opt/homebrew/*`),
        and hashes `argv[0]` for TOCTOU verification.
     3. Attributes the calling Omnigent session from `SUDO_UID` + parent-PID
        process tree + runner registries (including managed `tmux` terminals
        and POSIX session-leader fallback), ignoring `OMNIGENT_SESSION_ID`.
     4. Flags agent-writable or non-root executables, parent directories, and
        interpreter script arguments in `risk_warnings` (which renders a warning
        banner on the Inbox card and restricts grants to `Once`).
     5. Submits `action_kind="sudo"` to the server approval broker using a
        dedicated least-privilege per-host `osudo` token (`POST /v1/approvals/requests`
        + proxy-safe `GET /v1/approvals/requests/{id}/wait`), then verifies the
        returned Ed25519 JWT **offline** against the pinned public key for exact
        `(host_id, argv, cwd, ruid=0, rgid=0)` plus anti-replay SQLite `jti`
        tracking for `"once"` grants.
     6. Re-checks `(dev, ino, sha256)` on `argv[0]`, constructs a clean root
        environment from a strict allowlist (`TERM`, `LANG`, `LC_*`, safe `TZ`,
        `NO_COLOR`, `COLORTERM`, clean `PATH` — zero `LD_PRELOAD`/`DYLD_*`),
        writes a JSONL audit entry to `/var/log/omnigent-sudo-gate/audit.jsonl`,
        and `execve`s the exact approved `argv`.

## Installation

1. Ensure the server has `OMNIGENT_FEATURES=approval_broker` enabled and at
   least one passkey enrolled at **Settings → Passkeys**.
2. Run as your normal user to mint a dedicated per-host `osudo` token (stored
   separately from the host tunnel token):

   ```bash
   omnigent host osudo install \
     --server https://omnigent.example.com \
     --allow '/usr/bin/systemctl *' \
     --allow '/usr/bin/journalctl *'
   ```

   Non-root invocation mints the `osudo` token to a `0600` temporary file and
   prints the exact `sudo` command to complete installation.
3. Run the printed `sudo` command (validates `/etc/sudoers.d/omnigent` with
   `visudo -cf` before installing) and remove the temporary token file.

## Inspecting and removing

```bash
# Check installed files, visudo validation, allowed rules, and pinned key
sudo omnigent host osudo status

# Remove /etc/sudoers.d/omnigent, gate, wrapper, and config (leaves personal sudo untouched)
sudo omnigent host osudo uninstall --revoke-token
```
