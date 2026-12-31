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
        `osudo` stderr, which restricts nothing. Interpreters and commands that
        run other programs (`bash`, `python3`, `env`, `xargs`, `sudo`,
        `find -exec` and the like) are `Once` only as well, for the exact
        command, whatever the warnings.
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
        SQLite `jti` tracking for `"once"` grants. A
        [template grant](#command-templates) is checked against the gate's own
        catalog instead of one `argv`.
     7. Re-opens `argv[0]` `O_RDONLY`, re-verifies `(dev, ino, sha256)` on the
        open file descriptor, constructs a clean root environment from a strict
        allowlist (`TERM`, plain `LANG`/`LC_*` without `/` or `..`, standard
        IANA `TZ` names such as `UTC` or `Europe/Warsaw` with no leading `/`,
        `:`, or `..`, `NO_COLOR`, `COLORTERM`, clean `PATH` — zero
        `LD_PRELOAD`/`DYLD_*`/`PYTHONPATH`), writes a JSONL audit entry to
        `/var/log/omnigent-sudo-gate/audit.jsonl`, and executes the exact
        approved `argv` via `fexecve` (`os.execve(fd, ...)`) on Linux (or
        `execve` on macOS).

## Command templates

Routine commands differ in small ways (`df -h`, then `df -h /var`), and an exact
grant covers only one of them. When a request matches a template of the built-in
catalog, its Inbox card offers two choices:

- **This exact command**, once. This is preselected.
- **The template**, for 1 hour or until revoked, for this session or this host.
  Later commands that fit the template then run without a card.

| Template | Allows | Working directory |
| --- | --- | --- |
| `docker ps`, `docker images`, `docker system df` | display and filter options | any |
| `docker stats` | display options, and `--no-stream` is required | any |
| `docker builder prune`, `docker image prune`, `docker system prune` | `-f` and `--filter until=<age>`; never `-a`, `--all` or `--volumes` | any |
| `df` | display options and absolute paths | any |
| `du` | display options and absolute paths; never `--files0-from` or `--exclude-from` | the approved one |
| `systemctl status` | display options and unit names | any |
| `journalctl` | read-only query options; never `--vacuum-*`, `--rotate`, `--flush` or `--relinquish-var` | any |

Anything a template does not name is outside it and asks with a card, as before.
How it stays safe:

- The catalog is code in the root-owned gate runtime. The grant signs only the
  template's id, and the gate checks the resolved `argv` against its own copy
  offline: an unknown id, an option or argument the template does not list, or a
  changed directory (where it counts) is refused.
- The grant binds the executable's SHA-256, so after a package upgrade the next
  command asks again. The `fexecve` check still blocks a binary swapped after
  approval.
- Interpreters and exec wrappers can never be templates.
- Under a template grant `systemctl` and `journalctl` run with
  `SYSTEMD_PAGER=cat`, since a pager running as root can start a shell.
- The host's audit log records `template_id` beside the exact `resolved_argv`, and
  the **Grants** page revokes a template grant like any other.

A gate installed before templates existed keeps working and gets exact cards only.
Upgrade the server first, then re-run `omnigent host osudo install` on each host.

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

### Refreshing an existing install

Re-run `omnigent host osudo install` to pick up a newer gate or change the allowed
rules. It keeps the installed token and mints nothing, so you can run it through
`osudo` itself (`--print-sudo`, then replace `sudo` with `osudo` in the printed
command), and a command you never run changes nothing. This needs an `--allow`
rule that covers the command, such as `--allow-all`.

Pass `--new-token` after revoking the token, or to move the host to another server.
The old token stops working as soon as the new one is minted.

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

## How long an approval stays open

A request waits **30 minutes** for your decision by default, and never more than
**4 hours** (`14400` seconds). After that `osudo` exits non-zero and the command
does not run.

The server sets the wait for every host. Change it with
`OMNIGENT_APPROVAL_TIMEOUT_SECONDS` in the server's environment (see
[Approval broker](APPROVAL_BROKER.md)). The gate reads the card's `expires_at`
from the server and waits that long.

To give one host its own wait, pass `--timeout <seconds>` to
`omnigent host osudo install`. It is written to
`/etc/omnigent/sudo-gate.yaml` as `timeout_seconds`; a later install without the
flag removes it. A server older than this setting's 4-hour maximum rejects a
per-host value above `600`.

Upgrade the installed gate by re-running `omnigent host osudo install`: a gate
installed earlier keeps asking for 5 minutes.

## Inspecting and removing

```bash
# Check installed files, visudo validation, allowed rules, and pinned key
sudo omnigent host osudo status

# Remove /etc/sudoers.d/omnigent, gate, wrapper, and config (leaves personal sudo untouched)
sudo omnigent host osudo uninstall --revoke-token
```
