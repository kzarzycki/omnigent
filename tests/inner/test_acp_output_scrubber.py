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

# ---------------------------------------------------------------------------
# Env dumps (KEY=VALUE, export KEY=VALUE, auth JSON blobs)
# ---------------------------------------------------------------------------


def test_scrubs_sensitive_env_dump_and_preserves_normal_vars() -> None:
    env_dump = "\n".join(
        [
            "HOME=/home/developer",
            "PATH=/usr/local/bin:/usr/bin:/bin",
            "PWD=/home/developer/workspace",
            "APP_API_TOKEN=tok_value_9876543210",
            "SERVICE_CLIENT_SECRET=sec_value_abcdefghij",
            "CUSTOM_SIGNING_KEY=key_value_1234567890",
            "DB_PASSWORD=super_secret_pass_99",
            (
                'SERVICE_AUTH_JSON={"access_token": "secret_access_123", '
                '"refresh_token": "secret_ref_456"}'
            ),
            "CLOUD_CREDENTIALS=raw_credential_blob_12345",
            "MULTI_WORD_SECRET=unquoted secret with spaces",
            'export QUOTED_API_KEY="quoted_secret_value_123"',
            "export SINGLE_SECRET='single quoted secret value'",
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
    for leaked in (
        "tok_value_9876543210",
        "sec_value_abcdefghij",
        "key_value_1234567890",
        "super_secret_pass_99",
        "secret_access_123",
        "secret_ref_456",
        "raw_credential_blob_12345",
        "unquoted secret with spaces",
        "quoted_secret_value_123",
        "single quoted secret value",
    ):
        assert leaked not in scrubbed


def test_scrubs_structured_auth_json_and_preserves_non_secret_json() -> None:
    pem_block = (
        "-----BEGIN " + "PRIVATE KEY-----\n"
        "MIIFakeBodyLineOne1234567890\n"
        "-----END " + "PRIVATE KEY-----\n"
    )
    payload = {
        "type": "service_account",
        "project_id": "example-project-123",
        "token_type": "Bearer",
        "expires_in": 3600,
        "access_token": "acc_value_1234567890",
        "refreshToken": "ref_value_abcdefghij",
        "client_secret": "cli_secret_987654321",
        "apiKey": "api_key_value_123456",
        "private_key": pem_block,
        "public_key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakePublicKey",
        "input_tokens": 1024,
        "output_tokens": 256,
        "nested": {
            "session_token": "sess_tok_abcdef123456",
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
    assert parsed["public_key"] == payload["public_key"]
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
        "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2",
        "github_pat_" + "11AAAA22BBBB33CCCC44DDDD",
        "sk-" + "ant1234567890abcdefghij",
        "xoxb-" + "1234567890-abcdefghij",
        "AIza" + "SyFakeApiKey1234567890abcd",
        "ya29." + "a0AfH6SMFakeOAuthToken12345",
        "GOCSPX-" + "FakeClientSecret1234567",
        "AKIA" + "IOSFODNN7EXAMPLE",
        "dapi" + "1234567890abcdef12345678",
        "npm_" + "1234567890abcdefghijklmno",
        "pypi-" + "AgEIcHlwaS5vcmcFakeToken1234",
        "hf_" + "AbCdEfGhIjKlMnOpQrStUvWxYz",
        "glpat-" + "FakeGitLabToken12345",
        "eyJ"
        + "hbGciOiJIUzI1NiJ9.eyJ"
        + "zdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV",
    ],
)
def test_scrubs_known_token_prefixes_without_key_name(token: str) -> None:
    text = f"stdout line with bare token {token} at end"
    scrubbed = scrub_secret_text(text)
    assert token not in scrubbed
    assert f"bare token {REDACTED} at end" in scrubbed


def test_scrubs_bearer_and_authorization_headers_without_touching_prose() -> None:
    text = "\n".join(
        [
            "Authorization: Bearer tok_live_1234567890",
            'authorization="Basic dXNlcjpwYXNzMTIzNA=="',
            "Header uses Bearer ya29.fake_token_9876543210",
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
    text = (
        "config=(MY_TOKEN=inline_secret_987654, other=ok); "
        "api_key: inline_key_123456; token=bare_secret_12345"
    )
    scrubbed = scrub_secret_text(text)
    assert f"MY_TOKEN={REDACTED}," in scrubbed
    assert f"api_key: {REDACTED};" in scrubbed
    assert f"token={REDACTED}" in scrubbed
    assert "other=ok" in scrubbed


def test_scrubs_url_passwords_but_keeps_username_only_and_at_paths() -> None:
    text = (
        "https://alice:supersecret99@example.com/org/repo "
        "https://git@example.com/org/repo "
        "https://example.com/@alice/repo"
    )
    scrubbed = scrub_secret_text(text)
    assert f"https://alice:{REDACTED}@example.com/org/repo" in scrubbed
    assert "https://git@example.com/org/repo" in scrubbed
    assert "https://example.com/@alice/repo" in scrubbed


def test_scrubs_multiline_pem_private_key() -> None:
    pem = (
        "before\n"
        "-----BEGIN RSA " + "PRIVATE KEY-----\n"
        "MIIFakeKeyDataLine1\n"
        "MIIFakeKeyDataLine2\n"
        "-----END RSA " + "PRIVATE KEY-----\n"
        "after"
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
    text = "\n".join(
        [
            "GOOGLE_APPLICATION_CREDENTIALS=/home/user/.config/app/adc.json",
            "TLS_PRIVATE_KEY=/etc/ssl/private/server.key",
            "SSH_KEY=~/.ssh/id_ed25519",
            "CERT_KEY=./certs/key.pem",
            r"WIN_CREDENTIAL=C:\Users\dev\creds.json",
            "API_KEY=/aBcDeFgHiJkLmNoPqRsTuVwXyZ0123456789",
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
            "SSH_PUBLIC_KEY=ssh-ed25519-fake-public-key",
            "TOKEN_URL=https://example.com/oauth/token",
            "SECRET_PATH=config/secrets/settings.yaml",
        ]
    )
    assert scrub_secret_text(text) == text


def test_scrub_secret_text_is_idempotent_and_handles_empty() -> None:
    assert scrub_secret_text("") == ""
    sample = "API_TOKEN=secret_value_12345\nhttps://user:pass1234@example.com/a"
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

    dirty: list[dict[str, Any]] = [
        {
            "type": "content",
            "content": {"type": "text", "text": "MY_SECRET=super_secret_987654", "count": 1},
        }
    ]
    scrubbed = scrub_acp_payload(dirty)
    assert scrubbed is not dirty
    assert scrubbed[0]["content"]["text"] == f"MY_SECRET={REDACTED}"
    assert scrubbed[0]["content"]["count"] == 1
    # Original input is not mutated in place.
    assert dirty[0]["content"]["text"] == "MY_SECRET=super_secret_987654"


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
            "content": {"type": "text", "text": "MY_TOKEN=msg_secret_12345678"},
        }
    )
    assert len(msg_events) == 1
    assert isinstance(msg_events[0], TextChunk)
    assert msg_events[0].text == f"MY_TOKEN={REDACTED}"

    thought_events = ex._handle_session_update(
        {
            "sessionUpdate": "agent_thought_chunk",
            "content": {"type": "text", "text": "DB_PASSWORD=thought_pass_12345"},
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
                        "text": "HOME=/home/dev\nAPI_SECRET=tool_secret_123456",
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
                    "summary": "APP_TOKEN=subagent_secret_1234",
                }
            },
        }
    )
    assert len(sub_events) == 1
    assert isinstance(sub_events[0], SubAgentCompleted)
    assert sub_events[0].summary == f"APP_TOKEN={REDACTED}"


def test_acp_executor_leaves_output_unscrubbed_by_default() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="fake-acp"))
    events = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "call-2",
            "status": "completed",
            "content": [
                {
                    "type": "content",
                    "content": {"type": "text", "text": "API_TOKEN=secret_value_12345"},
                }
            ],
        }
    )
    assert len(events) == 1
    assert isinstance(events[0], ToolCallComplete)
    assert events[0].result[0]["content"]["text"] == "API_TOKEN=secret_value_12345"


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
