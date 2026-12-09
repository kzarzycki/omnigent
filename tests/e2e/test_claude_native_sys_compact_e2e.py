"""A claude-native session's sys_compact runs Claude Code's own /compact with the focus.

Journey: the model calls ``sys_compact`` with a long ``instructions`` focus, as a
lead does before its context fills, and ends its turn. After the turn Omnigent
types ``/compact <focus>`` into the session's Claude terminal.

Expected: Claude Code runs the command: it asks the model for a compaction
summary that carries the focus, and the session records a compaction. Typed in
one burst, a command longer than Claude Code's paste threshold (800 characters)
became a ``[Pasted text #1]`` placeholder and was sent as a prompt, so nothing
was compacted while sys_compact had answered ``scheduled: true``.

A real server, runner and the unmodified Claude Code CLI run against a local
Messages API that scripts only the model's replies.

Run with: uv run --no-sync pytest tests/e2e/test_claude_native_sys_compact_e2e.py -v
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests._helpers.native_session import create_native_session
from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, send_user_text
from tests.e2e.conftest import configure_mock_llm, get_mock_requests, set_fallback_mock_llm

_MODEL = "claude-sonnet-4-20250514"
_COMPACTION_PROMPT = "Your task is to create a detailed summary of the conversation so far"
_BIND_TIMEOUT_S = 180.0
# Covers Claude Code boot, the turn, the after-turn idle check and the compaction.
_COMPACTION_TIMEOUT_S = 240.0

pytestmark = [
    pytest.mark.timeout(600),
    pytest.mark.skipif(
        shutil.which("claude") is None or shutil.which("tmux") is None,
        reason="requires the real Claude Code CLI and tmux",
    ),
]


def _items(client: httpx.Client, session_id: str) -> list[dict[str, Any]]:
    response = client.get(
        f"/v1/sessions/{session_id}/items", params={"limit": 500, "order": "asc"}
    )
    response.raise_for_status()
    return list(response.json()["data"])


def _text(item: dict[str, Any]) -> str:
    return " ".join(
        str(block.get("text", ""))
        for block in item.get("content") or []
        if isinstance(block, dict)
    )


def test_sys_compact_with_a_long_focus_runs_claudes_own_compact(
    tmp_path: Path,
    isolated_mock_llm_server_url: str,
) -> None:
    """The focus reaches Claude's compaction request and the session records a compaction."""
    mock_url = isolated_mock_llm_server_url
    uid = uuid.uuid4().hex[:8]
    token = f"compact-now-{uid}"
    focus_marker = f"focus-marker-{uid}"
    # Past the 800-character paste threshold, under sys_compact's 2000-character cap.
    focus = f"Keep {focus_marker} and the open PR list. " + "detail " * 230
    assert 1500 < len(focus) < 2000
    configure_mock_llm(
        mock_url,
        [{"text": f"<summary>Compacted with {focus_marker}.</summary>"}] * 3,
        match=_COMPACTION_PROMPT,
    )
    configure_mock_llm(
        mock_url,
        [
            {
                "tool_calls": [
                    {
                        "call_id": f"call_compact_{uid}",
                        "name": "mcp__omnigent__sys_compact",
                        "arguments": json.dumps({"instructions": focus}),
                    }
                ]
            },
            {"text": f"scheduled-{uid}"},
        ],
        match=token,
    )
    set_fallback_mock_llm(mock_url, key="_policy_llm_", text='{"action":"allow","reason":""}')

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    claude_config = tmp_path / "claude-config"
    claude_config.mkdir()
    base_env = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    }
    runner_env = {
        "CLAUDE_CONFIG_DIR": str(claude_config),
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "ANTHROPIC_BASE_URL": mock_url,
        "ANTHROPIC_AUTH_TOKEN": "mock-key",
        "ANTHROPIC_MODEL": _MODEL,
        # Keep a machine-managed Claude policy from replacing the mock provider.
        "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST": "1",
    }

    with (
        server_runner(tmp_path / "stack", base_env=base_env, workspace=workspace) as stack,
        httpx.Client(
            base_url=stack.base_url,
            trust_env=False,
            timeout=60,
            headers={"x-omnigent-background-session-titles": "off"},
        ) as client,
    ):
        stack.start_runner(env=runner_env)
        session_id = str(
            create_native_session(
                client, stack.base_url, harness="claude", metadata={"workspace": str(workspace)}
            )["session_id"]
        )
        bind_session_runner(
            client.patch, stack.base_url, session_id, stack.runner_id, timeout=_BIND_TIMEOUT_S
        )
        send_user_text(client, session_id=session_id, text=f"Compact your context. {token}")

        # A timeout falls through to the assertions, which say what happened instead.
        with contextlib.suppress(AssertionError):
            poll_until(
                lambda: any(
                    item.get("type") == "compaction" for item in _items(client, session_id)
                ),
                timeout_s=_COMPACTION_TIMEOUT_S,
                interval_s=1.0,
            )
        items = _items(client, session_id)

        user_texts = [
            _text(item)
            for item in items
            if item.get("type") == "message" and item.get("role") == "user"
        ]
        assert not any(focus_marker in text for text in user_texts), (
            f"the /compact command was sent to the model as a prompt: {user_texts}"
        )
        assert not any("[sys_compact failed]" in text for text in user_texts), user_texts
        compaction_requests = [
            body for body in get_mock_requests(mock_url) if _COMPACTION_PROMPT in json.dumps(body)
        ]
        assert compaction_requests, "Claude Code never ran /compact"
        assert any(focus_marker in json.dumps(body) for body in compaction_requests), (
            "Claude Code compacted without the sys_compact focus"
        )
        assert any(item.get("type") == "compaction" for item in items), (
            "Claude compacted but the session recorded no compaction"
        )
