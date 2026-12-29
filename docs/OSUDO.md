# Passkey-Gated `sudo` (`osudo` + `omnigent-sudo-gate`)

`omnigent-sudo-gate` lets Omnigent agents request root commands through the
owner's Inbox on **Linux** and **macOS** using stock `/usr/bin/sudo` — with
**zero 24/7 root daemon**, no Unix domain socket, and no systemd or launchd
service.

Deciding between this and typing `sudo` in a session terminal? Start with
[Running privileged commands](PRIVILEGED_COMMANDS.md).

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
     runs in Python isolated mode (`-I`) using a verified **root-owned** Python
     interpreter (e.g. `/usr/bin/python3` or an isolated `0755 root:root` venv
     at `/usr/local/lib/omnigent-sudo-gate/venv`) and root-owned runtime
     modules in `/usr/local/lib/omnigent-sudo-gate/` — never a user-owned venv
     or user-writable `site-packages`:
     1. Before importing any third-party or Omnigent module, the launcher
        verifies using only Python stdlib that `sys.executable`, the launcher
        itself, `/usr/local/lib/omnigent-sudo-gate`, and every `sys.path`
        directory (including every parent directory and symlink target) are
        owned by `uid 0` and neither group- nor world-writable.
     2. Verifies root ownership and strict permissions on `/etc/omnigent/sudo-gate.yaml`
        (`0600`) and validates `SUDO_UID` against `allowed_uids`.
     3. Validates `--`, resolves `argv[0]` strictly against hardcoded `SECURE_PATH`
        (Linux: `/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin`;
        macOS: `/usr/sbin:/usr/bin:/sbin:/bin`, excluding `/opt/homebrew/*`),
        and hashes `argv[0]` for TOCTOU verification.
     4. Traces the calling process via `SUDO_UID` + parent-PID process tree +
        runner registries (including managed `tmux` terminals and POSIX
        session-leader fallback), ignoring `OMNIGENT_SESSION_ID`:
        - **Managed terminals:** each `tmux` server the runner launches is
          recorded in `terminal-roots.json` with its pid, start stamp, socket
          path, launching runner, and session id. A native harness (e.g. `agy`)
          whose runner was started before its session was bound is listed in
          `*.runners` with no session id; the terminal root supplies it, but only
          for a live registered runner, and never over a session the registry
          already names. The result is verified only if both files are trusted.
        - **Same-UID deployments (default):** When the runner shares a Unix UID
          with the agent, files under `~/.omnigent/daemons/` are writable by the
          agent. `session_id` read from caller-writable files is treated strictly
          as an **advisory** Inbox display hint (`session_attribution_verified: false`),
          never trusted for authorization or session-scoped grants. Grants are
          bound strictly to `(host_id, argv, cwd, ruid=0, rgid=0, caller_uid)`
          with `host` scope so forging `session_id` cannot unlock another
          session's grant.
        - **Isolated-UID deployments:** Session attribution is marked verified
          (`session_attribution_verified: true`) and eligible for `session`
          scope only when the attribution registry files and every ancestor
          directory are owned by a distinct trusted UID (e.g. `uid 0` or a
          dedicated `omnigent-runner` UID != `caller_uid`) and not writable by
          the calling agent.
     5. Flags agent-writable or non-root executables, parent directories, and
        interpreter script arguments in `risk_warnings` (which renders a warning
        banner on the Inbox card and restricts grants to `Once`). A `sh -c` /
        `bash -c` command that pipes or filters output also gets an advisory
        `shell_output_filter` entry, shown as a plain hint on the card and on
        `osudo` stderr, which restricts nothing.
        - **Interpreter script arguments:** For interpreter invocations such as
          `python3 /home/agent/script.py`, `omnigent-sudo-gate` hashes and
          descriptor-binds `argv[0]` (`/usr/bin/python3`) and flags
          `writable_script_arg`, forcing a single-use (`Once`) grant. Approving
          a command with an agent-writable script argument approves whatever
          that script file contains at execution time; review writable script
          paths carefully before approving.
     6. Submits `action_kind="sudo"` over verified TLS (using Python stdlib
        `urllib`) to the server approval broker using a dedicated
        least-privilege per-host `osudo` token (`POST /v1/approvals/requests` +
        proxy-safe `GET /v1/approvals/requests/{id}/wait`), then verifies the
        returned Ed25519 JWT **offline** against the pinned public key for exact
        `(host_id, argv, cwd, ruid=0, rgid=0, caller_uid)` plus anti-replay
        SQLite `jti` tracking for `"once"` grants.
     7. Re-opens `argv[0]` `O_RDONLY`, re-verifies `(dev, ino, sha256)` on the
        open file descriptor, constructs a clean root environment from a strict
        allowlist (`TERM`, plain `LANG`/`LC_*` without `/` or `..`, standard
        IANA `TZ` names such as `UTC` or `Europe/Warsaw` with no leading `/`,
        `:`, or `..`, `NO_COLOR`, `COLORTERM`, clean `PATH` — zero
        `LD_PRELOAD`/`DYLD_*`/`PYTHONPATH`), writes a JSONL audit entry to
        `/var/log/omnigent-sudo-gate/audit.jsonl`, and executes the exact
        approved `argv` via `fexecve` (`os.execve(fd, ...)`) on Linux (or
        `execve` on macOS).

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

   Run as a normal user in a terminal, this mints the `osudo` token to a `0600`
   temporary file, runs `sudo <absolute path to omnigent> host osudo install ...`
   for you (the absolute path matters: `sudo`'s `secure_path` hides
   `~/.local/bin`, where `uv tool install` puts `omnigent`), and deletes the
   temporary file when `sudo` exits, even if it fails.

   For scripts or non-interactive shells pass `--print-sudo` (alias
   `--no-sudo`): it prints the `sudo /absolute/path/omnigent ...` command with
   `--delete-token-file`, so the root side removes the temporary token file
   when the install ends.
3. The `sudo` run (validates `/etc/sudoers.d/omnigent` with
   `visudo -cf`, verifies root ownership of the system Python interpreter, and
   provisions `/usr/local/lib/omnigent-sudo-gate/venv` as `0755 root:root` if
   minimal gate dependencies are not already present in root-owned system
   packages). Pass `--python /path/to/python3`
   to select a specific root-owned Python 3.9+ interpreter.

   On macOS the stock `/usr/bin/python3` (3.9, root-owned) is enough: the gate
   runtime is kept 3.9-compatible and the install provisions the root-owned
   isolated venv with the gate's dependencies. Homebrew and `uv` Pythons are
   user-owned and are never trusted by the gate.

### Installing on a secondary host (CLI not logged in)

If the target host's local `omnigent` CLI is not logged in to the server (so
minting directly fails with `HTTP 401`), either run `omnigent login <server>`
on that host, or mint a token from a host that is already logged in:

```bash
# On a logged-in host, using the target host's id:
omnigent host osudo mint \
  --server https://omnigent.example.com \
  --host-id <target-host-id> \
  --output osudo.token

# Copy osudo.token (mode 0600) to the target host, then run there:
omnigent host osudo install \
  --server https://omnigent.example.com \
  --host-id <target-host-id> \
  --token-file osudo.token \
  --allow '/usr/bin/systemctl *'
```

### Broad mode: `--allow-all`

Per-binary `--allow` rules stay the default. For ad-hoc admin work (for
example editing `/etc/omnigent/.env`) where enumerating binaries is
impractical, opt in explicitly:

```bash
omnigent host osudo install --server https://omnigent.example.com --allow-all
```

This writes one rule, `alice ALL=(root) NOPASSWD: /usr/local/libexec/omnigent-sudo-gate -- *`,
validated with `visudo -cf`. `--allow-all` cannot be combined with `--allow`,
and `--allow '*'` is still rejected. Layer 1 then no longer narrows commands, so
the real control is Layer 2, unchanged: every call needs a passkey approval in
the Inbox showing the exact resolved binary and argv, the gate still verifies
root-owned executables, scrubs the environment, requires session attribution,
and writes the JSONL audit log. `osudo status` reports `allow_all`. Re-run
install with `--allow` rules to narrow again.

## Inspecting and removing

```bash
# Check installed files, visudo validation, allowed rules, and pinned key
sudo omnigent host osudo status

# Remove /etc/sudoers.d/omnigent, gate, wrapper, and config (leaves personal sudo untouched)
sudo omnigent host osudo uninstall --revoke-token
```
