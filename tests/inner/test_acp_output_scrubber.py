"""Unit tests for cloud ACP secret-value output scrubbing and wiring."""

from __future__ import annotations

import json
from typing import Any

import pytest

from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
from omnigent.inner.acp_extension import generic_acp_extension
from omnigent.inner.acp_harness import _build_acp_executor
from omnigent.inner.acp_output_scrubber import (
    MIN_GENERIC_SECRET_LEN,
    REDACTED,
    scrub_acp_payload,
    scrub_secret_text,
)
from omnigent.inner.executor import (
    ReasoningChunk,
    SubAgentCompleted,
    TextChunk,
    ToolCallComplete,
)
from omnigent.runtime.workflow import _build_acp_spawn_env
from omnigent.spec.types import AgentSpec, ExecutorSpec


def _val(tag: str, count: int = 12) -> str:
    """Build a synthetic low-entropy test value at runtime."""
    return f"{tag}_{'x' * count}"


def _kv(name: str, value: str) -> str:
    return f"{name}={value}"


# ---------------------------------------------------------------------------
# Env dumps (KEY=VALUE, export KEY=VALUE, auth JSON blobs)
# ---------------------------------------------------------------------------


def test_scrubs_sensitive_env_dump_and_preserves_normal_vars() -> None:
    tok_v = _val("tok")
    sec_v = _val("sec")
    key_v = _val("key")
    pwd_v = _val("pwd")
    acc_v = _val("acc")
    ref_v = _val("ref")
    cred_v = _val("cred")
    multi_v = " ".join(["word"] * 4)
    q_key_v = _val("qkey")
    s_sec_v = " ".join(["single"] * 3)

    auth_blob = json.dumps({"access_token": acc_v, "refresh_token": ref_v})
    env_dump = "\n".join(
        [
            "HOME=/home/developer",
            "PATH=/usr/local/bin:/usr/bin:/bin",
            "PWD=/home/developer/workspace",
            _kv("APP_API_TOKEN", tok_v),
            _kv("SERVICE_CLIENT_SECRET", sec_v),
            _kv("CUSTOM_SIGNING_KEY", key_v),
            _kv("DB_PASSWORD", pwd_v),
            _kv("SERVICE_AUTH_JSON", auth_blob),
            _kv("CLOUD_CREDENTIALS", cred_v),
            _kv("MULTI_WORD_SECRET", multi_v),
            f'export QUOTED_API_KEY="{q_key_v}"',
            f"export SINGLE_SECRET='{s_sec_v}'",
        ]
    )

    scrubbed = scrub_secret_text(env_dump)
    lines = scrubbed.splitlines()

    assert "HOME=/home/developer" in lines
    assert "PATH=/usr/local/bin:/usr/bin:/bin" in lines
    assert "PWD=/home/developer/workspace" in lines
    assert f"APP_API_TOKEN={REDACTED}" in lines
    assert f"SERVICE_CLIENT_SECRET={REDACTED}" in lines
    assert f"CUSTOM_SIGNING_KEY={REDACTED}" in lines
    assert f"DB_PASSWORD={REDACTED}" in lines
    assert f"SERVICE_AUTH_JSON={REDACTED}" in lines
    assert f"CLOUD_CREDENTIALS={REDACTED}" in lines
    assert f"MULTI_WORD_SECRET={REDACTED}" in lines
    assert f'export QUOTED_API_KEY="{REDACTED}"' in lines
    assert f"export SINGLE_SECRET='{REDACTED}'" in lines
    for leaked in (tok_v, sec_v, key_v, pwd_v, acc_v, ref_v, cred_v, multi_v, q_key_v, s_sec_v):
        assert leaked not in scrubbed


def test_scrubs_structured_auth_json_and_preserves_non_secret_json() -> None:
    pem_block = "\n".join(
        [
            "-----BEGIN " + "PRIVATE KEY-----",
            "A" * 28,
            "-----END " + "PRIVATE KEY-----",
        ]
    )
    pub_key = "ssh-ed25519 " + ("B" * 24)
    payload = {
        "type": "service_account",
        "project_id": "example-project-123",
        "token_type": "Bearer",
        "expires_in": 3600,
        "access_token": _val("acc"),
        "refreshToken": _val("ref"),
        "client_secret": _val("cli"),
        "apiKey": _val("api"),
        "private_key": pem_block,
        "public_key": pub_key,
        "input_tokens": 1024,
        "output_tokens": 256,
        "nested": {
            "session_token": _val("sess"),
            "status": "ok",
            "primary_key": "organization_uuid_column",
        },
    }
    raw = json.dumps(payload, indent=2)
    scrubbed = scrub_secret_text(raw)
    parsed = json.loads(scrubbed)

    assert parsed["type"] == "service_account"
    assert parsed["project_id"] == "example-project-123"
    assert parsed["token_type"] == "Bearer"
    assert parsed["expires_in"] == 3600
    assert parsed["public_key"] == pub_key
    assert parsed["input_tokens"] == 1024
    assert parsed["output_tokens"] == 256
    assert parsed["nested"]["status"] == "ok"
    assert parsed["nested"]["primary_key"] == "organization_uuid_column"

    assert parsed["access_token"] == REDACTED
    assert parsed["refreshToken"] == REDACTED
    assert parsed["client_secret"] == REDACTED
    assert parsed["apiKey"] == REDACTED
    assert parsed["private_key"] == REDACTED
    assert parsed["nested"]["session_token"] == REDACTED


# ---------------------------------------------------------------------------
# Known bearer / API token prefixes, Authorization headers, URLs, PEM
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "token",
    [
        "ghp_" + ("a" * 24),
        "github_pat_" + ("a" * 24),
        "sk-" + ("a" * 20),
        "xoxb-" + ("1" * 10) + "-" + ("a" * 10),
        "AIza" + ("a" * 24),
        "ya29." + ("a" * 24),
        "GOCSPX-" + ("a" * 20),
        "AKIA" + ("A" * 16),
        "dapi" + ("a" * 20),
        "npm_" + ("a" * 24),
        "pypi-" + ("a" * 24),
        "hf_" + ("a" * 24),
        "glpat-" + ("a" * 20),
        ".".join(["eyJ" + ("a" * 12), "eyJ" + ("b" * 12), "c" * 16]),
    ],
)
def test_scrubs_known_token_prefixes_without_key_name(token: str) -> None:
    text = f"stdout line with bare token {token} at end"
    scrubbed = scrub_secret_text(text)
    assert token not in scrubbed
    assert f"bare token {REDACTED} at end" in scrubbed


def test_scrubs_bearer_and_authorization_headers_without_touching_prose() -> None:
    bearer_val = "tok_" + ("1" * 12)
    basic_val = "b" * 16
    oauth_val = "ya29." + ("a" * 20)
    text = "\n".join(
        [
            f"Authorization: Bearer {bearer_val}",
            f'authorization="Basic {basic_val}"',
            f"Header uses Bearer {oauth_val}",
            "This API uses Bearer authentication for requests.",
            "Set Bearer credentials in your client.",
        ]
    )
    scrubbed = scrub_secret_text(text)

    assert f"Authorization: Bearer {REDACTED}" in scrubbed
    assert f'authorization="Basic {REDACTED}"' in scrubbed
    assert f"Header uses Bearer {REDACTED}" in scrubbed
    assert "This API uses Bearer authentication for requests." in scrubbed
    assert "Set Bearer credentials in your client." in scrubbed


def test_scrubs_inline_kv_and_preserves_trailing_punctuation() -> None:
    v1 = _val("inline")
    v2 = _val("apikey")
    v3 = _val("bare")
    text = f"config=(MY_TOKEN={v1}, other=ok); api_key: {v2}; token={v3}"
    scrubbed = scrub_secret_text(text)
    assert f"MY_TOKEN={REDACTED}," in scrubbed
    assert f"api_key: {REDACTED};" in scrubbed
    assert f"token={REDACTED}" in scrubbed
    assert "other=ok" in scrubbed


def test_scrubs_url_passwords_but_keeps_username_only_and_at_paths() -> None:
    pw = "p" * 12
    url_with_pw = f"https://alice:{pw}@example.com/org/repo"
    text = f"{url_with_pw} https://git@example.com/org/repo https://example.com/@alice/repo"
    scrubbed = scrub_secret_text(text)
    assert f"https://alice:{REDACTED}@example.com/org/repo" in scrubbed
    assert "https://git@example.com/org/repo" in scrubbed
    assert "https://example.com/@alice/repo" in scrubbed


def test_scrubs_multiline_pem_private_key() -> None:
    pem = "\n".join(
        [
            "before",
            "-----BEGIN RSA " + "PRIVATE KEY-----",
            "A" * 24,
            "B" * 24,
            "-----END RSA " + "PRIVATE KEY-----",
            "after",
        ]
    )
    scrubbed = scrub_secret_text(pem)
    assert scrubbed == f"before\n{REDACTED}\nafter"


# ---------------------------------------------------------------------------
# False-positive preservation (short strings, file paths, placeholders, normal output)
# ---------------------------------------------------------------------------


def test_preserves_short_values_and_enforces_min_length_boundary() -> None:
    short_val = "a" * (MIN_GENERIC_SECRET_LEN - 1)
    exact_val = "b" * MIN_GENERIC_SECRET_LEN
    text = f"MY_TOKEN={short_val}\nMY_TOKEN={exact_val}"
    scrubbed = scrub_secret_text(text)
    assert f"MY_TOKEN={short_val}" in scrubbed
    assert f"MY_TOKEN={REDACTED}" in scrubbed
    assert exact_val not in scrubbed


def test_preserves_file_paths_in_sensitive_vars_but_redacts_single_slash_token() -> None:
    single_slash = "/" + ("a" * 24)
    text = "\n".join(
        [
            "GOOGLE_APPLICATION_CREDENTIALS=/home/user/.config/app/adc.json",
            "TLS_PRIVATE_KEY=/etc/ssl/private/server.key",
            "SSH_KEY=~/.ssh/id_ed25519",
            "CERT_KEY=./certs/key.pem",
            r"WIN_CREDENTIAL=C:\Users\dev\creds.json",
            _kv("API_KEY", single_slash),
        ]
    )
    scrubbed = scrub_secret_text(text)
    assert "GOOGLE_APPLICATION_CREDENTIALS=/home/user/.config/app/adc.json" in scrubbed
    assert "TLS_PRIVATE_KEY=/etc/ssl/private/server.key" in scrubbed
    assert "SSH_KEY=~/.ssh/id_ed25519" in scrubbed
    assert "CERT_KEY=./certs/key.pem" in scrubbed
    assert r"WIN_CREDENTIAL=C:\Users\dev\creds.json" in scrubbed
    assert f"API_KEY={REDACTED}" in scrubbed


def test_preserves_placeholders_booleans_and_non_secret_key_names() -> None:
    text = "\n".join(
        [
            "GITHUB_TOKEN=$GITHUB_TOKEN",
            "API_KEY=${MY_API_KEY}",
            "SECRET=[REDACTED]",
            "PASSWORD=disabled",
            "AUTH_TOKEN=undefined",
            "PRIMARY_KEY=organization_id_column",
            "CACHE_KEY=session:1234567890",
            "SORT_KEY=created_at_descending",
            "SSH_PUBLIC_KEY=ssh-ed25519-" + ("b" * 16),
            "TOKEN_URL=https://example.com/oauth/token",
            "SECRET_PATH=config/secrets/settings.yaml",
        ]
    )
    assert scrub_secret_text(text) == text


def test_scrub_secret_text_is_idempotent_and_handles_empty() -> None:
    assert scrub_secret_text("") == ""
    pw = "p" * 10
    sample = f"{_kv('API_TOKEN', _val('tok'))}\nhttps://user:{pw}@example.com/a"
    once = scrub_secret_text(sample)
    twice = scrub_secret_text(once)
    assert once == twice


def test_scrub_acp_payload_preserves_identity_when_unchanged_and_scrubs_nested() -> None:
    clean: list[dict[str, Any]] = [
        {
            "type": "content",
            "content": {"type": "text", "text": "all good", "count": 3, "ok": True},
        }
    ]
    assert scrub_acp_payload(clean) is clean

    secret_line = _kv("MY_SECRET", _val("sec"))
    dirty: list[dict[str, Any]] = [
        {
            "type": "content",
            "content": {"type": "text", "text": secret_line, "count": 1},
        }
    ]
    scrubbed = scrub_acp_payload(dirty)
    assert scrubbed is not dirty
    assert scrubbed[0]["content"]["text"] == f"MY_SECRET={REDACTED}"
    assert scrubbed[0]["content"]["count"] == 1
    # Original input is not mutated in place.
    assert dirty[0]["content"]["text"] == secret_line


# ---------------------------------------------------------------------------
# Wiring: AcpExecutor, acp_harness, workflow._build_acp_spawn_env
# ---------------------------------------------------------------------------


def test_acp_executor_scrubs_all_output_events_when_enabled() -> None:
    ex = AcpExecutor(
        AcpAgentConfig(command="fake-acp", scrub_output=True),
        extension=generic_acp_extension(),
    )

    msg_events = ex._handle_session_update(
        {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": _kv("MY_TOKEN", _val("msg"))},
        }
    )
    assert len(msg_events) == 1
    assert isinstance(msg_events[0], TextChunk)
    assert msg_events[0].text == f"MY_TOKEN={REDACTED}"

    thought_events = ex._handle_session_update(
        {
            "sessionUpdate": "agent_thought_chunk",
            "content": {"type": "text", "text": _kv("DB_PASSWORD", _val("pwd"))},
        }
    )
    assert len(thought_events) == 1
    assert isinstance(thought_events[0], ReasoningChunk)
    assert thought_events[0].delta == f"DB_PASSWORD={REDACTED}"

    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "call-1",
            "title": "run_command",
            "rawInput": {"command": "env"},
        }
    )
    tool_events = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "call-1",
            "status": "completed",
            "content": [
                {
                    "type": "content",
                    "content": {
                        "type": "text",
                        "text": f"HOME=/home/dev\n{_kv('API_SECRET', _val('tool'))}",
                    },
                }
            ],
        }
    )
    assert len(tool_events) == 1
    assert isinstance(tool_events[0], ToolCallComplete)
    assert tool_events[0].result == [
        {
            "type": "content",
            "content": {
                "type": "text",
                "text": f"HOME=/home/dev\nAPI_SECRET={REDACTED}",
            },
        }
    ]

    sub_events = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "sub-1",
            "status": "completed",
            "_meta": {
                "omnigent/subagent": {
                    "event": "end",
                    "id": "sub-1",
                    "ok": True,
                    "summary": _kv("APP_TOKEN", _val("sub")),
                }
            },
        }
    )
    assert len(sub_events) == 1
    assert isinstance(sub_events[0], SubAgentCompleted)
    assert sub_events[0].summary == f"APP_TOKEN={REDACTED}"


def test_acp_executor_leaves_output_unscrubbed_by_default() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="fake-acp"))
    raw_line = _kv("API_TOKEN", _val("raw"))
    events = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "call-2",
            "status": "completed",
            "content": [
                {
                    "type": "content",
                    "content": {"type": "text", "text": raw_line},
                }
            ],
        }
    )
    assert len(events) == 1
    assert isinstance(events[0], ToolCallComplete)
    assert events[0].result[0]["content"]["text"] == raw_line


def test_acp_harness_reads_scrub_output_env_var() -> None:
    ex_on = _build_acp_executor(
        settings={"HARNESS_ACP_COMMAND": "fake-acp", "HARNESS_ACP_SCRUB_OUTPUT": "1"}
    )
    assert isinstance(ex_on, AcpExecutor)
    assert ex_on._config.scrub_output is True

    ex_off = _build_acp_executor(settings={"HARNESS_ACP_COMMAND": "fake-acp"})
    assert isinstance(ex_off, AcpExecutor)
    assert ex_off._config.scrub_output is False


@pytest.mark.parametrize(
    ("harness", "expected"),
    [
        ("acp:claude-cloud", "1"),
        ("acp:agy-cloud", "1"),
        ("acp:local-agent", None),
    ],
)
def test_build_acp_spawn_env_enables_scrubbing_for_cloud_harnesses_only(
    harness: str, expected: str | None
) -> None:
    spec = AgentSpec(
        spec_version=1,
        name="test-agent",
        executor=ExecutorSpec(
            type="acp",
            config={
                "harness": harness,
                "acp_agent": {"name": "Test", "command": "fake-acp"},
            },
        ),
    )
    env = _build_acp_spawn_env(spec)
    assert env.get("HARNESS_ACP_SCRUB_OUTPUT") == expected
