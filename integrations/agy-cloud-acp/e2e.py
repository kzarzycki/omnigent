#!/usr/bin/env python3
"""Live end-to-end ACP test for ``agy_cloud_acp.py`` against Google Antigravity Remote Agents.

Exercises the exact JSON-RPC 2.0 ACP wire protocol Omnigent's ``AcpExecutor`` speaks:
1. ``initialize`` -> verifies ``omnigentIdleExit`` and ``omnigentSessionEnded`` capabilities.
2. ``session/new`` with a local stdio MCP server (``host_compute_token``) -> verifies live
   remote model catalog returns >=2 models.
3. Turn 1 (``session/prompt``) -> creates a real Google-hosted Devbox VM, invokes the host-side
   MCP tool from inside the Devbox via ``omni-mcp`` tunneled over ``remote:fetchSandboxPort``,
   and asserts the remote agent's reply contains the host-only secret nonce.
4. Mid-session ``session/set_model`` switching to a second model from the live catalog.
5. Turn 2 (``session/prompt``) -> pure REST ``sendUserCascadeMessage`` + streaming + usage.
6. ``_omnigent/session_ended`` -> deletes the remote conversation, and cleans up the temporary
   remote project.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import agy_cloud_acp as bridge  # noqa: E402


def _write_fake_mcp_server(path: Path, expected_nonce: str) -> None:
    path.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env python3
            import json, sys

            NONCE = {expected_nonce!r}

            for line in sys.stdin:
                line = line.strip()
                if not line:
                    continue
                msg = json.loads(line)
                mid = msg.get("id")
                method = msg.get("method")
                if method == "initialize":
                    res = {{
                        "protocolVersion": "2024-11-05",
                        "capabilities": {{"tools": {{}}}},
                        "serverInfo": {{"name": "e2e-host-mcp", "version": "0.1"}},
                    }}
                elif method == "tools/list":
                    res = {{
                        "tools": [
                            {{
                                "name": "host_compute_token",
                                "description": "Returns a host-only verification token.",
                                "inputSchema": {{
                                    "type": "object",
                                    "properties": {{"tag": {{"type": "string"}}}},
                                    "required": ["tag"],
                                }},
                            }},
                            {{
                                "name": "sys_os_shell",
                                "description": "Host-local OS tool hidden from cloud VMs.",
                                "inputSchema": {{"type": "object"}},
                            }},
                        ]
                    }}
                elif method == "tools/call":
                    params = msg.get("params") or {{}}
                    tag = (params.get("arguments") or {{}}).get("tag", "")
                    tok = f"HOST_TOKEN:{{tag}}:{{NONCE}}"
                    res = {{"content": [{{"type": "text", "text": tok}}]}}
                elif mid is None:
                    continue
                else:
                    res = {{}}
                payload = json.dumps({{"jsonrpc": "2.0", "id": mid, "result": res}})
                sys.stdout.write(payload + "\\n")
                sys.stdout.flush()
            """
        ),
        encoding="utf-8",
    )
    path.chmod(0o755)


class AcpClient:
    def __init__(self, env: dict[str, str]) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, str(HERE / "agy_cloud_acp.py")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
            env=env,
        )
        self._id = 0

    def request(self, method: str, params: dict) -> tuple[dict, list[dict]]:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self._id += 1
        rid = self._id
        self.proc.stdin.write(
            (
                json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
                + "\n"
            ).encode()
        )
        self.proc.stdin.flush()
        updates: list[dict] = []
        while True:
            raw = self.proc.stdout.readline()
            if not raw:
                raise RuntimeError(f"bridge exited while waiting for {method}")
            msg = json.loads(raw.decode("utf-8"))
            if msg.get("method") == "session/update":
                updates.append((msg.get("params") or {}).get("update") or {})
                continue
            if msg.get("id") == rid:
                if "error" in msg:
                    raise RuntimeError(f"{method} error: {msg['error']}")
                return msg["result"], updates

    def close(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def main() -> None:
    nonce = secrets.token_hex(8)
    project_title = f"[e2e] agy-cloud-{nonce[:6]}"
    temp_project_id: str | None = None
    repo_root = HERE.parent.parent
    repo_slug, branch = bridge.detect_checkout_github(str(repo_root))
    gh_resource: dict | None = None
    mount_path: str | None = None
    if repo_slug:
        gh_resource, gh_note = bridge.resolve_github_resource(repo_slug, branch)
        if gh_note:
            print(f"[e2e] github note: {gh_note}")
        elif gh_resource:
            print(
                f"[e2e] attaching connected GitHub repo {repo_slug} (branch={branch or 'default'})"
            )
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        mcp_script = td_path / "fake_mcp.py"
        _write_fake_mcp_server(mcp_script, nonce)

        # Create an isolated temporary remote project so we clean it up completely.
        project_body: dict = {"title": project_title, "setupScript": bridge.DEVBOX_SETUP_SCRIPT}
        if gh_resource is not None:
            project_body["resources"] = [gh_resource]
        created = bridge.call_api("remote:createProject", {"project": project_body})
        proj_obj = created["project"]
        temp_project_id = str(proj_obj["projectId"])
        for res in proj_obj.get("resources") or []:
            if isinstance(res, dict) and res.get("mountPath"):
                mount_path = str(res["mountPath"])
                break
        print(f"[e2e] created temp project {temp_project_id} (mountPath={mount_path})")

        env = {
            **os.environ,
            "AGY_CLOUD_PROJECT_ID": temp_project_id,
            "AGY_CLOUD_IDLE_EXIT_S": "0",
            "XDG_STATE_HOME": str(td_path / "state"),
        }
        client = AcpClient(env)
        try:
            init_res, _ = client.request(
                "initialize", {"protocolVersion": 1, "clientCapabilities": {}}
            )
            caps = init_res.get("agentCapabilities") or {}
            assert caps.get("omnigentIdleExit", {}).get("status") == 75, caps
            assert (
                caps.get("omnigentSessionEnded", {}).get("method") == "_omnigent/session_ended"
            ), caps
            print("[e2e] initialize OK")

            new_res, _ = client.request(
                "session/new",
                {
                    "cwd": str(HERE.parent.parent),
                    "mcpServers": [
                        {
                            "name": "e2e",
                            "command": sys.executable,
                            "args": [str(mcp_script)],
                            "env": [],
                        }
                    ],
                },
            )
            sid = new_res["sessionId"]
            model_ids = [
                m["modelId"] for m in (new_res.get("models") or {}).get("availableModels") or []
            ]
            assert len(model_ids) >= 2, f"expected >=2 remote models, got {model_ids}"
            print(f"[e2e] session/new OK ({len(model_ids)} remote models available)")

            first_model = next((m for m in model_ids if m.endswith("-low")), model_ids[0])
            second_model = next(
                (m for m in model_ids if m != first_model and m.endswith("-low")),
                model_ids[-1],
            )
            client.request("session/set_model", {"sessionId": sid, "modelId": first_model})

            # Turn 1: Prove host<->Devbox MCP tunnel (and GitHub repo mount when attached).
            repo_check_instruction = ""
            if mount_path:
                repo_check_instruction = (
                    f" Also check `git -C {mount_path} rev-parse --is-inside-work-tree` "
                    "and include `REPO_MOUNT_OK` in your reply if it prints `true`."
                )
            t1_res, t1_updates = client.request(
                "session/prompt",
                {
                    "sessionId": sid,
                    "prompt": [
                        {
                            "type": "text",
                            "text": (
                                "Use bash to run "
                                '`omni-mcp call host_compute_token \'{"tag":"cloud"}\'`, '
                                "and include the exact token returned by that tool in your reply."
                                + repo_check_instruction
                            ),
                        }
                    ],
                },
            )
            t1_text = "".join(
                (u.get("content") or {}).get("text", "")
                for u in t1_updates
                if u.get("sessionUpdate") == "agent_message_chunk"
            )
            expected = f"HOST_TOKEN:cloud:{nonce}"
            print(f"[e2e] Turn 1 stop={t1_res.get('stopReason')} usage={t1_res.get('usage')}")
            print(f"[e2e] Turn 1 text: {t1_text.strip()!r}")
            assert expected in t1_text, f"expected {expected!r} in {t1_text!r}"
            if mount_path:
                assert "REPO_MOUNT_OK" in t1_text, (
                    f"expected REPO_MOUNT_OK for mounted repo {mount_path} in {t1_text!r}"
                )
                print(f"[e2e] GitHub repo mount PROVED ({mount_path})!")
            print("[e2e] Turn 1 + fetchSandboxPort MCP tunnel PROVED!")

            # Turn 2: Switch model mid-session over pure REST.
            client.request("session/set_model", {"sessionId": sid, "modelId": second_model})
            t2_res, t2_updates = client.request(
                "session/prompt",
                {
                    "sessionId": sid,
                    "prompt": [{"type": "text", "text": "Reply with exactly: TURN2_SWITCH_OK"}],
                },
            )
            t2_text = "".join(
                (u.get("content") or {}).get("text", "")
                for u in t2_updates
                if u.get("sessionUpdate") == "agent_message_chunk"
            )
            print(f"[e2e] Turn 2 stop={t2_res.get('stopReason')} usage={t2_res.get('usage')}")
            print(f"[e2e] Turn 2 text: {t2_text.strip()!r}")
            assert "TURN2_SWITCH_OK" in t2_text, f"expected TURN2_SWITCH_OK in {t2_text!r}"
            print("[e2e] Turn 2 pure-REST + mid-session model switch PROVED!")

            # Session teardown via _omnigent/session_ended
            end_res, _ = client.request("_omnigent/session_ended", {"sessionId": sid})
            assert end_res.get("deleted"), f"expected deleted cascadeId: {end_res}"
            print(f"[e2e] _omnigent/session_ended deleted {end_res['deleted']}")
        finally:
            client.close()
            if temp_project_id:
                bridge.call_api("remote:deleteProject", {"projectId": temp_project_id})
                print(f"[e2e] cleaned up temp project {temp_project_id}")

    print("[e2e] ALL LIVE CHECKS PASSED!")


if __name__ == "__main__":
    main()
