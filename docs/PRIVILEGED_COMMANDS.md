# Running privileged commands

Sometimes a task in an Omnigent session needs root: installing a package,
restarting a service, reading a system log. There are two supported ways to do
it:

- **Interactive `sudo`:** you type the command, or your password, into a
  terminal in the session.
- **`osudo` approval cards:** the agent asks to run one command, and you
  approve or deny it from your Inbox.

For how `osudo` works inside, see [OSUDO.md](OSUDO.md). This page helps you
choose and configure.

## Quick decision

| | Interactive `sudo` | `osudo` approval cards |
| --- | --- | --- |
| Best for | One-off admin work, troubleshooting at the keyboard | Repeated or remote tasks that agents run while you are away |
| Setup | None, if your user already has `sudo` rights | Approval broker on the server, plus one install per host |
| Unattended flows | No: someone has to type | Partly: a new command waits for your approval; a reusable grant lets the same command run again without a card |
| What you authorize | The terminal: anything typed there while the ticket is valid | An exact command and working directory, or a built-in template of a routine read-only or prune command |
| Revocation | `sudo -k` in that terminal | Deny the card, revoke grants on the **Grants** page, or uninstall |
| Audit trail | The host's system auth log | The approval broker's records and `/var/log/omnigent-sudo-gate/audit.jsonl` on the host |

## Option 1: interactive `sudo` in a session terminal

Open a shell terminal (for example `bash`) in the session and use `sudo` as
you would over SSH:

```bash
sudo -v                       # enter your password once
sudo apt-get install -y jq    # reuses the cached ticket
sudo -k                       # forget the ticket now
```

This is standard `sudo`; Omnigent adds nothing to it. After you authenticate,
`sudo` caches a ticket, by default for that terminal only. How long it lasts
comes from your host's PAM and `sudoers` settings (`timestamp_timeout`,
commonly 5 to 15 minutes), and `sudo -k` ends it early.

**Use it when** the task is a one-off, you are at the keyboard anyway, you are
debugging interactively, or you don't want to set anything up on the host.

**Trade-offs:**

- Remote or unattended work stops at the password prompt until you type.
- The cached ticket stays usable in that shell until it expires. A session
  terminal is not private to you: an agent with terminal tools in the same
  session can read it and type into it. Run `sudo -k` as soon as you finish.

## Option 2: `osudo` approval cards

The agent runs `osudo <command>`. The host checks the command against an
allowlist that only root can edit, then you get an Inbox card showing the
resolved command and working directory. Nothing runs until you approve.

Setup needs the approval broker on the server (see
[APPROVAL_BROKER.md](APPROVAL_BROKER.md)) and, on each Linux or macOS host:

```bash
omnigent host osudo install \
  --server https://omnigent.example.com \
  --allow /usr/local/sbin/restart-web
```

Follow [Installation in OSUDO.md](OSUDO.md#installation) for prerequisites,
logging in from a second host, `status` and `uninstall`. Each install writes
the allowlist anew, so pass every rule you want to keep.

### Choose how much to allow

From safest to broadest:

#### 1. Pinned wrapper scripts (recommended default)

Put each multi-step root procedure in a small script that only root can change,
and allow that script alone:

```bash
sudo mkdir -p /usr/local/sbin
sudo install -o root -m 0755 restart-web.sh /usr/local/sbin/restart-web

omnigent host osudo install \
  --server https://omnigent.example.com \
  --allow /usr/local/sbin/restart-web
```

The agent then runs `osudo /usr/local/sbin/restart-web`. A rule with no
trailing `*` allows no extra arguments.

You get one card with a name you recognize instead of a string of long
commands, which is what keeps you reading them. The card shows the script's
path, not its contents, so review the script before you install it. Keep it and
its parent directories root-owned and not writable by the agent, and don't let
it run files the agent can edit.

#### 2. Scoped command additions

Allow specific operational binaries:

```bash
omnigent host osudo install \
  --server https://omnigent.example.com \
  --allow /usr/local/sbin/restart-web \
  --allow '/usr/bin/journalctl -u web.service --no-pager' \
  --allow '/usr/bin/systemctl restart web.service'
```

Spell out the arguments where you can. `/usr/bin/systemctl *` or
`/usr/bin/docker *` is far wider than it looks: either one can be used to get
full root on the host.

#### 3. `--allow-all`

```bash
omnigent host osudo install --server https://omnigent.example.com --allow-all
```

Any agent on the host can now **request** any root command, and your approval
card is the only gate. Keep it for dedicated development boxes. Never use it on
production hosts or hosts that hold sensitive data.

### Before you approve a card

- **Duration.** The card preselects **1 hour** where it can. Pick **Once**
  unless you want the same command, in the same directory, to run again without
  asking. **Until revoked** lasts until you remove it on the **Grants** page.
  Shells, interpreters and commands that run other programs only offer **Once**.
- **Covers.** For routine commands such as `docker ps` or `df`, the card preselects
  this exact command, once, and also offers a
  [template](OSUDO.md#command-templates) that lets later variants run without a card.
- **Scope.** In the default setup, where the agent and the runner share a Unix
  user, a reusable grant applies to the whole host: any session there can use
  it. See the [trust model](OSUDO.md#two-layer-trust-model).
- **Warnings.** A banner about writable files means the agent could change what
  you are approving. Those cards only offer **Once**.
- **Timeouts.** A card that nobody answers expires (after 5 minutes by
  default) and the command is refused.

## Advanced / Experimental: use at your own risk

Both options let software you don't fully control get close to root. They are
reasonable tools when you know what they do and don't protect. `osudo` and the
approval broker behind it are still evolving: expect flags, cards and file
layouts to change, and re-check your setup after upgrades.

| Risk | What can go wrong | Safe default |
| --- | --- | --- |
| Cached `sudo` ticket | Someone or something with access to your terminal runs root commands without a password | Keep the default per-terminal ticket and short timeout; run `sudo -k` when done; avoid `NOPASSWD: ALL` |
| Approval fatigue | You approve a long command, hash or path you did not really read | Wrap procedures in named scripts; choose **Once**; deny anything you can't explain |
| Broad allowlist | `--allow-all`, or an allowed `python3`, `bash` or `sh`, lets one approval run arbitrary code as root | Allow pinned scripts or exact commands; never allow a general interpreter or shell |
| Reusable grants | A command runs again later, from another session, without a card | Review the **Grants** page and revoke what you no longer need |
| Changing files | A script argument the agent can edit changes what runs after you read the card | Keep privileged scripts root-owned; read writable files before approving |
| Shared Unix user | The agent can reach anything your user can, including your terminals | For stronger isolation, run agents under a separate user, VM or container without your `sudo` rights |

If you are unsure, start with interactive `sudo` for one-off work. Move to
`osudo` with one or two pinned scripts once you find yourself repeating a
task.
