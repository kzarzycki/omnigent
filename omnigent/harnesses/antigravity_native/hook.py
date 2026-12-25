"""Synchronous PreToolUse policy hook entrypoint for native Antigravity (agy 1.5+).

Invoked by ``agy`` via ``<gemini_dir>/config/hooks.json`` before every tool
call. Reads ``agy``'s camelCase ``PreToolUse`` JSON payload from stdin,
evaluates the tool call against Omnigent's policy engine via the session's
local tool relay (``POST /policies/evaluate``), and emits strict ``agy``
protojson on stdout: ``{"decision": "allow" | "deny" | "ask", ...}``.

Because ``agy`` treats crashing or non-zero user hooks as fail-open, this
entrypoint wraps its entire execution in a top-level exception handler that
always exits ``0`` and emits a valid ``{"decision": "deny", "reason": ...}``
JSON object on any error, malformed input, missing relay config, or
unreachable server.
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

from omnigent.native import policy_allow_cache
from omnigent.native.native_policy_hook import (
    PolicyHookEvaluationRequest,
    hook_payload_to_evaluation_request,
    post_relay_evaluate,
    read_relay_policy_config,
    relay_policy_evaluate_url,
)

# Long-poll budget matching claude-native and codex-native so server-side ASK
# gates can wait for a human approval without timing out prematurely.
_EVALUATE_POLICY_TIMEOUT_S = 86400.0
# The bridge's ANTIGRAVITY_NATIVE_BRIDGE_DIR_ENV_VAR: importing the bridge here
# would cost every tool call more than the policy check does.
_BRIDGE_DIR_ENV_VAR = "HARNESS_ANTIGRAVITY_NATIVE_BRIDGE_DIR"
_BRIDGE_STATE_FILE = "state.json"
_HARNESS_NAME = "antigravity-native"
_HOOK_LABEL = "antigravity evaluate-policy hook"

_VERDICT_MAP: dict[str, str] = {
    "ALLOW": "allow",
    "DENY": "deny",
    "ASK": "ask",
    "POLICY_ACTION_ALLOW": "allow",
    "POLICY_ACTION_DENY": "deny",
    "POLICY_ACTION_ASK": "ask",
}


def deny_output(reason: str) -> dict[str, str]:
    """Build a strict ``agy`` protojson ``deny`` response."""
    return {
        "decision": "deny",
        "reason": reason.strip() or "Denied by Omnigent policy.",
    }


def parse_agy_pre_tool_use_payload(
    payload: Mapping[str, object],
) -> tuple[str, dict[str, object], dict[str, object]]:
    """Extract ``(tool_name, tool_input, context)`` from an ``agy`` ``PreToolUse`` payload.

    Accepts both ``agy``'s canonical nested ``toolCall`` shape
    (``{"toolCall": {"id", "name", "args"}, "cwd", "modelName", ...}``) and
    flat fallback shapes (``{"tool_name", "tool_input"}`` or ``{"name", "args"}``).

    :param payload: Decoded JSON object from stdin.
    :returns: ``(tool_name, tool_input, context)``.
    :raises ValueError: If no non-empty tool name can be extracted.
    """
    tool_call = payload.get("toolCall")
    tool_name: object = None
    raw_args: object = None
    tool_call_id: object = None

    if isinstance(tool_call, Mapping):
        tool_name = tool_call.get("name")
        raw_args = tool_call.get("args")
        tool_call_id = tool_call.get("id")
    else:
        tool_name = payload.get("tool_name", payload.get("name"))
        raw_args = payload.get("tool_input", payload.get("args"))
        tool_call_id = payload.get("tool_call_id", payload.get("id"))

    if not isinstance(tool_name, str) or not tool_name.strip():
        raise ValueError("PreToolUse payload is missing a valid tool name.")

    if raw_args is None:
        tool_input: dict[str, object] = {}
    elif isinstance(raw_args, Mapping):
        tool_input = {str(k): v for k, v in raw_args.items()}
    else:
        raise ValueError("PreToolUse payload tool arguments must be a JSON object.")

    context: dict[str, object] = {"harness": _HARNESS_NAME}
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd:
        context["cwd"] = cwd
    model_name = payload.get("modelName", payload.get("model"))
    if isinstance(model_name, str) and model_name:
        context["model"] = model_name
    if isinstance(tool_call_id, str) and tool_call_id:
        context["tool_call_id"] = tool_call_id

    return tool_name, tool_input, context


def build_agy_evaluation_request(
    payload: Mapping[str, object],
) -> PolicyHookEvaluationRequest | None:
    """Convert an ``agy`` ``PreToolUse`` payload into an Omnigent ``EvaluationRequest``.

    Returns ``None`` only for ``mcp__omnigent__*`` tools already enforced on the
    Omnigent MCP relay path.
    """
    tool_name, tool_input, context = parse_agy_pre_tool_use_payload(payload)
    request = hook_payload_to_evaluation_request(
        "PreToolUse",
        {"tool_name": tool_name, "tool_input": tool_input},
    )
    if request is None:
        return None
    event_context = request["event"]["context"]
    event_context.update(context)
    return request


def evaluation_response_to_agy_output(eval_response: Mapping[str, object]) -> dict[str, str]:
    """Translate an Omnigent ``EvaluationResponse`` into strict ``agy`` protojson.

    Unknown or missing verdicts fail closed as ``"deny"``.
    """
    raw_verdict = eval_response.get("result")
    if raw_verdict is None:
        raw_verdict = eval_response.get("decision")
    if raw_verdict is None:
        raw_verdict = eval_response.get("action")

    if not isinstance(raw_verdict, str):
        return deny_output("Omnigent policy evaluation returned an unrecognized verdict.")

    decision = _VERDICT_MAP.get(raw_verdict.strip().upper())
    if decision is None:
        return deny_output(
            f"Omnigent policy evaluation returned an unsupported verdict ({raw_verdict!r})."
        )

    raw_reason = eval_response.get("reason")
    reason = raw_reason.strip() if isinstance(raw_reason, str) else ""

    if decision == "allow":
        output: dict[str, str] = {"decision": "allow"}
        if reason:
            output["reason"] = reason
        return output
    if decision == "ask":
        return {
            "decision": "ask",
            "reason": reason or "Approval required by Omnigent policy.",
        }
    return deny_output(reason or "Denied by Omnigent policy.")


def _parse_bridge_dir(argv: Sequence[str]) -> Path:
    """Parse ``--bridge-dir`` from *argv*, falling back to the bridge-dir env var."""
    bridge_dir: str | None = None
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--bridge-dir":
            if index + 1 >= len(argv):
                raise ValueError("--bridge-dir requires a path value.")
            bridge_dir = argv[index + 1]
            index += 2
            continue
        if arg.startswith("--bridge-dir="):
            bridge_dir = arg.split("=", 1)[1]
            index += 1
            continue
        index += 1

    if not bridge_dir:
        bridge_dir = os.environ.get(_BRIDGE_DIR_ENV_VAR)
    if not bridge_dir or not bridge_dir.strip():
        raise ValueError("Missing --bridge-dir argument for Omnigent policy hook.")
    return Path(bridge_dir)


def _bridge_session_id(bridge_dir: Path) -> object:
    """Return the session the bridge currently serves, or ``None`` before launch state."""
    try:
        state = json.loads((bridge_dir / _BRIDGE_STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return state.get("session_id") if isinstance(state, dict) else None


def evaluate_pre_tool_use(
    raw_stdin: str,
    bridge_dir: Path,
) -> dict[str, str]:
    """Evaluate one ``agy`` ``PreToolUse`` stdin JSON payload and return protojson output."""
    if not raw_stdin or not raw_stdin.strip():
        return deny_output("Malformed PreToolUse input: empty stdin.")
    try:
        decoded = json.loads(raw_stdin)
    except json.JSONDecodeError as exc:
        return deny_output(f"Malformed PreToolUse JSON input: {exc}")
    if not isinstance(decoded, dict):
        return deny_output("Malformed PreToolUse input: expected a JSON object.")

    try:
        eval_request = build_agy_evaluation_request(decoded)
    except ValueError as exc:
        return deny_output(str(exc))
    if eval_request is None:
        # Omnigent MCP tools (mcp__omnigent__*) are already policy-enforced on the relay path.
        return {"decision": "allow"}

    # Read before the relay identity, so a session switch discards this answer.
    cache_generation = policy_allow_cache.generation(bridge_dir)
    relay = read_relay_policy_config(bridge_dir)
    if relay is None:
        return deny_output(
            "Omnigent policy evaluation unavailable (missing relay configuration); "
            "failing closed for this tool call."
        )
    relay_url, relay_token, session_id = relay
    url = relay_policy_evaluate_url(relay_url)
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {relay_token}",
    }

    requested_at = time.time()
    resp, api_error = post_relay_evaluate(
        url,
        headers,
        eval_request,
        _EVALUATE_POLICY_TIMEOUT_S,
        _HOOK_LABEL,
    )
    if resp is None:
        detail = f" Detail: {api_error}" if api_error else ""
        return deny_output(
            "Omnigent policy evaluation unavailable (could not reach or authenticate "
            f"to the Omnigent server); failing closed for this tool call.{detail}"
        )
    if not resp.content:
        return deny_output(
            "Omnigent policy evaluation returned an empty response; "
            "failing closed for this tool call."
        )
    try:
        eval_response = resp.json()
    except ValueError:
        return deny_output(
            "Omnigent policy evaluation returned malformed JSON; "
            "failing closed for this tool call."
        )
    if not isinstance(eval_response, dict):
        return deny_output(
            "Omnigent policy evaluation returned a non-object response; "
            "failing closed for this tool call."
        )

    # The relay evaluated its own session, which can trail a session switch.
    if _bridge_session_id(bridge_dir) in (None, session_id):
        policy_allow_cache.record(bridge_dir, cache_generation, eval_response, requested_at)
    return evaluation_response_to_agy_output(eval_response)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the ``agy`` ``PreToolUse`` policy hook.

    Always emits a valid protojson decision object on stdout and exits ``0`` so
    ``agy`` parses the decision instead of failing open on a hook crash.
    """
    try:
        raw_argv = sys.argv[1:] if argv is None else argv
        bridge_dir = _parse_bridge_dir(raw_argv)
        raw_stdin = sys.stdin.read()
        output = evaluate_pre_tool_use(raw_stdin, bridge_dir)
    except Exception as exc:
        print(f"omnigent {_HOOK_LABEL}: {exc}", file=sys.stderr)
        output = deny_output(f"Omnigent policy hook failed closed: {exc}")

    sys.stdout.write(json.dumps(output) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
