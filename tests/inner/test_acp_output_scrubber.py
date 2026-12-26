"""Unit tests for cloud ACP secret-value output scrubbing and wiring."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
from omnigent.inner.acp_extension import generic_acp_extension
from omnigent.inner.acp_harness import _build_acp_executor
from omnigent.inner.acp_output_scrubber import (
    MIN_GENERIC_SECRET_LEN,
    REDACTED,
    StreamScrubber,
    scrub_acp_payload,
    scrub_secret_text,
)
from omnigent.inner.executor import (
    ExecutorError,
    ReasoningChunk,
    SubAgentCompleted,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    TurnComplete,
)
from omnigent.onboarding.acp_auth import AcpAgentEntry
from omnigent.runtime.workflow import _build_acp_spawn_env
from omnigent.spec.types import AgentSpec, ExecutorSpec


def _val(tag: str, count: int = 12) -> str:
    """Build a synthetic low-entropy test value at runtime."""
    return f"{tag}_0{'x' * count}"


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
    bearer_val = "tok_a" + ("1" * 12)
    basic_val = "b1" * 8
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
            "content": {"type": "text", "text": _kv("MY_TOKEN", _val("msg")) + "\n"},
        }
    )
    assert len(msg_events) == 1
    assert isinstance(msg_events[0], TextChunk)
    assert msg_events[0].text == f"MY_TOKEN={REDACTED}\n"

    thought_events = ex._handle_session_update(
        {
            "sessionUpdate": "agent_thought_chunk",
            "content": {"type": "text", "text": _kv("DB_PASSWORD", _val("pwd")) + "\n"},
        }
    )
    assert len(thought_events) == 1
    assert isinstance(thought_events[0], ReasoningChunk)
    assert thought_events[0].delta == f"DB_PASSWORD={REDACTED}\n"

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


# ---------------------------------------------------------------------------
# Regressions: hang, split deltas, ordinary code, dump shapes, unscrubbed fields
# ---------------------------------------------------------------------------

# Made-up opaque values, assembled at runtime so secret scanners ignore them.
_OPAQUE = "Zq7" + "Lm2Xv9Rt4Kp8"
_PREFIXED = "gh" + "p_" + "a1B2" * 9
_PEM_BEGIN = "-----BEGIN " + "PRIVATE KEY-----"
_PEM_END = "-----END " + "PRIVATE KEY-----"


@pytest.mark.parametrize("newline", ["\\n", "\n", "\\r\\n"])
def test_cut_off_private_key_is_masked_without_backtracking(newline: str) -> None:
    body = ("A" * 64 + newline) * 200
    text = f'{{"private_key": "{_PEM_BEGIN}{newline}{body}'
    started = time.monotonic()
    scrubbed = scrub_secret_text(text)
    assert time.monotonic() - started < 2
    assert "A" * 16 not in scrubbed


@pytest.mark.parametrize(
    "text",
    [
        (_PEM_BEGIN + "\n") * 2000,
        "my.secrets." * 8000,
        "key" * 30000,
        "token" * 20000,
        "-eyJ" * 20000,
        "authorization " * 5000,
        "a://b:" * 10000,
        "cookie: " + "a" * 100_000,
        "-sk-" * 10000,
    ],
    ids=[
        "pem-begins",
        "dotted",
        "keys",
        "tokens",
        "jwt-starts",
        "auth-words",
        "urls",
        "cookie-run",
        "token-starts",
    ],
)
def test_large_odd_payloads_finish_quickly(text: str) -> None:
    started = time.monotonic()
    scrub_secret_text(text)
    assert time.monotonic() - started < 5


@pytest.mark.parametrize(
    "text",
    [
        "token = get_token(session)",
        "self.access_token = access_token",
        "items.sort(key=operator.itemgetter(1))",
        "next_token = response.next_token",
        "    api_key=config.api_key,",
        "def f(api_key: Optional[str] = None):",
        '{"key": "compaction.threshold"}',
        '{"key": "ArrowDown", "code": "ArrowDown"}',
        "secret: secrets/prod.yaml",
        "Password: required",
        '{"pass' + 'word": "required"}',
        "KEY=/key.pem",
        "cache_key=user:profile:42",
        "if line == '" + _PEM_BEGIN + "':",
        "Cookie: theme=dark; Path=/",
        "https://example.com:8080/a@b",
        "parser.add_argument('--token', help='API token')",
        'void client.invalidateQueries({ queryKey: ["projects"] });',
        'const STORAGE_KEY = "omnigent.readState.v1";',
        '"Authorization": f"Bearer {relay_token}",',
        'curl -H "Authorization: Bearer $API_KEY" url',
        'TOKEN="$(tool auth token --output json)"',
        "export API_TOKEN=<your-token>",
        "function keyFor(sessionKey: string): string {",
        "<Panel resetKey={props.conversationId} />",
        'env=dict(os.environ, GH_TOKEN=os.environ["MERGE_TOKEN"]),',
        'target: { value: "GITHUB_' + 'TOKEN=..." },',
        "postgresql://<user>:<password>@host/db",
        "{WRAPPER_LABEL_KEY: WRAPPER_LABEL_VALUE, CLOSED_LABEL_KEY: summary.response_id}",
        "x if y else NO_TERMINAL_KEY : terminalTabKey(agentTerminal);",
        "# No bare ACCESS_TOKEN: case-insensitively it matches",
        'export GH_TOKEN="$(git config --get extraheader \\\n  | cut -d: -f2)"',
        "OIDC_CLIENT_SECRET=<client-secret> \\",
        "export API_KEY=sk-ant-…   # on the server",
        '["-----BEGIN ' + 'PRIVATE KEY-----", *lines, "-----END ' + 'PRIVATE KEY-----"]',
    ],
)
def test_ordinary_code_json_and_prose_are_unchanged(text: str) -> None:
    assert scrub_secret_text(text) == text


@pytest.mark.parametrize(
    "text",
    [
        repr({"DB_PASSWORD": _OPAQUE, "CODEX_ACCESS_TOKEN": _OPAQUE}),
        repr({"access_token": _OPAQUE}),
        json.dumps({"env": json.dumps({"access_token": _OPAQUE})}),
        f"| DB_PASSWORD | {_OPAQUE} |",
        f"tool --token {_OPAQUE}",
        f"Cookie: sid={_OPAQUE}; t={_OPAQUE}",
        f"postgres://u:p@ss{_OPAQUE}@host/db",
        f"APP_SECRET=/{_OPAQUE}/{_OPAQUE}",
        f"Header uses Bearer {_OPAQUE}",
        f"password: {_OPAQUE}",
        f'CODEX_AUTH_JSON={{"access_token": "{_OPAQUE}"}}',
    ],
)
def test_dump_shapes_are_masked(text: str) -> None:
    scrubbed = scrub_secret_text(text)
    assert _OPAQUE not in scrubbed
    assert REDACTED in scrubbed
    assert scrub_secret_text(scrubbed) == scrubbed


def test_short_values_and_non_secret_suffixes_are_preserved() -> None:
    text = "\n".join(
        [
            "MY_TOKEN=a1b2c3d",
            f"CREDENTIAL_ID={_OPAQUE}",
            f"CREDENTIALS_EXPIRES_AT={_OPAQUE}",
            f"GPG_PUBLIC_KEY={_OPAQUE}",
        ]
    )
    assert scrub_secret_text(text) == text


@pytest.mark.parametrize(
    "full",
    [
        f"GITHUB_TOKEN={_PREFIXED}\n",
        f"before\n{_PEM_BEGIN}\n{'A' * 64}\n{'A' * 64}\n{_PEM_END}\nafter\n",
    ],
)
def test_stream_scrubber_masks_a_secret_split_at_any_point(full: str) -> None:
    for cut in range(len(full) + 1):
        stream = StreamScrubber()
        out = stream.feed(full[:cut]) + stream.feed(full[cut:]) + stream.flush()
        assert out == scrub_secret_text(full), cut


def test_stream_scrubber_bounds_what_it_holds() -> None:
    stream = StreamScrubber()
    assert stream.feed("x" * 70_000) == "x" * 70_000


@pytest.mark.parametrize("kind", ["agent_message_chunk", "agent_thought_chunk"])
def test_executor_masks_split_deltas_and_releases_held_text_before_a_tool(kind: str) -> None:
    ex = AcpExecutor(AcpAgentConfig(command="fake-acp", scrub_output=True))
    full = f"GITHUB_TOKEN={_PREFIXED}"

    for part in (full[:17], full[17:]):
        update = {"sessionUpdate": kind, "content": {"type": "text", "text": part}}
        assert ex._handle_session_update(update) == []
    released, call = ex._handle_session_update(
        {"sessionUpdate": "tool_call", "toolCallId": "c", "title": "Bash", "rawInput": {}}
    )

    assert isinstance(released, TextChunk if kind == "agent_message_chunk" else ReasoningChunk)
    text = released.text if isinstance(released, TextChunk) else released.delta
    assert text == f"GITHUB_TOKEN={REDACTED}"
    assert isinstance(call, ToolCallRequest)


def test_executor_scrubs_tool_and_subagent_inputs() -> None:
    ex = AcpExecutor(
        AcpAgentConfig(command="fake-acp", scrub_output=True),
        extension=generic_acp_extension(),
    )
    (call,) = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "c",
            "title": f"export GITHUB_TOKEN={_PREFIXED}",
            "rawInput": {"command": f"export GITHUB_TOKEN={_PREFIXED}", "api_key": _OPAQUE},
        }
    )
    assert isinstance(call, ToolCallRequest)
    assert _PREFIXED not in call.name + str(call.args)
    assert call.args["api_key"] == REDACTED
    assert scrub_acp_payload({"access_token": _OPAQUE}) == {"access_token": REDACTED}


def test_build_acp_spawn_env_scrubs_bare_acp_resolving_to_a_cloud_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = AcpAgentEntry(slug="claude-cloud", name="Claude Cloud", command="fake-acp")
    monkeypatch.setattr("omnigent.onboarding.acp_auth.acp_agents", lambda *a, **k: [entry])
    spec = AgentSpec(
        spec_version=1,
        name="test-agent",
        executor=ExecutorSpec(type="acp", config={"harness": "acp"}),
    )
    assert _build_acp_spawn_env(spec).get("HARNESS_ACP_SCRUB_OUTPUT") == "1"


def test_a_quote_after_a_masked_value_survives() -> None:
    assert scrub_secret_text(f'run("GH_TOKEN={_OPAQUE}")') == f'run("GH_TOKEN={REDACTED}")'
    name = "API_" + "KEY"
    assert scrub_secret_text(f'{name}="mock-{"key"}",') == f'{name}="{REDACTED}",'


# ---------------------------------------------------------------------------
# Regressions: symbol passwords in dumps, transcript order, held-text releases
# ---------------------------------------------------------------------------

_SYMBOLS = "p!" + "Q$w;e(R)t<Y>u|9z#Kd"
_LETTERS = "qWeRtY" + "uIoPaSdFgHjK"
_DIGITS = "4815" + "16234299"
# Secrets whose first part ends like a sentence.
_SENTENCE_PASSWORD = "Summer!" + "2026xyzAB"
_DOTTED_TOKEN = "abcdefgh." + _OPAQUE


@pytest.mark.parametrize("value", [_SYMBOLS, _LETTERS, _DIGITS])
@pytest.mark.parametrize(
    "shape",
    [
        lambda v: f"DB_PASSWORD={v}",
        lambda v: f"DB_PASSWORD: {v}",
        lambda v: json.dumps({"DB_PASSWORD": v}),
        lambda v: repr({"DB_PASSWORD": v}),
        lambda v: json.dumps({"env": json.dumps({"DB_PASSWORD": v})}),
        lambda v: f"| DB_PASSWORD | {v} |",
        lambda v: scrub_acp_payload({"DB_PASSWORD": v}),
    ],
    ids=["env", "yaml", "json", "repr", "escaped", "table", "payload"],
)
def test_environment_names_mask_any_password(shape: Any, value: str) -> None:
    out = shape(value)
    scrubbed = scrub_secret_text(out) if isinstance(out, str) else str(out)
    assert value not in scrubbed
    assert REDACTED in scrubbed


@pytest.mark.parametrize(
    "text",
    [
        json.dumps({"password": _SYMBOLS}),
        json.dumps({"client_secret": _LETTERS}),
        f"tool --password {_SYMBOLS}",
        f"Authorization: Bearer {_LETTERS}",
        f"PGPASSWORD={_LETTERS}",
        f"GITHUB_PAT={_LETTERS}",
        f"redis://:{_LETTERS}@host:6379",
        json.dumps({"tokens": [_LETTERS, _LETTERS]}),
        f"API_TOKEN=abc({_LETTERS})",
        f"API_TOKEN=<{_LETTERS}",
        f"API_TOKEN={_LETTERS}...x",
        f'GH_TOKEN="{_LETTERS}\n{_LETTERS}"',
        f"{_PEM_BEGIN}\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,0A\n\n{_LETTERS}",
        f"     1\t{_PEM_BEGIN}\n     2\t{_LETTERS}\n     3\t{_LETTERS}",
    ],
)
def test_rarer_secret_shapes_are_masked(text: str) -> None:
    scrubbed = scrub_secret_text(text)
    assert _LETTERS not in scrubbed
    assert _SYMBOLS not in scrubbed
    assert REDACTED in scrubbed
    assert scrub_secret_text(scrubbed) == scrubbed
    assert f"{REDACTED}]" not in scrubbed.replace(f"[{REDACTED}]", "")


def test_stream_scrubber_drops_the_rest_of_a_key_cut_by_the_hold_limit() -> None:
    line = "Ab3d" * 16 + "\n"
    stream = StreamScrubber()
    pem = f"{_PEM_BEGIN}\n" + line * 20
    out = stream.feed("x" * 65000 + "\n" + pem[:700]) + stream.feed(pem[700:])
    out += stream.feed(line * 3 + f"{_PEM_END}\nafter\n") + stream.flush()
    assert "Ab3d" not in out
    assert out.endswith("after\n")


def _chunk(kind: str, text: str) -> dict[str, Any]:
    return {"sessionUpdate": kind, "content": {"type": "text", "text": text}}


def test_executor_keeps_thoughts_and_answer_in_order() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="fake-acp", scrub_output=True))
    events = []
    for kind, text in [
        ("agent_thought_chunk", "Let me compare."),
        ("agent_message_chunk", "Use A.\nIt is simpler."),
        ("agent_thought_chunk", "A second thought."),
    ]:
        events += ex._handle_session_update(_chunk(kind, text))
    events += ex._flush_stream_text()

    assert [e.text if isinstance(e, TextChunk) else e.delta for e in events] == [
        "Let me compare.",
        "Use A.\n",
        "It is simpler.",
        "A second thought.",
    ]


def test_quiet_stream_releases_a_sentence_but_not_a_half_token() -> None:
    stream = StreamScrubber()
    stream.feed(f"GITHUB_TOKEN={_PREFIXED[:12]}")
    assert stream.flush_if_sentence() == ""
    stream = StreamScrubber()
    stream.feed("Waiting for the build.")
    assert stream.flush_if_sentence() == "Waiting for the build."


def test_quiet_stream_releases_whole_words_and_holds_the_last_one() -> None:
    stream = StreamScrubber()
    assert stream.feed("one ") + stream.flush_quiet() == "one "
    assert stream.feed("two thr") + stream.flush_quiet() == "two "
    assert stream.feed("ee.") + stream.flush_quiet() == "three."
    assert stream.flush() == ""


@pytest.mark.parametrize("kind", ["agent_message_chunk", "agent_thought_chunk"])
def test_executor_shows_whole_words_of_a_quiet_answer_or_thought(kind: str) -> None:
    ex = AcpExecutor(AcpAgentConfig(command="fake-acp", scrub_output=True))
    assert ex._handle_session_update(_chunk(kind, "one tw")) == []
    (event,) = ex._flush_quiet_text()
    assert (event.text if isinstance(event, TextChunk) else event.delta) == "one "


@pytest.mark.parametrize(
    "secret",
    [
        f"DB_PASSWORD={_SYMBOLS}",
        f"export DB_PASSWORD=two {_LETTERS} words",
        f"DB_PASSWORD: {_SYMBOLS}",
        json.dumps({"a": "b", "DB_PASSWORD": f"two {_LETTERS}"}),
        repr({"DB_PASSWORD": _SYMBOLS}),
        json.dumps({"env": json.dumps({"DB_PASSWORD": _SYMBOLS})}),
        json.dumps({"tokens": [_LETTERS, _LETTERS]}),
        f"| DB_PASSWORD | {_LETTERS} |",
        f"tool --password {_SYMBOLS}",
        f"GITHUB_PAT={_LETTERS}",
        f"GITHUB_PAT=two {_LETTERS}",
        f"DB_PASSWORD: {_SENTENCE_PASSWORD}",
        f"Authorization: Bearer {_DOTTED_TOKEN}",
        f"Authorization: Bearer {_LETTERS}",
        f"API_KEY=two {_LETTERS}",
        f"CLIENT_SECRET=two {_LETTERS}",
        f"SSH_PASSPHRASE=two {_LETTERS}",
        f"send Bearer {_OPAQUE}",
        f"Cookie: a={_OPAQUE}; b={_OPAQUE}",
        f"MY_CREDENTIALS: {_SYMBOLS}",
        f"redis://:{_LETTERS}@host:6379",
        f"the value is {_PREFIXED} here",
        f"{_PEM_BEGIN}\n{_LETTERS * 3}\n{_LETTERS * 3}\n{_PEM_END}",
    ],
)
def test_a_stream_quiet_at_any_point_never_shows_part_of_a_secret(secret: str) -> None:
    full = f"{secret}\n"
    values = (_SYMBOLS, _LETTERS, _PREFIXED, _OPAQUE, _SENTENCE_PASSWORD, _DOTTED_TOKEN)
    pieces = {v[i : i + 6] for v in values for i in range(len(v) - 5)}
    assert not [p for p in pieces if p in scrub_secret_text(full)]
    for cut in range(len(full) + 1):
        stream = StreamScrubber()
        out = stream.feed(full[:cut]) + stream.flush_quiet()
        out += stream.feed(full[cut:]) + stream.flush_quiet() + stream.flush()
        assert not [p for p in pieces if p in out], (cut, out)


def test_quiet_release_of_a_long_line_does_not_backtrack() -> None:
    for text in ("a_" * 32_000, "word " * 13_000, "pat" * 21_000, "-- " * 21_000):
        stream = StreamScrubber()
        stream.feed(text)
        started = time.monotonic()
        stream.flush_quiet()
        assert time.monotonic() - started < 0.5


@pytest.mark.parametrize("stop", ["turn_end", "permission", "quiet", "quiet_words"])
async def test_run_turn_releases_held_text(stop: str, monkeypatch: pytest.MonkeyPatch) -> None:
    ex = AcpExecutor(AcpAgentConfig(command="fake-acp", scrub_output=True))
    order: list[str] = []
    text = {"quiet": "Finished.", "quiet_words": "one "}.get(stop, "no line break")

    async def _noop(*args: Any, **kwargs: Any) -> None:
        return None

    async def _session() -> str:
        return "s"

    async def _answer(request: dict[str, Any]) -> None:
        order.append("permission asked")
        ex._pending[ex._rpc_id].set_result({"result": {"stopReason": "end_turn"}})

    async def _send(message: dict[str, Any]) -> None:
        update = _chunk("agent_message_chunk", text)
        ex._queue.put_nowait({"method": "session/update", "params": {"update": update}})
        if stop == "permission":
            ex._queue.put_nowait({"id": 9, "method": "session/request_permission"})
        elif stop == "turn_end":
            ex._pending[message["id"]].set_result({"result": {"stopReason": "end_turn"}})

    for name, fake in [
        ("_start_process", _noop),
        ("_ensure_initialized", _noop),
        ("_ensure_session", _session),
        ("_apply_model_override", _noop),
        ("_apply_effort_override", _noop),
        ("_respond_to_agent_request", _answer),
        ("_send", _send),
    ]:
        monkeypatch.setattr(ex, name, fake)

    async for event in ex.run_turn([{"role": "user", "content": "hi"}], [], ""):
        if isinstance(event, TextChunk):
            order.append(event.text)
            if stop.startswith("quiet"):
                ex._pending[ex._rpc_id].set_result({"result": {"stopReason": "end_turn"}})
        elif isinstance(event, TurnComplete):
            order.append(f"done: {event.response}")

    asked = ["permission asked"] if stop == "permission" else []
    assert order == [text, *asked, f"done: {text}"]


def test_executor_scrubs_subagent_start_and_activity() -> None:
    ex = AcpExecutor(
        AcpAgentConfig(command="fake-acp", scrub_output=True),
        extension=generic_acp_extension(),
    )
    secret = f"export GITHUB_TOKEN={_PREFIXED}"
    events = []
    for meta in (
        {"event": "start", "id": "a", "title": secret, "task": secret},
        {"event": "tool", "id": "a", "callId": "c", "name": secret, "args": {"c": secret}},
    ):
        events += ex._handle_session_update(
            {"sessionUpdate": "tool_call_update", "_meta": {"omnigent/subagent": meta}}
        )

    assert len(events) == 2
    assert _PREFIXED not in str(events)


def test_a_tool_frame_between_two_halves_of_a_token_does_not_split_it() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="fake-acp", scrub_output=True))
    full = f"GITHUB_TOKEN={_PREFIXED}\n"
    frame = {
        "sessionUpdate": "tool_call_update",
        "toolCallId": "bg",
        "status": "completed",
        "content": [],
    }
    out = ""
    for update in (
        _chunk("agent_message_chunk", full[:25]),
        frame,
        _chunk("agent_message_chunk", full[25:]),
    ):
        out += "".join(
            e.text for e in ex._handle_session_update(update) if isinstance(e, TextChunk)
        )
    assert out == f"GITHUB_TOKEN={REDACTED}\n"


def test_text_after_a_cut_off_key_is_released_again() -> None:
    stream = StreamScrubber()
    pem = f"{_PEM_BEGIN}\n" + ("Ab3d" * 16 + "\n") * 20
    out = stream.feed("x" * 65000 + "\n" + pem[:700]) + stream.feed(pem[700:])
    out += stream.feed("That was the key.\n") + stream.flush()
    assert "Ab3d" not in out
    assert out.endswith("That was the key.\n")


def test_a_cut_off_key_before_bracketed_text_and_an_end_marker_is_masked() -> None:
    body = "Ab3d" * 16
    scrubbed = scrub_secret_text(f"{_PEM_BEGIN}\n{body}\nnote: [cut]\n{_PEM_END}\n")
    assert body not in scrubbed
    assert ": [cut]" in scrubbed


@pytest.mark.parametrize(
    "text",
    [
        "API_KEY: " + "a_" * 40 + "!",
        "SECRET_KEY: test_" + "user_name_" * 14 + "!",
        "SIGNING_KEY: x" + "_" * 40 + "-",
    ],
    ids=["underscores", "snake-case", "blank"],
)
def test_an_underscore_run_after_a_colon_does_not_backtrack(text: str) -> None:
    started = time.monotonic()
    scrub_secret_text(text)
    assert time.monotonic() - started < 0.1


def test_a_quoted_environment_name_masks_a_plain_word_password() -> None:
    text = json.dumps({"DB_PASSWORD": "correcthorse" + "battery"})
    assert scrub_secret_text(text) == json.dumps({"DB_PASSWORD": REDACTED})


async def test_run_turn_releases_held_text_when_the_shared_agent_dies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ex = AcpExecutor(AcpAgentConfig(command="fake-acp", scrub_output=True))

    async def _dying_turn(*args: Any) -> Any:
        for event in ex._handle_session_update(_chunk("agent_message_chunk", "last line")):
            yield event
        raise ConnectionError("agent gone")

    monkeypatch.setattr(ex, "_open_shared_process", object())
    monkeypatch.setattr(ex, "_run_turn", _dying_turn)
    events = [e async for e in ex.run_turn([{"role": "user", "content": "hi"}], [], "")]

    assert [e.text for e in events if isinstance(e, TextChunk)] == ["last line"]
    assert isinstance(events[-1], ExecutorError)
