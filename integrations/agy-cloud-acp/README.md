# Google Antigravity Remote Agents as an Omnigent ACP agent (Spike PoC)

**Status: spike / proof of concept (not merged).** Uses undocumented
`aicode.googleapis.com/v1alpha/remote:*` endpoints backed by Google Antigravity
Remote Agents (`agy --remote-agent`).

`agy_cloud_acp.py` is a standard-library-only stdio ACP server, analogous to
`integrations/claude-cloud-acp/claude_cloud_acp.py`. When Omnigent runs it as an
`acp:<slug>` agent, the agent executes inside an isolated, Google-managed Linux
Devbox VM on your Google AI Pro / Ultra subscription, while the conversation and
host-bridged Omnigent MCP tools appear natively in Omnigent.

## How it works

| Omnigent | Google Antigravity Remote Agents |
|---|---|
| Auth | Reuses `agy`'s existing Google OAuth login (`~/.gemini/antigravity-cli/antigravity-oauth-token`), refreshing via `agy models` when near expiry. The OAuth token never enters the cloud VM. |
| Model catalog & switching | `GET /v1alpha/remote:listAvailableModels` advertises the full remote model catalog (e.g. `gemini-4-neon-high`, `gemini-4-carbon-high`, `gemini-4-hydrogen-medium`, `gemini-3.8-flash-low`). Unlike `claude-cloud`, `sendUserCascadeMessage` accepts `configOverrides.model` per turn, so mid-session model/effort switching works natively. |
| First prompt | Ensures a remote project with `ProjectConfig.setupScript` (`remote:createProject` / `updateProject`), starts the remote session via `agy --remote-agent --project=<id> [--model=<m>] -i <prompt>` on a short-lived PTY under a create lock, discovers the `cascadeId` from `GET remote:listConversations`, and closes the local CLI view. |
| Subsequent prompts | `POST /v1alpha/remote:sendUserCascadeMessage` directly over HTTPS+JSON. |
| Streaming & usage | `POST /v1alpha/remote:streamAgentStateUpdates` streams `AgentStateUpdate` frames, projected incrementally into ACP `agent_thought_chunk`, `agent_message_chunk`, `tool_call`, `tool_call_update`, and per-turn token `usage` from `metadata.modelUsage`. |
| Cancel & teardown | `session/cancel` -> `POST /v1alpha/remote:cancelCascade` (`killBackgroundTasks: true`). `_omnigent/session_ended` -> `POST /v1alpha/remote:deleteConversation`. |
| Omnigent MCP tools | Google Remote Agents does not yet natively proxy local stdio MCP servers. `ProjectConfig.setupScript` starts a loopback broker on `127.0.0.1:18765` and installs `/usr/local/bin/omni-mcp` inside the Devbox. During active turns, `agy_cloud_acp.py` polls `POST /v1alpha/remote:fetchSandboxPort` over `aicode.googleapis.com` and executes calls at-most-once on the local Omnigent `serve-mcp` stdio child (`sys_os_*` hidden). Zero inbound ports, zero tailnet, and zero Omnigent credentials inside the VM. |

## Setup

1. Sign in to `agy` with a personal Google Account on Google AI Pro or Ultra.
2. *(Recommended for private repos)* Connect GitHub in Antigravity Remote Agents
   (`antigravity.google.com` or `agy --remote-agent` -> `/plugin`) and attach
   your repository to a remote project (optional: pin `AGY_CLOUD_PROJECT_ID`).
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

## Verification

- Offline self-check (no network or credentials):
  ```bash
  python3 integrations/agy-cloud-acp/agy_cloud_acp.py --self-check
  ```
- Live end-to-end ACP check (boots a temporary Google Devbox, proves the
  `fetchSandboxPort` host<->Devbox MCP tunnel, mid-session model switch, and
  cleanup):
  ```bash
  python3 integrations/agy-cloud-acp/e2e.py
  ```

## Known limits (Spike)

- **Undocumented API:** `aicode.googleapis.com/v1alpha/remote:*` is undocumented
  and may change without notice.
- **Session creation still uses `agy --remote-agent -i` on a PTY** because direct
  `POST remote:startCascade` currently returns `FAILED_PRECONDITION` without
  internal client state.
- **Account eligibility:** Google AI Pro / Ultra personal accounts only (not
  Google Workspace or free tier).
- **VM sizing:** Google Devbox currently provisions 2 vCPU / 7.8 GiB RAM / 98 GB
  disk (vs 4 vCPU on Claude Cloud).
- **MCP UX:** Until Google adds native custom/reverse MCP to Remote Agents, the
  remote agent invokes host MCP tools via `omni-mcp call <tool> '<json>'` in bash.
