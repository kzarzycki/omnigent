# Claude Code cloud sessions as an Omnigent agent

**Status: experimental.** It relies on undocumented claude.ai endpoints, so it can break without notice; see Limits.

`claude_cloud_acp.py` is a stdio ACP server. When Omnigent runs it as an
`acp:<slug>` agent, the agent runs in a Claude Code cloud session
(claude.ai/code) on Anthropic's infrastructure and on your claude.ai plan,
while the conversation shows up in Omnigent.

| Omnigent | Cloud session |
|---|---|
| First prompt | `POST /v1/code/sessions` (falling back to `POST /v1/sessions` on 400/404/405/422, as Claude Code 2.1.334 does; that route takes each event as `{"type": "event", "data": …}`, and when both fail the error carries both refusals) with the repo as a `git_repository` source, an `environment_id`, `config.model` / `config.effort_level`, and first events for attribution (`apply_flag_settings`) and, when asked, `set_permission_mode`. The repo URL, ref and environment come from `session/new` `_meta` (`remote_url`, `ref`, `environment_id`, `permission_mode`, `push_branch`, `push_existing_branch`), else `CLAUDE_CLOUD_REMOTE_URL` / `CLAUDE_CLOUD_REF` / `CLAUDE_CLOUD_ENVIRONMENT_ID` / `CLAUDE_CLOUD_PERMISSION_MODE`, else the session cwd's git checkout (`origin`, current branch, `.claude/settings.local.json`). A start that names its remote needs no local checkout, folder trust or terminal. Calls send `x-organization-uuid` from `~/.claude.json` (`oauthAccount.organizationUuid`) or the credentials file |
| Model and effort | The bridge advertises `haiku`, `sonnet` and `opus` in `session/new.models`. Omnigent's pick (or the spec's `model`) arrives as `session/set_model` before the first prompt, and the bridge creates the cloud session with `claude --cloud … --model <pick>`; a full model id passes through too, and with no pick the account default applies. The CLI fixes the model at creation, so a later turn that picks a different model fails with a message saying so (Omnigent ignores a refusal of `set_model` itself). A session resumed after a bridge restart keeps the model it started on, with a note, since the original model isn't recorded. The model the cloud ran on shows as a `[cloud] model: …` thought line from the session's init event. Effort: the bridge advertises an `effort` config option (`low`, `medium`, `high`, `xhigh`, `max`, the levels `claude --effort` takes). Omnigent's `reasoning_effort` arrives as `session/set_config_option` before the first prompt and the bridge creates the cloud session with `--effort <level>`; any other level is refused before a cloud session exists, with a message naming the allowed levels, and a later turn that picks a different level fails like a different model does. `CLAUDE_CLOUD_EFFORT` (an `env_passthrough` entry) stays as the default for sessions that pick none; the cloud reports no effort back, so only the flag is verified, not the level it ran at |
| Later prompts | `POST /v1/code/sessions/{id}/events` with a `user` event, the call the CLI's own interactive client makes. Any process with the login can send, so nothing depends on the creating process staying alive. Because ACP `session/prompt` is strictly turn-boundary (`supports_live_message_queue()` is `False`), messages sent while a turn is running are buffered by the runner until that turn ends and reported with `delivery: "queued"` and `queued_behind_turn: true` instead of `"delivered"` |
| Cancel | The same endpoint with a `control_request` of subtype `interrupt`. The running tool is stopped and the turn ends with `error_during_execution`. Omnigent terminates the agent process right after `session/cancel`, so the bridge sends the interrupt at once, and finishes sending it when EOF or SIGTERM arrives first. A cancel, archive or delete that comes while the cloud session is still being created has no id to go to, and Omnigent may kill the bridge before the API answers. So the create call runs in a detached process (`--create`), which outlives the bridge and then interrupts the new session, archiving it too when the Omnigent session ended. Nothing else stops the cloud session: a bridge that is terminated without a cancel, or that loses the network, leaves the turn running |
| Resume | The first answer starts with a `cloud session: https://claude.ai/code/<id>` line, sent as soon as the session exists, so a turn that fails still leaves it in the transcript. A new bridge process that gets Omnigent's replayed transcript finds that line and sends only the latest message to the same cloud session. A respawned bridge prompted with an old ACP session id finds the cloud session in `$XDG_STATE_HOME/claude-cloud-acp/sessions.json`. A prompt that starts with that line adopts an existing cloud session |
| Catching up | A bridge that is new to its cloud session reads the session's event log before it sends. When turns were never mirrored to their end (the last still runs, or they ended while no bridge was there), the bridge mirrors them first, from the oldest one's message on, so a session cut off several times in a row loses none of them. It leaves out the text that the transcript Omnigent replays already ends with: a failed turn keeps what it said before its last tool call. When the last message is exactly the one it was asked to send (a retry after a failed turn), it sends nothing more, so the task does not run twice. A turn counts as seen only once its response has gone to Omnigent, so a bridge that dies just before is covered too, and one that dies during the session's first turn. A cloud session created on another host has no such record here, so its finished turns are not shown again. The same check runs in a bridge whose own last turn failed; it shows again what the failed turn had already read, because Omnigent drops what a failed turn showed after its last tool call. Control requests that were answered, or whose turn has ended, are not run again; one that still waits is answered, also when it came before the message (an MCP handshake the stopped bridge never answered). A tool call runs at most once on this host: its result is kept under `answers/` in the state directory until the cloud session has it and a day longer (a second bridge may have listed the request as open just before the answer arrived, and then sends the kept result), and a call that a bridge restart cut short, or whose kept result is incomplete, fails with a message that it may have taken effect |
| Cut-off turn | A cloud session that waits too long on the host (a tool call or a permission while the laptop sleeps) loses its sandbox. The next event starts a new CLI, which waits for a message, and the turn never gets a `result`. The bridge sees a new CLI start after the turn produced output, waits for 30 seconds in a row with nothing from the turn and no answer of its own under way, and then posts one note that asks the session to check what is done and continue. In a catch-up, a retried message is replaced by that note, and that is its one continuation. A second cut-off in the same turn fails the turn |
| Archived session | A send that gets `409 session_not_active` unarchives the session and resends. History comes back, but files and the repo checkout from before the archive are gone. An idle or stopped VM re-provisions by itself on the next send |
| Ending and naming | A cancel, a runner restart and an idle exit leave the cloud session running; the bridge learns that a session *ended* only from Omnigent. When a session of this agent is archived (the UI, `PATCH /v1/sessions/{id}`, `sys_session_close` and a scheduled run's archive-when-done all end there), the server sends its runner a `session_ended` event after the archive's undo grace, and the runner forwards it to the bridge as the request `_omnigent/session_ended` (advertised in `initialize` as `omnigentSessionEnded`). The bridge archives each cloud session it holds, once, with its own claude.ai login, so the server host needs neither the login nor this file. One already archived counts as done, and a failed call is logged without undoing the archive. An idle-exited bridge is started again just to be told: the runner sends the request with the ACP session id, and the fresh bridge finds that session's cloud session in its state file, or logs that it has none and answers without archiving. A harness respawned after its idle reaper, with no idle exit before it, has no ACP session until its next turn and so nothing to tell the bridge: archive that session with `--archive`. A bridge that exited for any other reason is not started, and a cloud session is not archived when the runner or its harness is already gone at that point; archive those by hand with `python3 claude_cloud_acp.py --archive <target>...` (`POST /v1/code/sessions/{id}/archive`), and whatever names a session can run `--title "<title>" <target>` (`PUT /v1/code/sessions/{id}` with the title, the CLI's own rename). A target is a cloud session id, its claude.ai URL, or `-` for an Omnigent transcript on stdin, whose last `cloud session:` line names the session. A target that names none fails the command before any call |
| Transcript | `GET /v1/code/sessions/{id}/events/stream` (server-sent events), from the sequence number of the posted message, reconnecting from the last event seen (after 1 s, doubling up to 30 s while the failures last); assistant text, thinking, tool calls and tool results become ACP `session/update`s; the `result` event ends the turn |
| MCP servers | Omnigent's own tools come as an HTTP server, the tool relay already listening in the session's harness worker: the bridge declares `omnigentMcpOverHttp` and calls it directly, so no `serve-mcp` process runs. Each stdio server in `session/new.mcpServers` runs on this host. The bridge registers it in the cloud session as an SDK MCP server (`mcp_set_servers`) and answers the CLI's `mcp_message` requests from that process. The traffic goes VM → Anthropic → bridge, so the VM needs no route to this host or the tailnet. A new bridge re-registers the servers on its first turn. Omnigent's `sys_os_*` tools are hidden: they act on this host, and the VM has its own shell and files. A new session takes the real first prompt as its own initial prompt, never as a later message, which the cloud shows as another session's; its `mcp_set_servers` goes among the creation events, ahead of that prompt |
| Permission requests | A `can_use_tool` request for a tool of a served MCP server is allowed; Omnigent applies its own policy when its relay runs the tool. Any other goes to Omnigent as `session/request_permission`: policy, then an approval card |
| Provisioning steps | `env_manager_log` lines, shown as thoughts |

The bridge stores no credential. Create goes through the `claude` CLI and its own
login. Sends and reads use that same login's access token, read from
where the CLI keeps it: the `Claude Code-credentials` keychain item for `$USER`
on macOS, or `~/.claude/.credentials.json`.

## Setup

1. Sign in with a claude.ai account that has cloud sessions: `claude auth login`.
2. Register the agent in `~/.omnigent/config.yaml`:

   ```yaml
   acp:
     agents:
       - name: Claude Cloud
         command: python3 /path/to/integrations/claude-cloud-acp/claude_cloud_acp.py
         # omnigent_mcp defaults to true: Omnigent's tools are served from this host
         inject_system_prompt: false  # Omnigent's prompt names local tools the VM lacks
         cancel_on_abandon: false     # a turn that fails on this side leaves the cloud session running
   ```

3. Use an agent spec with harness `acp:claude-cloud` and no local sandbox. The
   bridge needs a pseudo-terminal, the keychain and `~/.claude`, and the
   default seatbelt sandbox blocks `/dev/ptmx`:

   ```yaml
   spec_version: 1
   name: claude-cloud
   executor:
     type: omnigent
     config:
       harness: acp:claude-cloud
   os_env:
     type: caller_process
     sandbox:
       type: none
   ```

4. Start the session with a git checkout as its workspace, because the bridge
   runs `claude --cloud` there. The cloud session gets the committed state of
   that checkout: a clone of its GitHub remote, or a seed bundle when there is
   none. Claude Code must already trust the folder (run `claude` there once).
   The bridge never answers the trust prompt and fails with that instruction
   instead.

Each session has its own runner, bridge and harness worker. With `shared_worker: true` in
the `config.yaml` entry (off by default), the host's top-level sessions of that agent share
one of each, and one more working session costs about 2 MB instead of a whole set of
processes. The host has to reconnect to the server after the entry changes.

- **Who shares:** sessions with the same owner, provider configuration and launch settings.
  A sandboxed or resource-limited session, and one a CLI passed its own environment to,
  keeps processes of its own.
- **What stays apart:** files, terminals, MCP servers, tools, approvals, cancel, archive and
  the cloud source belong to the session that asked. Ending one session leaves the others'
  turns running; the last one to leave ends the runner.
- **What is shared:** the processes' fate. When the runner is killed, each running turn
  fails, and the next message in each session picks its cloud session up again. A killed
  worker or bridge is replaced, as described below.

The command must not depend on the session's workspace, because the shared bridge starts in
the temporary directory. `omnigent debug logs --session` finds the shared runner's log for
each of its sessions.

When a shared worker or bridge is killed, the runner starts it again and picks up every running
turn, once: it sends each prompt again, and the bridge, which records each prompt's Omnigent
message id in its state file, shows that turn from its start instead of posting the message. The
session shows only what it did not have yet. A tool call that was running is not run again: the
cloud agent is told that it may have taken effect. An open approval card is replaced by a new one.
A turn whose process is killed again fails, and the next message picks its cloud session up. Only
a bridge killed in the instant between the cloud's answer to a post and the record of it can post
a message twice. Any ACP agent with a shared worker gets the same once it declares
`omnigentPromptPickup` in its `initialize` capabilities and recognises a repeated
`_meta["ai.omnigent/inputItemId"]`; without that, the turn fails as before.

An idle bridge exits after `CLAUDE_CLOUD_IDLE_EXIT_S` seconds (default 60, `0` keeps
it), taking its MCP server child with it, and a bridge whose runner is gone exits
at once. The runner's worker for the session (the harness process that drives the bridge)
ends with it, so an idle session holds no process on the bridge host (shared ones, once every
session on them is idle). The next message starts
a worker and a new bridge, which re-attaches the same cloud session from the replayed
transcript's `cloud session:` line. A session archived while it holds no worker still reaches
its cloud session: the runner starts a worker just to deliver `session_ended`, which finds the ACP
session the idle worker noted and tells a fresh bridge, as it does for any idle-exited bridge.
A worker that is ending (it has marked itself, but its process is still there) counts as gone: the runner
waits for its exit before it looks for a worker, so an archive or a new message in that window
goes to the next worker and the same cloud session. The runner needs the session's agent spec
for this start, which it keeps in memory: after a runner restart, an archive of an idle-exited
session does not reach the cloud session (archive it with `--archive`).

### Another bridge host

Any host can bridge cloud sessions; this spreads the per-session memory over several
machines. Repeat the setup above on each one:

- **A login of its own.** Run `claude auth login` on that host. Never copy a
  credentials file: two hosts sharing one refresh token can log each other out.
- **The same `Claude Cloud` entry** under `acp.agents`, with `inject_system_prompt: false`.
  Omnigent refuses to create a session for
  `acp:claude-cloud` on a host that does not report this entry, naming the agent.
- **A pinned, trusted launch dir.** Put `remote.defaultEnvironmentId` in the launch dir's
  `.claude/settings.local.json`, and run `claude` there once to trust the folder.
- **A current Omnigent build** on the host, so it reports each ACP agent under its own
  `acp:<slug>` key; the server checks that key at create.

A session stays on the host it started on, because the bridge keeps its session map and
its at-most-once tool-call record in that host's own state directory.

Offline check of the event mapping: `python3 claude_cloud_acp.py --self-check`.

Memory a session takes on its bridge host, by process (Linux): `python3 memory.py report` reads a
live host's processes; `python memory.py bench --sessions 1,5,10`, from the repo's venv, measures
working and idle sessions on a local stack with a fake sessions API.

Live scenarios, each starting real cloud sessions: `python3 e2e.py
turns|restart|respawn|archived|cancel|teardown|detach|subagent <checkout>` and
`python3 e2e.py untrusted`. The
tapes in `demo/` record them with [VHS](https://github.com/charmbracelet/vhs):
`vhs demo/omnigent.tape -o "$tmp/omnigent.mp4"`, run from this directory. The tapes
read a trusted git checkout with a GitHub remote from `$DEMO_CHECKOUT`, and the agent
specs from `$DEMO_AGENT` and `$DEMO_AGENT_SANDBOXED` (the same spec without `sandbox`).

## Policy

Commit this to the repo the cloud session clones, so its built-in tools ask
Omnigent first:

```json
{
  "permissions": {
    "ask": ["Bash", "Write", "Edit", "MultiEdit", "NotebookEdit", "WebFetch"]
  }
}
```

The bridge forwards each `can_use_tool` request as `session/request_permission`.
Omnigent evaluates the agent's `tool_call` policies against the native tool
name (`Bash`, `Write`; the built-in policies already match them), then shows an
approval card unless the session runs in `bypassPermissions`: set it per session
with `permission_mode` on the session create request (`POST /v1/sessions`), or
for every session with `permission_mode: bypassPermissions` in the agent spec's
`executor.config`. The `acp.agents` entry takes the same `permission_mode` line
and writes it into the picker agent's spec, so a session that names no mode
starts in it, and a request for a stricter mode still tightens it. Policy runs
first in all of these, so a policy deny still denies.
A card left unanswered for 30 minutes denies the call. Tools the CLI treats as
read-only, such as `Read` and `Grep`, never ask.

## Limits

- **Policy:** the cloud CLI runs the VM's built-in tools (Bash, edits) without
  asking the client unless the repo's committed `.claude/settings.json` lists
  them under `permissions.ask`, or the CLI's own sensitive-file check fires (an
  edit to a dotfile config such as `.pre-commit-config.yaml`); that check asks
  whatever the rules say. With those rules, each call goes to Omnigent's TOOL_CALL
  policy and approval card (see [Policy](#policy)). Under Omnigent's own
  `bypassPermissions`, Omnigent answers that request (policy first), which is what
  removes those cards. The CLI does not apply SDK hooks
  (`initialize` answers `hooks_applied: false`), and user-level `~/.claude`
  settings do not reach the VM.
- **Permission mode:** a cloud session has
  [no bypass mode](https://code.claude.com/docs/en/permission-modes#switch-permission-modes).
  A start can name one for the cloud session (`permission_mode` in `_meta`, or
  `CLAUDE_CLOUD_PERMISSION_MODE`); the bridge sends `bypassPermissions` and `auto`
  only. The start runs either way, and its reply carries one line when the mode was
  not set: the cloud's error for a sent mode it refuses, or that the bridge does
  not send that mode. The bridge also re-sends `set_permission_mode` on re-attach
  and after a worker restart when `system:init` reports a different mode, stopping
  after a refusal (which surfaces `[cloud] permission mode … was not set` in the
  reply). This is separate from Omnigent's session `permission_mode`, which is not
  forwarded to the VM.
- **Undocumented API:** the events endpoints are not part of the documented
  public API, so they can change without notice. Sends go out unsigned and
  without a trusted-device token; an account whose sessions require either gets
  the send refused.
- **Host tools while the host is away:** a tool served by this host, or a
  permission request, cannot be answered while the laptop sleeps. Seen once:
  after 28 minutes of waiting, the cloud had dropped the sandbox and the turn.
  The bridge then continues the session (see Cut-off turn), and the agent
  repeats the tool call. Work that needs no host tool runs on.
- **Messages typed in claude.ai:** the bridge ends a turn at the first `result`
  after its message. A message someone types in the web UI while that turn runs
  is queued in the cloud and runs after it; Omnigent shows that queued turn only
  as part of the next message's catch-up.
- **Tool calls across hosts:** the at-most-once record is a file on this host.
  When the session moves to a bridge on another machine while a tool call waits,
  that bridge runs the call again.
- **Child sessions:** an agent spec with `spawn: true` gives the cloud agent
  `sys_session_create` and `sys_session_send`; `config_path` is resolved on the
  Omnigent host.
- **Long tool calls:** while a turn waits on the cloud, the bridge sends an
  empty thought every 60 s, so Omnigent's 300 s idle timeout
  (`HARNESS_ACP_PROMPT_TIMEOUT_S`) never ends a turn whose tool call runs
  longer. While a tool call is open that thought carries
  `_meta["omnigent/toolWait"]`, which also holds off Omnigent's turn watchdogs
  (`HARNESS_TURN_TIMEOUT_S`, `HARNESS_TURN_ABSOLUTE_TIMEOUT_S`); the bridge
  leaves it out once the stream has been silent for
  `OMNIGENT_CLOUD_TOOL_STALL_TIMEOUT_S`.
- **Stalled sessions:** a turn has no time limit while its cloud session shows
  life: any event on its stream (a `tool_progress` heartbeat comes every 90 s
  during a long `Bash` call), or a control request the bridge is still
  answering, such as a long Omnigent tool call or an approval card. After
  `CLAUDE_CLOUD_STALL_TIMEOUT_S` (30 minutes) with neither, the turn fails and
  names the cloud session, which is left as it is. While a tool call has no
  result yet the limit is `OMNIGENT_CLOUD_TOOL_STALL_TIMEOUT_S` instead (90
  minutes, never below the other one), since a long call may send nothing until
  it ends; the error then names the open calls. Only time the session could
  be reached counts: while this host sleeps or has no network the turn waits,
  says so in a thought, and catches up from the stream when the network is
  back. A stream the API refuses (an expired login) does count, and the error
  names the reason.
- **Server restarts:** the bridge runs under the host's runner, not the server,
  so a server restart leaves a running turn running and its output reaches the
  session once the runner reconnects. A host restart does the same with
  `host.keep_runners_on_restart` on, the default for a host that runs as a
  service; without it the cloud session still works
  on, and its output waits for the next message, as below.
- **A turn Omnigent gives up on:** when a turn fails or times out on Omnigent's side, or its
  runner or host stops, the cloud session works on: the bridge declares
  `omnigentPromptPickup`, so only Stop cancels, unless the agent's config sets
  `cancel_on_abandon: true`. The session then shows a failed turn while the cloud session
  works on; the next message mirrors what it did. A new bridge leaves out the text the transcript has;
  the same one shows it once more.
- **While no bridge is attached:** a tool call to an MCP server on this host,
  or a permission request, waits in the cloud session until a bridge answers
  it. A request that the CLI gave up on, in a turn that still runs, is answered
  late once. A Stop that the network drops is sent again while the bridge
  lives, and is lost when the bridge is stopped first.
- **After a failed turn:** Omnigent drops a failed turn's output, `cloud session:`
  line included, and replays the transcript into a new bridge. The bridge
  records each cloud session it creates under the first prompt and working
  directory. A new bridge whose replay starts with exactly that prompt, in the
  same directory, continues the same cloud session rather than starting
  another.
- **Stream reader:** one per cloud session for the bridge's life, so control
  requests are answered between turns too. MCP requests to one server are
  handled one at a time.
- **Sub-agents:** each `Agent` call (`Task` before its rename) is an Omnigent child
  session of its own, titled by the call's description (colons replaced) and ended by
  its result, or for a background call by its task notification. The helper's tool calls go
  to that child; its text stays inline as thoughts.
- **Forks (untested):** a forked Omnigent conversation carries the marker
  line, so both forks should drive the same cloud session.
- **Workspace:** a child session started with `sys_session_create` runs the
  bridge in the parent's workspace; when that is not a git checkout, the VM
  starts in `/home/user` with no repo.
- **Token lifetime:** only the default Claude config dir is supported. The
  bridge reads the CLI's access token but never refreshes it; the CLI does,
  whenever it runs. A token that expires with no `claude` run in between
  fails the next send or stream reconnect.

Environment overrides: `CLAUDE_CLOUD_CLI`,
`CLAUDE_CLOUD_STALL_TIMEOUT_S`, `OMNIGENT_CLOUD_TOOL_STALL_TIMEOUT_S`,
`CLAUDE_CLOUD_TOKEN`, `CLAUDE_CLOUD_API_BASE`. One set on the host reaches the
bridge only when the agent's `env_passthrough` names it.
