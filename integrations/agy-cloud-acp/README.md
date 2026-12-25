# Google Antigravity Remote Agents as an Omnigent ACP agent

Drives Google Antigravity Remote Agents (`aicode.googleapis.com/v1alpha/remote:*`
and `agy --remote-agent`) as an Omnigent ACP agent.

`agy_cloud_acp.py` is a standard-library-only stdio ACP server, analogous to
`integrations/claude-cloud-acp/claude_cloud_acp.py`. When Omnigent runs it as an
`acp:<slug>` agent, the agent executes inside an isolated, Google-managed Linux
Devbox VM on your Google AI Pro / Ultra subscription, while the conversation and
host-bridged Omnigent MCP tools appear natively in Omnigent.

## How it works

| Omnigent | Google Antigravity Remote Agents |
|---|---|
| Auth | Reuses `agy`'s existing Google OAuth login (`~/.gemini/antigravity-cli/antigravity-oauth-token`), refreshing via `agy models` when near expiry. The OAuth token never enters the cloud VM. |
| Model catalog & switching | `GET /v1alpha/remote:listAvailableModels` advertises the full remote model catalog. `sendUserCascadeMessage` accepts `configOverrides.model` per turn, so mid-session model/effort switching works natively. |
| Launch directory | `agy --remote-agent` starts in an empty directory next to the state file (`launch-cwd`), which the bridge adds to `trustedWorkspaces` in `~/.gemini/antigravity-cli/settings.json`, so the folder-trust prompt never blocks a launch. Other settings are kept. A launch that times out reports the end of the terminal output. |
| GitHub repo attachment | Detects `owner/repo` and branch from `session/new.cwd` (or `AGY_CLOUD_REPO`), matches against `GET /v1alpha/remote:listAvailableResources?type=github`, and attaches the repo to the remote project so Google clones it into the Devbox automatically. The checkout's branch is sent as `defaultBranch` only when `origin` has it. If GitHub OAuth is not connected yet, prints a one-line setup link (`https://antigravity.google.com/remote/customizations/plugins/github`) and continues cleanly. |
| First prompt | Ensures a remote project with `ProjectConfig.setupScript` (`remote:createProject` / `updateProject`), starts the remote session via `agy --remote-agent --project=<id> [--model=<m>] -i <prompt>` on a short-lived PTY (concurrent launches do not wait for each other; a launch that sits silent on an empty prompt box is killed and retried, up to 3 attempts within the 90 s limit), discovers the `cascadeId` as the new `GET remote:listConversations` entry whose `GET remote:getConversation` holds the unique `[omnigent-launch:<id>]` tag appended to that prompt, and closes the local CLI view. |
| Subsequent prompts & catch-up | Before sending, inspects `GET /v1alpha/remote:getConversation` to mirror any unseen progress from a turn that ran without a bridge, and skips resending if the cloud already received the prompt. New turns post to `POST /v1alpha/remote:sendUserCascadeMessage`. |
| Streaming, permissions & usage | `POST /v1alpha/remote:streamAgentStateUpdates` streams `AgentStateUpdate` frames into ACP `agent_thought_chunk`, `agent_message_chunk`, `tool_call`, `tool_call_update`, per-turn `usage` from `metadata.modelUsage`, and `session/request_permission` (answered via `POST /v1alpha/remote:handleCascadeUserInteraction` when using non-turbo presets). Offline drops pause the stall timer and reconnect automatically. |
| Cancel & teardown | `session/cancel` -> `POST /v1alpha/remote:cancelCascade` (`killBackgroundTasks: true`). `_omnigent/session_ended` -> `POST /v1alpha/remote:deleteConversation`. |
| Omnigent MCP tools | `ProjectConfig.setupScript` starts a loopback broker on `127.0.0.1:18765` and installs `/usr/local/bin/omni-mcp` inside the Devbox. During active turns, `agy_cloud_acp.py` polls `POST /v1alpha/remote:fetchSandboxPort` over `aicode.googleapis.com` and executes calls at-most-once (persisted under `$XDG_STATE_HOME/agy-cloud-acp/answers/`) on the local Omnigent `serve-mcp` stdio child (`sys_os_*` hidden). Zero inbound ports, zero tailnet, and zero Omnigent credentials inside the VM. |

## Setup

1. Sign in to `agy` with a personal Google Account on Google AI Pro or Ultra.
2. Connect GitHub OAuth once on Antigravity Remote Agents at
   `https://antigravity.google.com/remote/customizations/plugins/github` (or run
   `agy --remote-agent` -> `/plugin`), then verify readiness:
   ```bash
   python3 integrations/agy-cloud-acp/agy_cloud_acp.py --check
   ```
3. Register the agent in `~/.omnigent/config.yaml`:

```yaml
acp:
  agents:
    - name: Agy Cloud
      command: python3 /path/to/integrations/agy-cloud-acp/agy_cloud_acp.py
      inject_system_prompt: false
      cancel_on_abandon: false
```

4. Create an agent spec with `harness: acp:agy-cloud` and `os_env.sandbox.type: none`.

## Environment overrides

- `AGY_CLOUD_PROJECT_ID` — pin an existing remote project ID instead of auto-managing one per repo.
- `AGY_CLOUD_REPO` — override auto-detected `owner/repo` from `cwd`.
- `AGY_CLOUD_SETUP_SCRIPT` — path to an extra bash script appended to `ProjectConfig.setupScript`.
- `AGY_CLOUD_PERMISSION_PRESET` — defaults to `AGENT_PERMISSION_PRESET_TURBO`.
- `AGY_CLOUD_IDLE_EXIT_S`, `AGY_CLOUD_STALL_TIMEOUT_S`, `AGY_CLOUD_MCP_PORT`, `AGY_CLOUD_CLI`, `AGY_CLOUD_TOKEN_FILE`, `AGY_CLOUD_API_BASE`.

## Verification

- Account readiness check:
  ```bash
  python3 integrations/agy-cloud-acp/agy_cloud_acp.py --check
  ```
- Offline self-check (no network or credentials):
  ```bash
  python3 integrations/agy-cloud-acp/agy_cloud_acp.py --self-check
  ```
- Offline unit tests:
  ```bash
  uv run --no-sync pytest -q -p no:cacheprovider tests/inner/test_agy_cloud_acp.py
  ```
- Live end-to-end ACP check (boots a temporary Google Devbox, proves the
  `fetchSandboxPort` host<->Devbox MCP tunnel, mid-session model switch, and
  cleanup):
  ```bash
  python3 integrations/agy-cloud-acp/e2e.py
  ```

## Known limits

- **Undocumented API:** `aicode.googleapis.com/v1alpha/remote:*` is undocumented
  and may change without notice.
- **Session creation uses `agy --remote-agent -i` on a PTY** because direct
  `POST remote:startCascade` currently returns `FAILED_PRECONDITION` without
  internal client state.
- **Account eligibility:** Google AI Pro / Ultra personal accounts only (not
  Google Workspace or free tier).
- **VM sizing:** Google Devbox currently provisions 2 vCPU / 7.8 GiB RAM / 98 GB
  disk (vs 4 vCPU on Claude Cloud).
- **MCP UX:** Until Google adds native custom/reverse MCP to Remote Agents, the
  remote agent invokes host MCP tools via `omni-mcp call <tool> '<json>'` in bash.
