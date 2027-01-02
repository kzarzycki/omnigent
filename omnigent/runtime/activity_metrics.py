"""Deterministic server-side activity classification, OTel metrics, and tool-call spans.

Observes persisted ``function_call`` / ``function_call_output`` items and usage
growth in memory (zero DB migrations, zero extra hot-path queries once a
session's labels are cached) and emits:

- Three low-cardinality OpenTelemetry counters:
  - ``omnigent.activity.calls`` (``{call}``)
  - ``omnigent.activity.seconds`` (``s``)
  - ``omnigent.activity.cost`` (``USD``)
  whose labels stay strictly low-cardinality: ``activity``, ``subactivity``,
  ``omnigent.role``, ``omnigent.harness``, ``omnigent.repo``,
  ``omnigent.project``, ``omnigent.user`` (never ``session_id``, ``pr``, or raw
  command strings).
- One ``omnigent.activity.tool_call`` OpenTelemetry span per tool call carrying
  session/PR/tool/activity/duration/error attributes for trace-table analytics
  (still never raw command strings, arguments, or tool outputs).
"""

from __future__ import annotations

import json
import math
import re
import shlex
import time
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import pairwise
from pathlib import Path
from types import MappingProxyType
from typing import Any, NamedTuple

from opentelemetry import metrics as otel_metrics
from opentelemetry import trace as otel_trace
from opentelemetry.trace import Status, StatusCode

from omnigent.runtime import telemetry
from omnigent.runtime.telemetry import telemetry_guarded

_OTEL_METER_NAME = "omnigent.activity"
_OTEL_TRACER_NAME = "omnigent.activity"
CALLS_METRIC_NAME = "omnigent.activity.calls"
SECONDS_METRIC_NAME = "omnigent.activity.seconds"
COST_METRIC_NAME = "omnigent.activity.cost"
TOOL_CALL_SPAN_NAME = "omnigent.activity.tool_call"

_SPAN_ATTR_KEYS = ("omnigent.root_session.id", "omnigent.pr", "omnigent.active_pr")

# A usage update with no tool call of its own, and none running, is the model answering.
SYNTHESIS_ACTIVITY = ("reasoning", "synthesis")
# Time since the previous usage update with no tool running that counts as the session
# waiting for its user rather than for the model.
_IDLE_GAP_S = 300.0

# Bounded session, in-flight, and counted-interval caches; oldest entries evict past the cap.
_MAX_TRACKED_SESSIONS = 2048
_MAX_INFLIGHT_PER_SESSION = 256
_MAX_COUNTED_INTERVALS_PER_SESSION = 256
# Longest inner MCP server or tool name recorded on a span.
_MAX_MCP_NAME_CHARS = 128
# The receipt a repl script that moved to the background returns. It opens a line of the
# result, or a JSON string when the result is wrapped in content blocks.
_BACKGROUND_RECEIPT = re.compile(
    r'(?:^|\n|\\n|")#(\d{1,9}) is still running after [^\n"]{1,20}, so it moved to the background'
)

ACTIVITIES = frozenset(
    {
        "coding",
        "building",
        "linting",
        "testing",
        "e2e",
        "verifying",
        "loop_overhead",
        "research",
        "waiting",
        "reasoning",
        "other",
    }
)
SUBACTIVITIES = frozenset(
    {
        "edit",
        "docs",
        "notebook",
        "compile",
        "deps",
        "typecheck",
        "lint",
        "format",
        "unit",
        "smoke",
        "detached_poll",
        "e2e",
        "browser",
        "android_emulator",
        "acceptance",
        "review",
        "mutation",
        "gate",
        "evidence",
        "orchestration",
        "git",
        "forge",
        "tracker",
        "env",
        "read",
        "search",
        "inspect",
        "web",
        "sync_poll",
        "unknown",
    }
)

# Dominance ordering for compound shell commands and REPL scripts:
# e2e > verifying > testing > building > linting > waiting > coding >
# loop_overhead > research > other
_DOMINANCE_WEIGHTS: dict[str, float] = {
    "e2e": 12.0,
    "verifying": 11.0,
    "testing": 10.0,
    "building": 9.0,
    "linting": 8.0,
    "waiting": 7.0,
    "coding": 5.0,
    "loop_overhead": 3.0,
    "research": 1.5,
    "other": 1.0,
}

_SHELL_TOOLS = frozenset(
    {
        "Bash",
        "bash",
        "run_command",
        "exec_command",
        "shell",
        "shell_command",
        "terminal",
    }
)
_EDIT_TOOLS = frozenset(
    {
        "Edit",
        "Write",
        "MultiEdit",
        "edit_file",
        "write_file",
        "apply_patch",
        "replace_file_content",
        "multi_replace_file_content",
    }
)
_READ_TOOLS = frozenset(
    {
        "Read",
        "read_file",
        "view_file",
        "view_file_outline",
        "view_code_item",
        "list_dir",
        "LS",
        "read_resource",
        "list_resources",
    }
)
_SEARCH_TOOLS = frozenset(
    {
        "Glob",
        "Grep",
        "find_by_name",
        "grep_search",
        "ripgrep",
    }
)
_WEB_TOOLS = frozenset({"WebSearch", "WebFetch", "search_web", "read_url_content"})
_WAIT_TOOLS = frozenset({"schedule", "ask_question", "AskUserQuestion"})
_BOILERPLATE_CMDS = frozenset(
    {
        "cd",
        "echo",
        "printf",
        "true",
        "false",
        "export",
        "set",
        "unset",
        "mkdir",
        "touch",
        "pwd",
        "test",
        "[",
        "[[",
        "if",
        "fi",
        "for",
        "done",
        "while",
        "then",
        "else",
        "elif",
        "trap",
        "wait",
        "exit",
        "return",
        ":",
    }
)
_SSH_VAL_OPTS = frozenset(
    {
        "-b",
        "-c",
        "-D",
        "-E",
        "-e",
        "-F",
        "-I",
        "-i",
        "-J",
        "-L",
        "-l",
        "-m",
        "-O",
        "-o",
        "-p",
        "-Q",
        "-R",
        "-S",
        "-W",
        "-w",
    }
)
_POLL_PROBES = frozenset({"tail", "head", "cat", "grep", "pgrep", "ps"})
_TEST_PROC_MARKERS = (
    "pytest",
    "unittest",
    "vitest",
    "cargo test",
    "xcodebuild",
    "acceptance",
    "jest",
    "mocha",
)
_TEST_LOG_RE = re.compile(
    r"(?:^|[/\s\"'=._-])(?:test[a-z0-9._-]*|tests|pytest|unittest|vitest|acceptance|gate)"
    r"[a-z0-9._-]*\.(?:log|out|txt)\b"
)
_PREFIX_ASSIGN_RE = re.compile(
    r"^([A-Za-z_][A-Za-z0-9_]*)=(\$\([^)]*\)|'[^']*'|\"[^\"]*\"|\S*)\s+(.*)$",
    re.DOTALL,
)
_VAR_TOKEN_RE = re.compile(
    r"\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*(?:\[[^\]]*\])?(?::-)?\})"
)
_DYNAMIC_REPL_SOURCE_RE = re.compile(
    r"(?<![.\w$])(?:exec|eval)\s*\("
    r"|\(\s*0\s*,\s*eval\s*\)\s*\("
    r"|\bnew\s+Function\s*\("
    r"|\b(?:cp|child_process)\s*\.\s*exec\s*\((?!\s*['\"`])"
    r"|\b(?:execSync|spawnSync)\s*\((?!\s*['\"`])"
)
_SPAWN_INTERP_C_RE = re.compile(
    r"(?:\b(?:cp|child_process)\s*\.\s*spawn|\bspawnSync)\s*\(\s*"
    r"(['\"])(?:[^'\"\\]*/)?(?:sh|bash|zsh|dash|python3?|node|ruby|perl)\1"
    r"\s*,\s*\[\s*(['\"])-[a-zA-Z]*[ce]\2\s*,\s*(?!['\"`])"
)
_JS_REGEX_PREV_KEYWORDS = frozenset(
    {
        "return",
        "throw",
        "case",
        "delete",
        "void",
        "typeof",
        "yield",
        "await",
        "in",
        "instanceof",
        "new",
        "of",
        "do",
        "else",
        "export",
        "default",
    }
)
_JS_REGEX_PREV_CHARS = frozenset("([{,;:?=!&|^~+-*%<>/}")
_INTERPRETER_CMDS = frozenset(
    {"sh", "bash", "zsh", "dash", "python", "python3", "node", "ruby", "perl"}
)
_EVAL_FLAG_INTERPRETERS = frozenset({"node", "ruby", "perl"})
_EVAL_FLAGS = frozenset({"-e", "--eval", "-p", "--print"})
_HEREDOC_MARKER_RE = re.compile(r"<<-?\s*(?:'([^']+)'|\"([^\"]+)\"|([A-Za-z_][A-Za-z0-9_]*))")
_HEREDOC_REDIR_RE = re.compile(r">>?\s*(?:'([^']+)'|\"([^\"]+)\"|([^\s;|&]+))")
_DASH_C_FLAG_RE = re.compile(r"^-[a-zA-Z]*c$")
_WRITTEN_PATH_RE = re.compile(
    r"\b(?:write|writeFileSync|writeFile)\s*\(\s*(?:(['\"`])([^'\"`]+)\1|([A-Za-z_$][\w$]*))\s*,"
)
_JS_VAR_LIT_RE = re.compile(r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(['\"`])([^'\"`]+)\2")
_CP_PREFIX_RE = re.compile(r"\b(?:cp|child_process)\s*\.\s*$")
_SHELL_WRAPPER_CALL_RE = re.compile(
    r"(?<![A-Za-z0-9_$.])(?:\$|sh|execSync)\s*[(`]|\b(?:cp|child_process)\s*\.\s*(?:exec|execSync|spawn|spawnSync)\s*\("
)
_LOCAL_DEF_RE = re.compile(
    r"\b(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\("
    r"|(?<![.\w$])(?:(?:const|let|var)\s+)?([A-Za-z_$][\w$]*)\s*(?<![=!<>])=(?!=)\s*(?:async\s+)?function(?:\s+[A-Za-z_$][\w$]*)?\s*\("
    r"|(?<![.\w$])(?:(?:const|let|var)\s+)?([A-Za-z_$][\w$]*)\s*(?<![=!<>])=(?!=)\s*(?:async\s+)?\("
    r"|(?<![.\w$])(?:(?:const|let|var)\s+)?([A-Za-z_$][\w$]*)\s*(?<![=!<>])=(?!=)\s*(?:async\s+)?([A-Za-z_$][\w$]*)\s*=>"
    r"|(?<=[{,])\s*([A-Za-z_$][\w$]*)\s*:\s*(?:async\s+)?function(?:\s+[A-Za-z_$][\w$]*)?\s*\("
    r"|(?<=[{,])\s*([A-Za-z_$][\w$]*)\s*:\s*(?:async\s+)?\("
    r"|(?<=[{,])\s*([A-Za-z_$][\w$]*)\s*:\s*(?:async\s+)?([A-Za-z_$][\w$]*)\s*=>"
)
_OBJ_OWNER_RE = re.compile(r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*\{[^{}]*$")
_REPL_HIGH_SIGNAL_ACTIVITIES = frozenset({"e2e", "verifying", "testing", "building"})


def _plain_literal_value(raw_value: str) -> str | None:
    """Return the unquoted value if *raw_value* is a plain shell literal, else ``None``."""
    if len(raw_value) >= 2 and raw_value[0] == "'" and raw_value[-1] == "'":
        return raw_value[1:-1]
    if len(raw_value) >= 2 and raw_value[0] == '"' and raw_value[-1] == '"':
        inner = raw_value[1:-1]
        if "$" in inner or "`" in inner:
            return None
        return inner
    if any(ch in raw_value for ch in ("$", "`", "(", ")")):
        return None
    return raw_value


def _parse_pure_assignments(stmt: str) -> list[tuple[str, str | None]] | None:
    """Parse a statement made only of shell assignments into ``(name, literal_or_none)`` pairs."""
    s = re.sub(r"^(?:then|else|do|!|\(|\{)\s+", "", stmt.strip())
    s = re.sub(r"^(?:export|readonly|local)\s+", "", s)
    if not s:
        return None
    pairs: list[tuple[str, str | None]] = []
    i = 0
    n = len(s)
    while i < n:
        while i < n and s[i].isspace():
            i += 1
        if i >= n:
            break
        m = re.match(r"([A-Za-z_][A-Za-z0-9_]*)(\+?=)", s[i:])
        if m is None:
            return None
        name = m.group(1)
        is_append = m.group(2) == "+="
        i += m.end()
        val_start = i
        sq = dq = bt = False
        paren_depth = 0
        subst_dq_stack: list[bool] = []
        if i < n and s[i] == "(":
            paren_depth = 1
            i += 1
        while i < n:
            ch = s[i]
            if ch == "\\" and not sq and i + 1 < n:
                i += 2
                continue
            if ch == "'" and not dq and not bt:
                sq = not sq
                i += 1
                continue
            if ch == '"' and not sq and not bt:
                dq = not dq
                i += 1
                continue
            if ch == "`" and not sq:
                bt = not bt
                i += 1
                continue
            if not sq and not bt and ch == "$" and i + 1 < n and s[i + 1] == "(":
                subst_dq_stack.append(dq)
                dq = False
                paren_depth += 1
                i += 2
                continue
            if not sq and not dq and not bt:
                if ch == "(" and paren_depth > 0:
                    paren_depth += 1
                    i += 1
                    continue
                if ch == ")" and paren_depth > 0:
                    paren_depth -= 1
                    if subst_dq_stack:
                        dq = subst_dq_stack.pop()
                    i += 1
                    continue
                if ch.isspace() and paren_depth == 0:
                    break
            i += 1
        pairs.append((name, None if is_append else _plain_literal_value(s[val_start:i])))
    return pairs or None


def _extract_written_paths(code: str) -> set[str]:
    """Return script paths or variable placeholders passed as the first arg to ``write*``."""
    var_lits = {m.group(1): m.group(3) for m in _JS_VAR_LIT_RE.finditer(code)}
    paths: set[str] = set()
    for m in _WRITTEN_PATH_RE.finditer(code):
        lit = m.group(2)
        ident = m.group(3)
        if lit:
            paths.add(lit)
        elif ident:
            paths.add(f"${{{ident}}}")
            paths.add(f"${ident}")
            if ident in var_lits:
                paths.add(var_lits[ident])
    return paths


def _blank_preserving_newlines(text: str) -> str:
    return "".join("\n" if ch == "\n" else " " for ch in text)


def _split_top_level_commas(text: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    start = 0
    for i, ch in enumerate(text):
        if ch in "([{":
            depth += 1
        elif ch in ")]}" and depth > 0:
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return parts


class _LocalShHelper(NamedTuple):
    start: int
    body_start: int
    end: int
    name: str
    params: set[str]
    cmd_param_indices: frozenset[int]
    owner: str | None = None


def _extract_param_slots(params_text: str) -> list[set[str]]:
    """Extract bound JS parameter identifier names grouped by argument index."""
    slots: list[set[str]] = []
    for part in _split_top_level_commas(params_text):
        names: set[str] = set()
        lhs = part.split("=", 1)[0].strip().lstrip(".")
        if re.fullmatch(r"[A-Za-z_$][\w$]*", lhs):
            names.add(lhs)
        elif lhs.startswith("{") and lhs.endswith("}"):
            for item in _split_top_level_commas(lhs[1:-1]):
                field = item.split("=", 1)[0].strip().lstrip(".")
                if ":" in field:
                    field = field.split(":", 1)[1].strip()
                if re.fullmatch(r"[A-Za-z_$][\w$]*", field):
                    names.add(field)
        slots.append(names)
    return slots


def _call_arg_span(text: str, open_paren: int, arg_index: int = 0) -> tuple[int, int] | None:
    """Return ``(start, end)`` of the ``arg_index``-th argument after ``open_paren``."""
    n = len(text)
    depth = 0
    cur_idx = 0
    cur_start = open_paren + 1
    for i in range(open_paren + 1, n):
        ch = text[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            if depth == 0:
                if cur_idx == arg_index:
                    return (cur_start, i)
                return None
            depth -= 1
        elif ch == "," and depth == 0:
            if cur_idx == arg_index:
                return (cur_start, i)
            cur_idx += 1
            cur_start = i + 1
    if cur_idx == arg_index:
        return (cur_start, n)
    return None


def _arg_param_name(arg_text: str, params: set[str]) -> str | None:
    """Return the parameter name if *arg_text* directly forwards one of *params*."""
    arg = arg_text.strip()
    if arg.startswith("..."):
        arg = arg[3:].strip()
    if arg in params:
        return arg
    # Concatenation like 'bash -c ' + c: string literal is blanked to quotes of spaces.
    m = re.match(r"^(?:' *'|\" *\")\s*\+\s*([A-Za-z_$][\w$]*)$", arg)
    if m and m.group(1) in params:
        return m.group(1)
    return None


def _scan_template_literal_body(code: str, open_tick: int) -> str | None:
    """Return raw body inside the template literal starting at *open_tick*, or ``None``."""
    n = len(code)
    if open_tick >= n or code[open_tick] != "`":
        return None
    j = open_tick + 1
    # Stack entries: -1 for inside template text, >= 0 for brace depth inside ${...}.
    stack: list[int] = [-1]
    while j < n:
        c = code[j]
        if c == "\\" and j + 1 < n:
            j += 2
            continue
        if stack[-1] < 0:
            if c == "`":
                stack.pop()
                if not stack:
                    return code[open_tick + 1 : j]
            elif c == "$" and j + 1 < n and code[j + 1] == "{":
                stack.append(0)
                j += 2
                continue
        else:
            if c in ("'", '"'):
                quote = c
                j += 1
                while j < n:
                    sc = code[j]
                    if sc == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if sc == quote:
                        break
                    j += 1
            elif c == "`":
                stack.append(-1)
            elif c == "{":
                stack[-1] += 1
            elif c == "}":
                if stack[-1] == 0:
                    stack.pop()
                else:
                    stack[-1] -= 1
        j += 1
    return None


def _command_position_params_in_template(tmpl_body: str, params: set[str]) -> set[str]:
    """Return subset of *params* used in command position inside *tmpl_body*."""
    if not params or "${" not in tmpl_body:
        return set()
    cmd_params: set[str] = set()
    for p in params:
        if not re.search(rf"\$\{{\s*{re.escape(p)}\s*\}}", tmpl_body):
            continue
        only_p = re.sub(
            r"\$\{\s*([A-Za-z_$][\w$]*)\s*\}",
            lambda m, target=p: m.group(0) if m.group(1) == target else "HELPER_PARAM",
            tmpl_body,
        )
        if "${" in only_p and _is_dynamic_shell_template(only_p):
            cmd_params.add(p)
    return cmd_params


def _command_position_params(
    code: str, stripped_js: str, body_start: int, end: int, params: set[str]
) -> set[str]:
    """Return subset of *params* that supply executed command source in a helper body."""
    cmd_params: set[str] = set()
    for m in _SHELL_WRAPPER_CALL_RE.finditer(stripped_js, body_start, end):
        delim_idx = m.end() - 1
        delim = stripped_js[delim_idx]
        if delim == "`":
            tmpl_body = _scan_template_literal_body(code, delim_idx)
            if tmpl_body is not None:
                cmd_params.update(_command_position_params_in_template(tmpl_body, params))
            continue
        span = _call_arg_span(stripped_js, delim_idx, 0)
        if span is None:
            continue
        arg_start, arg_end = span
        while arg_start < arg_end and stripped_js[arg_start].isspace():
            arg_start += 1
        if arg_start < arg_end and code[arg_start] == "`":
            tmpl_body = _scan_template_literal_body(code, arg_start)
            if tmpl_body is not None:
                cmd_params.update(_command_position_params_in_template(tmpl_body, params))
            continue
        pname = _arg_param_name(stripped_js[arg_start:arg_end], params)
        if pname is not None:
            if arg_start < arg_end and code[arg_start] in ("'", '"'):
                _, is_dyn, _ = _scan_arg_at(code, arg_start)
                if not is_dyn:
                    continue
            cmd_params.add(pname)
    return cmd_params


def _local_sh_helpers(code: str, stripped_js: str) -> list[_LocalShHelper]:
    """Return local shell-wrapper definitions with their command-position parameter indices."""
    helpers: list[_LocalShHelper] = []
    n = len(stripped_js)
    last_end = 0
    for m in _LOCAL_DEF_RE.finditer(stripped_js):
        if m.start() < last_end:
            continue
        name = (
            m.group(1)
            or m.group(2)
            or m.group(3)
            or m.group(4)
            or m.group(6)
            or m.group(7)
            or m.group(8)
            or ""
        )
        is_obj_method = bool(m.group(6) or m.group(7) or m.group(8))
        single_param = m.group(5) or m.group(9)
        needs_arrow = bool(m.group(3) or m.group(7))
        i = m.end()
        if single_param:
            slots = [{single_param}]
        else:
            p_start = i
            depth = 1
            while i < n and depth > 0:
                if stripped_js[i] == "(":
                    depth += 1
                elif stripped_js[i] == ")":
                    depth -= 1
                i += 1
            if depth != 0:
                last_end = i
                continue
            slots = _extract_param_slots(stripped_js[p_start : i - 1])
            while i < n and stripped_js[i].isspace():
                i += 1
            if needs_arrow:
                if stripped_js[i : i + 2] != "=>":
                    continue
                i += 2
        params = set().union(*slots) if slots else set()
        if not params:
            continue
        while i < n and stripped_js[i].isspace():
            i += 1
        unclosed_body = False
        if i < n and stripped_js[i] == "{":
            depth = 1
            body_start = i
            i += 1
            while i < n and depth > 0:
                if stripped_js[i] == "{":
                    depth += 1
                elif stripped_js[i] == "}":
                    depth -= 1
                i += 1
            end = i
            unclosed_body = depth != 0
        else:
            body_start = i
            paren = bracket = brace = 0
            while i < n:
                ch = stripped_js[i]
                if ch == "(":
                    paren += 1
                elif ch == ")":
                    if paren == 0:
                        break
                    paren -= 1
                elif ch == "[":
                    bracket += 1
                elif ch == "]":
                    if bracket == 0:
                        break
                    bracket -= 1
                elif ch == "{":
                    brace += 1
                elif ch == "}":
                    if brace == 0:
                        break
                    brace -= 1
                elif ch in (";", "\n") and paren == 0 and bracket == 0 and brace == 0:
                    break
                i += 1
            end = i
            unclosed_body = paren > 0 or bracket > 0 or brace > 0
        cmd_params = _command_position_params(code, stripped_js, body_start, end, params)
        if not cmd_params:
            if unclosed_body:
                last_end = end
            continue
        cmd_indices = frozenset(idx for idx, slot in enumerate(slots) if slot & cmd_params)
        owner: str | None = None
        if is_obj_method:
            om = _OBJ_OWNER_RE.search(stripped_js[: m.start()])
            owner = om.group(1) if om else None
        helpers.append(
            _LocalShHelper(m.start(), body_start, end, name, cmd_params, cmd_indices, owner)
        )
        last_end = end
    return helpers


def _enclosing_helper_params(pos: int, helpers: list[_LocalShHelper]) -> set[str]:
    params: set[str] = set()
    for helper in helpers:
        if helper.body_start <= pos < helper.end:
            params.update(helper.params)
    return params


def _first_call_arg_is_param(stripped_js: str, call_pos: int, params: set[str]) -> bool:
    """Return True if the call at *call_pos* forwards an enclosing helper parameter."""
    if not params:
        return False
    open_paren = stripped_js.find("(", call_pos)
    if open_paren == -1:
        return False
    span = _call_arg_span(stripped_js, open_paren, 0)
    if span is None:
        return False
    return _arg_param_name(stripped_js[span[0] : span[1]], params) is not None


def _scan_arg_at(code: str, arg_start: int) -> tuple[str | None, bool, int]:
    """Inspect arg starting at *arg_start*; return ``(literal_or_prefix, is_dynamic, end_idx)``."""
    n = len(code)
    j = arg_start
    while j < n and code[j].isspace():
        j += 1
    if j >= n:
        return (None, False, j)
    ch_j = code[j]
    if ch_j == "`":
        return (None, False, j)
    if ch_j in ("'", '"'):
        quote = ch_j
        buf: list[str] = []
        j += 1
        while j < n:
            c = code[j]
            if c == "\\" and j + 1 < n:
                buf.append(code[j + 1])
                j += 2
                continue
            if c == quote:
                j += 1
                break
            buf.append(c)
            j += 1
        lit = "".join(buf)
        k = j
        while k < n and code[k].isspace():
            k += 1
        if k < n and code[k] == "+":
            return (lit, _is_dynamic_concat_prefix(lit), j)
        return (lit, False, j)
    return (None, True, arg_start)


def _scan_call_arg_at(code: str, open_paren: int) -> tuple[str | None, bool, int]:
    """Inspect first arg after ``(``; return ``(literal_or_prefix, is_dynamic, end_idx)``."""
    return _scan_arg_at(code, open_paren + 1)


def _in_helper_header(pos: int, helpers: list[_LocalShHelper]) -> bool:
    """Return True if *pos* is inside a helper declaration header (e.g. ``function sh(c)``)."""
    return any(helper.start <= pos < helper.body_start for helper in helpers)


def _has_dynamic_helper_call(
    code: str,
    stripped_js: str,
    helpers: list[_LocalShHelper],
    written_paths: set[str],
) -> bool:
    """Return True if a local shell helper is invoked with dynamic or written-script source."""
    for helper in helpers:
        if not helper.name or helper.name in ("sh", "execSync", "exec"):
            continue
        esc = re.escape(helper.name)
        if helper.owner:
            call_target = rf"(?<![.\w$]){re.escape(helper.owner)}\s*\.\s*{esc}"
        else:
            call_target = rf"(?<![.\w$]){esc}"
        for m in re.finditer(rf"{call_target}\s*\(", stripped_js):
            pos = m.start()
            if _in_helper_header(pos, helpers):
                continue
            enc_params = _enclosing_helper_params(pos, helpers)
            open_paren = m.end() - 1
            for arg_idx in helper.cmd_param_indices:
                span = _call_arg_span(stripped_js, open_paren, arg_idx)
                if span is None:
                    continue
                arg_start, arg_end = span
                while arg_start < arg_end and stripped_js[arg_start].isspace():
                    arg_start += 1
                if arg_start >= arg_end:
                    continue
                if code[arg_start] == "`":
                    tmpl_body = _scan_template_literal_body(code, arg_start)
                    if tmpl_body is not None and (
                        _is_dynamic_shell_template(tmpl_body, ignored_params=enc_params)
                        or _executes_written_path(tmpl_body, written_paths)
                    ):
                        return True
                    continue
                if enc_params and _arg_param_name(stripped_js[arg_start:arg_end], enc_params):
                    continue
                lit, is_dyn, _ = _scan_arg_at(code, arg_start)
                if is_dyn or (bool(lit) and _executes_written_path(lit, written_paths)):
                    return True
        if 0 in helper.cmd_param_indices and re.search(
            rf"\.\s*(?:map|forEach|flatMap|filter|some|every)\s*\(\s*{call_target}\s*[,)]",
            stripped_js,
        ):
            return True
    return False


def _prev_nonspace_char(code: str, idx: int) -> str:
    k = idx - 1
    while k >= 0 and code[k].isspace():
        k -= 1
    return code[k] if k >= 0 else ""


def _scan_js_repl(
    code: str,
) -> tuple[str, list[tuple[int, str]], list[tuple[int, str, str | None, bool]]]:
    """Scan JS repl *code* in one linear pass with 1-to-1 offsets and no recursion.

    Returns ``(stripped_js, shell_templates, sh_calls)`` where:
    - ``stripped_js`` blanks comments, string/regex bodies, and non-expression template text with
      spaces (preserving newlines and length) while keeping ``${...}`` expressions visible.
    - ``shell_templates`` holds ``(pos, body)`` for real ``$`...` ``, ``$(`...`)``,
      ``sh(`...`)``, and ``execSync(`...`)`` / ``cp.exec(`...`)`` template calls.
    - ``sh_calls`` holds ``(pos, kind, literal_or_prefix, is_dynamic)`` for shell wrapper calls.
    """
    out: list[str] = []
    shell_templates: list[tuple[int, str]] = []
    sh_calls: list[tuple[int, str, str | None, bool]] = []
    # Each entry: [brace_depth, call_pos (-1 for non-shell template), body_start]
    template_stack: list[list[int]] = []
    can_start_regex = True
    i = 0
    n = len(code)
    cur_eol = -1
    failed_bracket_eol = -1
    failed_bracket_from = n

    def _scan_template_body(start_idx: int, call_pos: int, body_start: int) -> int:
        j = start_idx
        while j < n:
            c = code[j]
            if c == "\\" and j + 1 < n:
                out.append("\n" if code[j + 1] == "\n" else " ")
                out.append(" ")
                j += 2
                continue
            if c == "`":
                out.append("`")
                if call_pos >= 0:
                    shell_templates.append((call_pos, code[body_start:j]))
                return j + 1
            if c == "$" and j + 1 < n and code[j + 1] == "{":
                out.append("  ")
                template_stack.append([0, call_pos, body_start])
                return j + 2
            out.append("\n" if c == "\n" else " ")
            j += 1
        return n

    def _handle_wrapper_call(call_pos: int, kind: str, open_paren: int) -> int:
        k = open_paren + 1
        while k < n and code[k].isspace():
            k += 1
        if k < n and code[k] == "`":
            tmpl_body = _scan_template_literal_body(code, k)
            if tmpl_body is not None:
                after = k + len(tmpl_body) + 2
                while after < n and code[after].isspace():
                    after += 1
                if after < n and code[after] == "+":
                    sh_calls.append(
                        (call_pos, kind, tmpl_body, _is_dynamic_concat_prefix(tmpl_body))
                    )
            out.append(code[open_paren : k + 1])
            return _scan_template_body(k + 1, call_pos, k + 1)
        lit, is_dyn, _ = _scan_call_arg_at(code, open_paren)
        sh_calls.append((call_pos, kind, lit, is_dyn))
        out.append(code[open_paren : open_paren + 1])
        return open_paren + 1

    while i < n:
        ch = code[i]
        if ch == "/" and i + 1 < n and code[i + 1] == "/":
            start = i
            i += 2
            while i < n and code[i] != "\n":
                i += 1
            out.append(" " * (i - start))
            continue
        if ch == "/" and i + 1 < n and code[i + 1] == "*":
            end = code.find("*/", i + 2)
            end = n if end == -1 else end + 2
            out.append(_blank_preserving_newlines(code[i:end]))
            i = end
            continue
        if ch == "/" and can_start_regex:
            if cur_eol < i:
                eol = code.find("\n", i)
                cur_eol = n if eol == -1 else eol
            j = i + 1
            in_class = False
            closed = False
            bracket_pos = -1
            while j < cur_eol:
                c = code[j]
                if c == "\\" and j + 1 < cur_eol:
                    j += 2
                    continue
                if c == "[":
                    if not in_class:
                        if cur_eol == failed_bracket_eol and j >= failed_bracket_from:
                            in_class = True
                            bracket_pos = failed_bracket_from
                            break
                        in_class = True
                        bracket_pos = j
                    j += 1
                    continue
                if c == "]":
                    in_class = False
                    j += 1
                    continue
                if c == "/" and not in_class:
                    j += 1
                    closed = True
                    break
                j += 1
            if not closed and in_class and bracket_pos >= 0:
                failed_bracket_from = (
                    min(failed_bracket_from, bracket_pos)
                    if cur_eol == failed_bracket_eol
                    else bracket_pos
                )
                failed_bracket_eol = cur_eol
            if closed:
                while j < n and code[j].isalpha():
                    j += 1
                out.append(" " * (j - i))
                can_start_regex = False
                i = j
                continue
        if ch in ("'", '"'):
            quote = ch
            out.append(quote)
            start = i + 1
            i += 1
            while i < n:
                c = code[i]
                if c == "\\" and i + 1 < n:
                    i += 2
                    continue
                if c == quote:
                    out.append(_blank_preserving_newlines(code[start:i]))
                    out.append(quote)
                    i += 1
                    break
                i += 1
            else:
                out.append(_blank_preserving_newlines(code[start:n]))
            can_start_regex = False
            continue
        if ch == "`":
            out.append("`")
            i = _scan_template_body(i + 1, -1, i + 1)
            can_start_regex = False
            continue
        if template_stack:
            if ch == "{":
                template_stack[-1][0] += 1
                out.append(ch)
                can_start_regex = True
                i += 1
                continue
            if ch == "}":
                if template_stack[-1][0] > 0:
                    template_stack[-1][0] -= 1
                    out.append(ch)
                    can_start_regex = True
                    i += 1
                    continue
                _, call_pos, body_start = template_stack.pop()
                out.append(" ")
                i = _scan_template_body(i + 1, call_pos, body_start)
                can_start_regex = False
                continue
        if (
            ch == "$"
            and (i == 0 or not (code[i - 1].isalnum() or code[i - 1] in ("_", "$")))
            and _prev_nonspace_char(code, i) != "."
        ):
            j = i + 1
            while j < n and code[j].isspace():
                j += 1
            if j < n and code[j] == "`":
                out.append(code[i : j + 1])
                i = _scan_template_body(j + 1, i, j + 1)
                can_start_regex = False
                continue
            if j < n and code[j] == "(":
                out.append(code[i:j])
                i = _handle_wrapper_call(i, "$", j)
                can_start_regex = True
                continue
        if ch.isalpha() or ch in ("_", "$"):
            start = i
            i += 1
            while i < n and (code[i].isalnum() or code[i] in ("_", "$")):
                i += 1
            word = code[start:i]
            out.append(word)
            if word in ("sh", "execSync", "exec"):
                is_wrapper = word == "sh" or word == "execSync"
                if word == "exec" and _CP_PREFIX_RE.search(code[max(0, start - 32) : start]):
                    is_wrapper = True
                if is_wrapper:
                    j = i
                    while j < n and code[j].isspace():
                        j += 1
                    if j < n and code[j] == "(":
                        out.append(code[i:j])
                        i = _handle_wrapper_call(start, word, j)
                        can_start_regex = True
                        continue
            can_start_regex = word in _JS_REGEX_PREV_KEYWORDS
            continue
        if ch in ("+", "-") and i + 1 < n and code[i + 1] == ch and not can_start_regex:
            out.append(ch)
            out.append(ch)
            i += 2
            continue
        out.append(ch)
        if not ch.isspace():
            can_start_regex = ch in _JS_REGEX_PREV_CHARS
        i += 1
    return ("".join(out), shell_templates, sh_calls)


def _strip_js_strings_and_comments(code: str) -> str:
    """Replace JS comments, regex bodies, and quoted/template text with empty placeholders."""
    stripped, _, _ = _scan_js_repl(code)
    return stripped


def _skip_shell_launchers(tokens: list[str]) -> int:
    """Return index of the first non-launcher, non-assignment token in *tokens*."""
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx].lstrip("({")
        if not tok:
            idx += 1
            continue
        if tok in ("if", "then", "elif", "else", "do", "!"):
            idx += 1
            continue
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok):
            idx += 1
            continue
        base = Path(tok).name
        if base == "env":
            idx += 1
            while idx < n:
                if tokens[idx] in ("-u", "-C", "-S") and idx + 1 < n:
                    idx += 2
                elif tokens[idx].startswith("-") or "=" in tokens[idx]:
                    idx += 1
                else:
                    break
            continue
        if base in ("command", "time", "nohup"):
            idx += 1
            while idx < n and tokens[idx].startswith("-"):
                if tokens[idx] == "--":
                    idx += 1
                    break
                idx += 1
            continue
        if base == "nice":
            idx += 1
            while idx < n and tokens[idx].startswith("-"):
                if tokens[idx] == "--":
                    idx += 1
                    break
                if tokens[idx] in ("-n", "--adjustment") and idx + 1 < n:
                    idx += 2
                else:
                    idx += 1
            continue
        if base == "caffeinate":
            idx += 1
            while idx < n and tokens[idx].startswith("-"):
                t = tokens[idx]
                if t == "--":
                    idx += 1
                    break
                if not t.startswith("--") and len(t) >= 2 and t[-1] in ("t", "w") and idx + 1 < n:
                    idx += 2
                else:
                    idx += 1
            continue
        if base == "taskpolicy":
            idx += 1
            while idx < n and tokens[idx].startswith("-"):
                if tokens[idx] == "--":
                    idx += 1
                    break
                if tokens[idx] in ("-c", "-g", "-p", "-t", "-l", "-d", "-m") and idx + 1 < n:
                    idx += 2
                else:
                    idx += 1
            continue
        if base == "sudo":
            idx += 1
            while idx < n:
                if tokens[idx] in ("-u", "-g", "-C", "-h", "-p", "-r", "-t", "-U") and idx + 1 < n:
                    idx += 2
                elif tokens[idx].startswith("-") or "=" in tokens[idx]:
                    idx += 1
                else:
                    break
            continue
        if base == "timeout":
            idx += 1
            while idx < n and tokens[idx].startswith("-"):
                if tokens[idx] in ("-k", "--kill-after", "-s", "--signal") and idx + 1 < n:
                    idx += 2
                else:
                    idx += 1
            if idx < n:
                idx += 1
            continue
        if base == "uv" and idx + 1 < n and tokens[idx + 1] == "run":
            idx += 2
            while idx < n and tokens[idx].startswith("-"):
                if (
                    tokens[idx]
                    in (
                        "--with",
                        "-p",
                        "--python",
                        "--directory",
                        "--project",
                        "--group",
                        "--extra",
                    )
                    and idx + 1 < n
                ):
                    idx += 2
                else:
                    idx += 1
            continue
        if base in ("npx", "bunx"):
            idx += 1
            while idx < n and tokens[idx].startswith("-"):
                idx += 1
            continue
        if base == "mise" and idx + 1 < n and tokens[idx + 1] in ("exec", "x"):
            idx += 2
            while idx < n and tokens[idx] != "--":
                idx += 1
            if idx < n and tokens[idx] == "--":
                idx += 1
            continue
        break
    return idx


def _reads_program_from_stdin(cmd_name: str, args: list[str]) -> bool:
    """Return True if *cmd_name* with *args* reads its program (not just data) from stdin."""
    if "-n" in args:
        return False
    skip_next = False
    after_ddash = False
    for tok in args:
        if skip_next:
            skip_next = False
            continue
        if after_ddash:
            return tok == "-"
        if tok == "--":
            after_ddash = True
            continue
        if re.match(r"^[0-9]*[<>]|^&>", tok):
            skip_next = tok in (">", ">>", "<", "2>", "2>>", "&>")
            continue
        if tok in ("-", "-s"):
            return True
        if _DASH_C_FLAG_RE.fullmatch(tok):
            return False
        if cmd_name in _EVAL_FLAG_INTERPRETERS and tok in _EVAL_FLAGS:
            return False
        if cmd_name in ("python", "python3") and tok == "-m":
            return False
        if tok.startswith("-"):
            if tok in ("-o", "+o", "-O", "+O", "-W", "-X", "-r", "--require"):
                skip_next = True
            continue
        return False
    return True


def _is_dynamic_shell_template(body: str, *, ignored_params: set[str] | None = None) -> bool:
    """Return True if a JS template shell body executes an interpolated value as code."""
    if "${" not in body:
        return False
    if ignored_params:
        body = re.sub(
            r"\$\{\s*([A-Za-z_$][\w$]*)\s*\}",
            lambda m: "HELPER_PARAM" if m.group(1) in ignored_params else m.group(0),
            body,
        )
        if "${" not in body:
            return False
    lines = re.sub(r"\\\\?\n", " ", body).replace("\\n", "\n").splitlines()
    non_heredoc_lines: list[str] = []
    heredoc_written_paths: set[str] = set()
    li = 0
    while li < len(lines):
        line = lines[li]
        hm = _HEREDOC_MARKER_RE.search(line)
        if hm is None:
            non_heredoc_lines.append(line)
            li += 1
            continue
        marker = hm.group(1) or hm.group(2) or hm.group(3)
        header_before = line[: hm.start()]
        non_heredoc_lines.append(header_before)
        is_interp = False
        for stmt in _split_shell_statements(header_before):
            try:
                toks = shlex.split(stmt)
            except ValueError:
                toks = stmt.split()
            idx = _skip_shell_launchers(toks)
            if idx < len(toks) and Path(toks[idx]).name in _INTERPRETER_CMDS:
                is_interp = True
                break
        li += 1
        heredoc_body: list[str] = []
        while li < len(lines):
            if lines[li].strip() == marker:
                li += 1
                break
            heredoc_body.append(lines[li])
            li += 1
        if "${" in "\n".join(heredoc_body):
            if is_interp:
                return True
            rm = _HEREDOC_REDIR_RE.search(header_before)
            if rm is not None:
                heredoc_written_paths.add(rm.group(1) or rm.group(2) or rm.group(3))
    non_heredoc_text = "\n".join(non_heredoc_lines)
    for stmt in _split_shell_statements(non_heredoc_text):
        if "${" not in stmt:
            continue
        stages = _split_pipeline_stages(stmt)
        if len(stages) > 1:
            for si, stage in enumerate(stages[:-1]):
                if "${" not in stage:
                    continue
                for later in stages[si + 1 :]:
                    try:
                        ltoks = shlex.split(later)
                    except ValueError:
                        ltoks = later.split()
                    lidx = _skip_shell_launchers(ltoks)
                    if lidx < len(ltoks):
                        later_cmd = Path(ltoks[lidx]).name
                        if later_cmd in _INTERPRETER_CMDS and _reads_program_from_stdin(
                            later_cmd, ltoks[lidx + 1 :]
                        ):
                            return True
        cleaned = stmt.strip().strip("()")
        try:
            toks = shlex.split(cleaned)
        except ValueError:
            toks = cleaned.split()
        idx = _skip_shell_launchers(toks)
        if idx >= len(toks):
            continue
        cmd_tok = toks[idx]
        if cmd_tok.startswith("${") and not re.fullmatch(r"\$\{[^}]+\}/[A-Za-z0-9_./-]+", cmd_tok):
            return True
        cmd_name = Path(cmd_tok).name
        if cmd_name in _INTERPRETER_CMDS:
            rest = toks[idx + 1 :]
            for ri, tok in enumerate(rest):
                if tok == "--":
                    break
                is_eval_flag = bool(_DASH_C_FLAG_RE.fullmatch(tok)) or (
                    cmd_name in _EVAL_FLAG_INTERPRETERS and tok in _EVAL_FLAGS
                )
                if is_eval_flag and ri + 1 < len(rest) and "${" in rest[ri + 1]:
                    return True
    if heredoc_written_paths and _executes_written_path(non_heredoc_text, heredoc_written_paths):
        return True
    return False


def _is_dynamic_concat_prefix(prefix: str) -> bool:
    """Return True if concatenating runtime data after *prefix* executes it as code."""
    if not prefix.strip():
        return True
    return _is_dynamic_shell_template(prefix + "${_}")


def _matches_written_path(tok: str, written_paths: set[str]) -> bool:
    return tok in written_paths or any(wp.startswith("$") and wp in tok for wp in written_paths)


def _executes_written_path(cmd_text: str, written_paths: set[str]) -> bool:
    """Return True if *cmd_text* runs a script path written earlier in the same repl call."""
    if not written_paths:
        return False
    for stmt in _split_shell_statements(cmd_text):
        cleaned = stmt.strip().strip("()")
        try:
            toks = shlex.split(cleaned)
        except ValueError:
            toks = cleaned.split()
        idx = _skip_shell_launchers(toks)
        if idx >= len(toks):
            continue
        cmd_tok = toks[idx]
        if _matches_written_path(cmd_tok, written_paths):
            return True
        if Path(cmd_tok).name in _INTERPRETER_CMDS:
            arg_idx = idx + 1
            while arg_idx < len(toks):
                tok = toks[arg_idx]
                if tok.startswith("-"):
                    if tok in ("-o", "+o", "-O", "+O") or (
                        not tok.startswith("--") and len(tok) >= 2 and tok[-1] in ("o", "O")
                    ):
                        arg_idx += 2
                        continue
                    arg_idx += 1
                    continue
                if _matches_written_path(tok, written_paths):
                    return True
                break
    return False


def _expand_shell_vars(text: str, env_vars: Mapping[str, str]) -> str:
    """Substitute ``$NAME`` and ``${NAME}`` outside single quotes using literal *env_vars*."""
    if not env_vars or "$" not in text:
        return text
    out: list[str] = []
    sq = dq = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and not sq and i + 1 < n:
            out.append(ch)
            out.append(text[i + 1])
            i += 2
            continue
        if ch == "'" and not dq:
            sq = not sq
            out.append(ch)
            i += 1
            continue
        if ch == '"' and not sq:
            dq = not dq
            out.append(ch)
            i += 1
            continue
        if ch == "$" and not sq:
            m = _VAR_TOKEN_RE.match(text, i)
            if m is not None:
                tok = m.group(0)
                name = tok[2:-1] if tok.startswith("${") else tok[1:]
                if name in env_vars:
                    out.append(env_vars[name])
                    i = m.end()
                    continue
        out.append(ch)
        i += 1
    return "".join(out)


class _InflightCall(NamedTuple):
    tool_name: str
    activity: str
    subactivity: str
    start_mono: float
    start_ns: int
    # Inner MCP server and tool names of a wrapper call, as span attributes.
    mcp_attrs: Mapping[str, str] = MappingProxyType({})
    # Rebuilt from a re-delivered call: its result may already have a span, so an
    # entry that never sees a new result is dropped without one.
    restored: bool = False


@dataclass
class _SessionState:
    labels: dict[str, str] | None = None
    span_attrs: dict[str, str] | None = None
    excluded: bool = False
    inflight: OrderedDict[str, _InflightCall] = field(default_factory=OrderedDict)
    pending_weights: dict[tuple[str, str], float] = field(default_factory=dict)
    # The activity the last usage update was attributed to; kept for updates that land
    # while a tool is still running.
    last_activity: tuple[str, str] | None = None
    # Activity of each repl script that moved to the background, by script number.
    repl_scripts: OrderedDict[int, tuple[str, str]] = field(default_factory=OrderedDict)
    # Wall-clock bookkeeping for the split of the time between usage updates.
    created_mono: float = field(default_factory=time.monotonic)
    last_usage_mono: float | None = None
    tool_wait_s: float = 0.0
    tool_seen: bool = False
    last_split: dict[str, int] | None = None
    # Sorted, disjoint, non-touching [start, end] intervals of already-counted tool time.
    counted_intervals: list[tuple[float, float]] = field(default_factory=list)


_sessions: OrderedDict[str, _SessionState] = OrderedDict()


def reset_state() -> None:
    """Clear bounded in-memory session state (for tests)."""
    _sessions.clear()


def _normalize_labels(labels: Mapping[str, str] | None) -> dict[str, str]:
    src = labels or {}
    return {
        "omnigent.role": str(src.get("omnigent.role") or "other"),
        "omnigent.harness": str(src.get("omnigent.harness") or "unknown"),
        "omnigent.repo": str(src.get("omnigent.repo") or ""),
        "omnigent.project": str(src.get("omnigent.project") or ""),
        "omnigent.user": str(src.get("omnigent.user") or "unknown"),
    }


def _normalize_span_attrs(span_attrs: Mapping[str, str] | None) -> dict[str, str]:
    if not span_attrs:
        return {}
    out: dict[str, str] = {}
    for key in _SPAN_ATTR_KEYS:
        val = span_attrs.get(key)
        if val:
            out[key] = str(val)
    return out


def _emit_tool_call_span(
    session_id: str,
    *,
    tool_name: str,
    call_id: str | None,
    activity: str,
    subactivity: str,
    start_ns: int,
    end_ns: int,
    duration_s: float,
    exclusive_s: float,
    timed: bool,
    is_error: bool,
    labels: Mapping[str, str],
    span_attrs: Mapping[str, str] | None,
    output_bytes: int = 0,
    mcp_attrs: Mapping[str, str] | None = None,
) -> None:
    """Emit one ``omnigent.activity.tool_call`` OTel span with bounded tool metadata."""
    if not telemetry.telemetry_enabled():
        return
    attrs: dict[str, Any] = {
        **labels,
        "omnigent.session.id": session_id,
        "omnigent.tool.name": tool_name,
        "omnigent.activity": activity,
        "omnigent.subactivity": subactivity,
        "omnigent.tool.duration_s": float(duration_s),
        "omnigent.tool.exclusive_s": float(exclusive_s),
        "omnigent.tool.timed": bool(timed),
        "omnigent.tool.is_error": bool(is_error),
        "omnigent.tool.output_bytes": int(output_bytes),
        **(mcp_attrs or {}),
    }
    if span_attrs:
        for key in _SPAN_ATTR_KEYS:
            val = span_attrs.get(key)
            if val:
                attrs[key] = val
    if call_id:
        attrs["omnigent.tool.call_id"] = call_id
    tracer = otel_trace.get_tracer(_OTEL_TRACER_NAME)
    with telemetry.session_scope(session_id):
        span = tracer.start_span(
            TOOL_CALL_SPAN_NAME,
            start_time=start_ns,
            attributes=attrs,
        )
        span.set_status(Status(StatusCode.ERROR if is_error else StatusCode.OK))
        span.end(end_time=end_ns)


def _emit_untimed_tool_call_span(
    session_id: str,
    *,
    tool_name: str,
    call_id: str | None,
    activity: str,
    subactivity: str,
    start_ns: int,
    labels: Mapping[str, str],
    span_attrs: Mapping[str, str] | None,
    mcp_attrs: Mapping[str, str] | None = None,
) -> None:
    """Emit one zero-duration untimed ``omnigent.activity.tool_call`` span."""
    _emit_tool_call_span(
        session_id,
        tool_name=tool_name,
        call_id=call_id,
        activity=activity,
        subactivity=subactivity,
        start_ns=start_ns,
        end_ns=start_ns,
        duration_s=0.0,
        exclusive_s=0.0,
        timed=False,
        is_error=False,
        labels=labels,
        span_attrs=span_attrs,
        mcp_attrs=mcp_attrs,
    )


def _get_or_create_session(session_id: str) -> _SessionState:
    state = _sessions.get(session_id)
    if state is not None:
        _sessions.move_to_end(session_id)
        return state
    state = _SessionState()
    _sessions[session_id] = state
    while len(_sessions) > _MAX_TRACKED_SESSIONS:
        evicted_sid, evicted_state = _sessions.popitem(last=False)
        # Fail closed: only emit untimed spans for sessions with verified non-excluded context.
        if evicted_state.labels is not None and not evicted_state.excluded:
            for evicted_call_id, entry in evicted_state.inflight.items():
                if entry.restored:
                    continue
                _emit_untimed_tool_call_span(
                    evicted_sid,
                    tool_name=entry.tool_name,
                    call_id=evicted_call_id,
                    activity=entry.activity,
                    subactivity=entry.subactivity,
                    start_ns=entry.start_ns,
                    labels=evicted_state.labels,
                    span_attrs=evicted_state.span_attrs,
                    mcp_attrs=entry.mcp_attrs,
                )
    return state


def knows_session(session_id: str) -> bool:
    """Return True when the session's labels/exclusion have already been cached."""
    state = _sessions.get(session_id)
    return state is not None and state.labels is not None


def set_session_context(
    session_id: str,
    *,
    labels: Mapping[str, str] | None = None,
    span_attrs: Mapping[str, str] | None = None,
    excluded: bool = False,
) -> None:
    """Cache low-cardinality labels, span metadata, and exclusion status for *session_id*."""
    if not telemetry.telemetry_enabled():
        return
    state = _get_or_create_session(session_id)
    state.labels = _normalize_labels(labels)
    state.span_attrs = _normalize_span_attrs(span_attrs)
    state.excluded = excluded
    if excluded:
        state.inflight.clear()
        state.pending_weights.clear()
        state.counted_intervals.clear()


def invalidate_session_context(session_id: str, *, excluded: bool | None = None) -> None:
    """Invalidate cached session labels/exclusion so the next observation refreshes them."""
    state = _sessions.get(session_id)
    if state is None:
        return
    state.labels = None
    state.span_attrs = None
    if excluded is not None:
        state.excluded = excluded
        if excluded:
            state.inflight.clear()
            state.pending_weights.clear()
            state.counted_intervals.clear()


@lru_cache(maxsize=1)
def _instruments() -> tuple[Any, Any, Any]:
    """Create process-wide activity counters on first use."""
    meter = otel_metrics.get_meter(_OTEL_METER_NAME)
    return (
        meter.create_counter(
            CALLS_METRIC_NAME,
            unit="{call}",
            description="Classified tool calls, by activity and subactivity.",
        ),
        meter.create_counter(
            SECONDS_METRIC_NAME,
            unit="s",
            description="Measured tool execution seconds, by activity and subactivity.",
        ),
        meter.create_counter(
            COST_METRIC_NAME,
            unit="USD",
            description="Priced LLM spend attributed to session activities.",
        ),
    )


def _split_pipeline_stages(cmd_line: str) -> list[str]:
    """Split a shell statement on unquoted single ``|`` pipe operators."""
    stages: list[str] = []
    buf: list[str] = []
    sq = dq = False
    i = 0
    n = len(cmd_line)
    while i < n:
        ch = cmd_line[i]
        if ch == "\\" and not sq and i + 1 < n:
            buf.append(ch)
            buf.append(cmd_line[i + 1])
            i += 2
            continue
        if ch == "'" and not dq:
            sq = not sq
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not sq:
            dq = not dq
            buf.append(ch)
            i += 1
            continue
        if ch == "|" and not sq and not dq:
            if i + 1 < n and cmd_line[i + 1] == "|":
                buf.append("||")
                i += 2
                continue
            stage = "".join(buf).strip()
            if stage:
                stages.append(stage)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        stages.append(tail)
    return stages


def _split_shell_statements(cmd: str) -> list[str]:
    def _strip_line_comment(text: str, sq: bool, dq: bool) -> tuple[str, bool, bool]:
        out_chars: list[str] = []
        i = 0
        n = len(text)
        while i < n:
            ch = text[i]
            if ch == "\\" and not sq and i + 1 < n:
                out_chars.append(ch)
                out_chars.append(text[i + 1])
                i += 2
                continue
            if ch == "'" and not dq:
                sq = not sq
                out_chars.append(ch)
                i += 1
                continue
            if ch == '"' and not sq:
                dq = not dq
                out_chars.append(ch)
                i += 1
                continue
            if (
                ch == "#"
                and not sq
                and not dq
                and (i == 0 or text[i - 1].isspace() or text[i - 1] in ";&|()")
            ):
                break
            out_chars.append(ch)
            i += 1
        return "".join(out_chars), sq, dq

    logical_lines: list[str] = []
    acc_line = ""
    in_sq = False
    in_dq = False
    for raw_line in cmd.splitlines():
        cleaned, in_sq, in_dq = _strip_line_comment(raw_line, in_sq, in_dq)
        if acc_line:
            acc_line = acc_line + "\n" + cleaned
        else:
            if not cleaned.strip():
                continue
            acc_line = cleaned
        stripped_r = cleaned.rstrip()
        cont = (
            not in_sq
            and not in_dq
            and stripped_r.endswith("\\")
            and ((len(stripped_r) - len(stripped_r.rstrip("\\"))) % 2 == 1)
        )
        if in_sq or in_dq or cont:
            if cont:
                acc_line = acc_line.rstrip()[:-1] + " "
            continue
        logical_lines.append(acc_line)
        acc_line = ""
    if acc_line:
        logical_lines.append(acc_line)

    out: list[str] = []
    for line in logical_lines:
        buf: list[str] = []
        sq = dq = False
        i = 0
        n = len(line)
        while i < n:
            ch = line[i]
            if ch == "\\" and not sq and i + 1 < n:
                buf.append(ch)
                buf.append(line[i + 1])
                i += 2
                continue
            if ch == "'" and not dq:
                sq = not sq
                buf.append(ch)
                i += 1
                continue
            if ch == '"' and not sq:
                dq = not dq
                buf.append(ch)
                i += 1
                continue
            if not sq and not dq:
                if ch == ";":
                    st = "".join(buf).strip()
                    if st:
                        out.append(st)
                    buf = []
                    i += 1
                    continue
                if line[i : i + 2] in ("&&", "||"):
                    st = "".join(buf).strip()
                    if st:
                        out.append(st)
                    buf = []
                    i += 2
                    continue
            buf.append(ch)
            i += 1
        tail = "".join(buf).strip()
        if tail:
            out.append(tail)
    return out


def _coding_sub_for_path(path: str | None) -> tuple[str, str]:
    p = (path or "").lower()
    if any(
        marker in p
        for marker in (
            "/tmp/loop/",
            "tmp/loop/",
            ".brief",
            "journal.md",
            "scratchpad",
        )
    ):
        return ("loop_overhead", "orchestration")
    if p.endswith(".ipynb"):
        return ("coding", "notebook")
    if p.endswith((".md", ".mdx", ".rst", ".txt")) or "/docs/" in p or "changelog" in p:
        return ("coding", "docs")
    return ("coding", "edit")


def _classify_task_runner(task: str) -> tuple[str, str]:
    t = task.lower()
    if "android" in t and ("e2e" in t or "emulator" in t):
        return ("e2e", "android_emulator")
    if any(k in t for k in ("e2e", "accept", "browser")):
        return ("e2e", "e2e")
    if "smoke" in t:
        return ("testing", "smoke")
    if any(k in t for k in ("test", "pytest", "spec", "unit", "vitest")):
        return ("testing", "unit")
    if "mutat" in t:
        return ("verifying", "mutation")
    if any(k in t for k in ("fmt", "format", "prettier")):
        return ("linting", "format")
    if any(k in t for k in ("lint", "ruff", "style", "clippy")):
        return ("linting", "lint")
    if any(k in t for k in ("type", "mypy", "pyrefly", "tsc", "pyright")):
        return ("building", "typecheck")
    if any(k in t for k in ("install", "sync", "deps", "setup", "bootstrap")):
        return ("building", "deps")
    if any(k in t for k in ("build", "compile", "bundle", "vendor", "gen", "check", "ci", "gate")):
        return ("building", "compile")
    return ("other", "unknown")


def _classify_script_name(path: str) -> tuple[str, str] | None:
    """Classify a shell script by its file name, run through a shell or directly."""
    name = Path(path).name.lower()
    if "android" in name and ("e2e" in name or "emulator" in name):
        return ("e2e", "android_emulator")
    if "accept" in name or "e2e" in name:
        return ("e2e", "acceptance")
    if "smoke" in name:
        return ("testing", "smoke")
    if "test" in name:
        return ("testing", "unit")
    if "gate" in name or "check" in name:
        return ("verifying", "gate")
    return None


def _classify_known_script(base: str, rest: list[str]) -> tuple[str, str] | None:
    if base == "omnigent_agent.py":
        if any(tok in ("wait", "wait-for") for tok in rest):
            return ("waiting", "sync_poll")
        return ("loop_overhead", "orchestration")
    if base == "mutate.py":
        return ("verifying", "mutation")
    if base in ("gatekeeper.py", "approvals.py"):
        if any(tok in ("check", "status", "verify", "gate-record", "local-ci") for tok in rest):
            return ("verifying", "gate")
        if ("record", "checks") in pairwise(rest):
            return ("verifying", "gate")
        if "affected-tests" in rest:
            return ("testing", "unit")
        return ("loop_overhead", "tracker")
    if base in ("browse.py", "acceptance.py"):
        return ("e2e", "acceptance" if base == "acceptance.py" else "browser")
    if base in ("run-android-emulator-e2e.sh", "affected_android_e2e.py"):
        return ("e2e", "android_emulator")
    if base in ("board.py", "labels.py", "rulesets.py", "verifier_metrics.py", "loop_metrics.py"):
        return ("loop_overhead", "tracker")
    if base in ("events.py", "loop.py", "job.py"):
        return ("loop_overhead", "orchestration")
    if base in ("cloud_verifier.py", "one_shot.py"):
        return ("verifying", "evidence")
    return None


def _is_test_probe_leaf(cmd: str, stmt_low: str) -> bool:
    if cmd not in _POLL_PROBES:
        return False
    if cmd in ("pgrep", "ps", "grep") and any(k in stmt_low for k in _TEST_PROC_MARKERS):
        return True
    return bool(_TEST_LOG_RE.search(stmt_low))


def _classify_shell_stmt_items(
    stmt: str,
    role: str,
    *,
    _depth: int = 0,
    _vars: Mapping[str, str] | None = None,
) -> list[tuple[str, str, bool]]:
    """Return ``[(activity, subactivity, is_test_probe), ...]`` for one shell statement."""
    items: list[tuple[str, str, bool]] = []
    for stage in _split_pipeline_stages(stmt):
        items.extend(_classify_pipeline_stage_items(stage, role, _depth=_depth, _vars=_vars))
    return items


def _classify_pipeline_stage_items(
    stage: str,
    role: str,
    *,
    _depth: int = 0,
    _vars: Mapping[str, str] | None = None,
) -> list[tuple[str, str, bool]]:
    """Classify one unpiped shell command stage."""
    s = stage.strip()
    if not s:
        return []
    s = re.sub(r"^(?:then|else|do|!|\(|\{)\s+", "", s)
    stage_vars: dict[str, str] = dict(_vars) if _vars else {}
    while True:
        m = _PREFIX_ASSIGN_RE.match(s)
        if not m:
            break
        s = m.group(3).strip()
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", s):
        return []

    s = _expand_shell_vars(s, stage_vars)
    try:
        tokens = shlex.split(s)
    except ValueError:
        tokens = s.split()
    if not tokens:
        return []

    idx = 0
    while idx < len(tokens):
        if _VAR_TOKEN_RE.fullmatch(tokens[idx]) and idx + 1 < len(tokens):
            idx += 1
            continue
        t = Path(tokens[idx]).name
        if t == "env":
            idx += 1
            while idx < len(tokens):
                if tokens[idx] in ("-u", "-C", "-S") and idx + 1 < len(tokens):
                    idx += 2
                elif tokens[idx].startswith("-") or "=" in tokens[idx]:
                    idx += 1
                else:
                    break
            continue
        if t in ("command", "time", "nohup"):
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                if tokens[idx] == "--":
                    idx += 1
                    break
                idx += 1
            continue
        if t == "nice":
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                if tokens[idx] == "--":
                    idx += 1
                    break
                if tokens[idx] in ("-n", "--adjustment") and idx + 1 < len(tokens):
                    idx += 2
                else:
                    idx += 1
            continue
        if t == "caffeinate":
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                tok = tokens[idx]
                if tok == "--":
                    idx += 1
                    break
                if (
                    not tok.startswith("--")
                    and len(tok) >= 2
                    and tok[-1] in ("t", "w")
                    and idx + 1 < len(tokens)
                ):
                    idx += 2
                else:
                    idx += 1
            continue
        if t == "taskpolicy":
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                if tokens[idx] == "--":
                    idx += 1
                    break
                if tokens[idx] in ("-c", "-g", "-p", "-t", "-l", "-d", "-m") and idx + 1 < len(
                    tokens
                ):
                    idx += 2
                else:
                    idx += 1
            continue
        if t == "sudo":
            idx += 1
            while idx < len(tokens):
                if tokens[idx] in (
                    "-u",
                    "-g",
                    "-C",
                    "-h",
                    "-p",
                    "-r",
                    "-t",
                    "-U",
                ) and idx + 1 < len(tokens):
                    idx += 2
                elif tokens[idx].startswith("-") or "=" in tokens[idx]:
                    idx += 1
                else:
                    break
            continue
        if t == "timeout":
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                if tokens[idx] in ("-k", "--kill-after", "-s", "--signal") and idx + 1 < len(
                    tokens
                ):
                    idx += 2
                else:
                    idx += 1
            if idx < len(tokens):
                idx += 1
            continue
        if t == "mise" and idx + 1 < len(tokens):
            sub = tokens[idx + 1]
            if sub in ("run", "r"):
                ti = idx + 2
                while ti < len(tokens) and tokens[ti].startswith("-"):
                    ti += 1
                act, subact = _classify_task_runner(tokens[ti] if ti < len(tokens) else "run")
                return [(act, subact, False)]
            if sub in ("x", "exec"):
                if "--" in tokens[idx + 2 :]:
                    idx = tokens.index("--", idx + 2) + 1
                else:
                    idx += 2
                    while idx < len(tokens) and tokens[idx].startswith("-"):
                        idx += 1
                continue
            if sub in ("use", "trust", "prune"):
                return [("loop_overhead", "env", False)]
            if sub in ("install", "upgrade", "sync"):
                return [("building", "deps", False)]
            return [("research", "inspect", False)]
        if t == "uv" and idx + 1 < len(tokens):
            sub = tokens[idx + 1]
            if sub == "run":
                idx += 2
                while idx < len(tokens) and tokens[idx].startswith("-"):
                    if tokens[idx] in (
                        "--with",
                        "-p",
                        "--python",
                        "--directory",
                        "--project",
                        "--group",
                        "--extra",
                    ) and idx + 1 < len(tokens):
                        idx += 2
                    else:
                        idx += 1
                continue
            if sub == "venv":
                return [("loop_overhead", "env", False)]
            if sub in ("sync", "pip", "add", "lock", "tool"):
                return [("building", "deps", False)]
        if t in ("npx", "bunx"):
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                idx += 1
            continue
        if t == "pnpm" and idx + 1 < len(tokens):
            sub = tokens[idx + 1]
            if sub in ("exec", "dlx"):
                idx += 2
                continue
            if sub == "run" and idx + 2 < len(tokens):
                act, subact = _classify_task_runner(tokens[idx + 2])
                return [(act, subact, False)]
            if sub in ("install", "add", "remove", "up", "update"):
                return [("building", "deps", False)]
            act, subact = _classify_task_runner(sub)
            return [(act, subact, False)]
        if t == "just" and idx + 1 < len(tokens):
            act, subact = _classify_task_runner(tokens[idx + 1])
            return [(act, subact, False)]
        break

    if idx >= len(tokens):
        return []
    raw_cmd = tokens[idx]
    cmd = Path(raw_cmd).name
    rest = tokens[idx + 1 :]
    low = s.lower()

    if cmd in _BOILERPLATE_CMDS:
        return []

    if cmd in ("bash", "sh", "zsh"):
        if "-n" in rest:
            return [("linting", "lint", False)]
        ci = next((i for i, tok in enumerate(rest) if tok in ("-c", "-lc", "-cl")), None)
        if ci is not None and ci + 1 < len(rest) and _depth < 4:
            sub_items = _collect_shell_items(rest[ci + 1], role, _depth=_depth + 1)
            if sub_items:
                return sub_items
        if rest:
            script = _classify_script_name(rest[0])
            if script is not None:
                return [(script[0], script[1], False)]
        return [("research", "read", False)]

    if cmd == "ssh":
        si = 0
        while si < len(rest):
            tok = rest[si]
            if tok == "--":
                si += 1
                break
            if tok in _SSH_VAL_OPTS and si + 1 < len(rest):
                si += 2
            elif tok.startswith("-"):
                si += 1
            else:
                break
        if si + 1 < len(rest) and _depth < 4:
            sub_items = _collect_shell_items(" ".join(rest[si + 1 :]), role, _depth=_depth + 1)
            if sub_items:
                return sub_items
        return [("research", "read", False)]

    def _classify_ddash_tail(args_after_cmd: list[str]) -> list[tuple[str, str, bool]]:
        if "--" not in args_after_cmd or _depth >= 4:
            return []
        tail = args_after_cmd[args_after_cmd.index("--") + 1 :]
        if not tail:
            return []
        return _collect_shell_items(shlex.join(tail), role, _depth=_depth + 1)

    known = _classify_known_script(cmd, rest)
    if known is not None:
        if cmd == "job.py":
            tail_items = _classify_ddash_tail(rest)
            if any(it[0] != "other" for it in tail_items):
                return tail_items
        return [(known[0], known[1], False)]

    if cmd == "sleep":
        return [("waiting", "sync_poll", False)]

    if cmd in ("python", "python3"):
        for ti, tok in enumerate(rest):
            base = Path(tok).name
            known_py = _classify_known_script(base, rest)
            if known_py is not None:
                if base == "job.py":
                    tail_items = _classify_ddash_tail(rest[ti + 1 :])
                    if any(it[0] != "other" for it in tail_items):
                        return tail_items
                return [(known_py[0], known_py[1], False)]
            if "/acceptance/" in tok:
                return [("e2e", "acceptance", False)]
        if "-m" in rest:
            mi = rest.index("-m")
            if mi + 1 < len(rest):
                mod = rest[mi + 1]
                if "pytest" in mod or "unittest" in mod:
                    return [("testing", "unit", False)]
                if mod in ("ruff", "black", "isort", "flake8"):
                    return [("linting", "lint", False)]
                if mod in ("mypy", "pyrefly", "pyright"):
                    return [("building", "typecheck", False)]
                if mod in ("py_compile", "compileall"):
                    return [("building", "compile", False)]
                if mod in ("pip", "venv", "build"):
                    return [("building", "deps", False)]
        return [("research", "read", False)]

    if cmd in ("pytest", "py.test", "vitest", "jest", "mocha", "xcodebuild", "swift") or (
        cmd == "go" and rest and rest[0] == "test"
    ):
        if cmd == "swift" and rest and rest[0] == "build":
            return [("building", "compile", False)]
        if cmd == "xcodebuild" and "test" not in low:
            return [("building", "compile", False)]
        if "android_e2e" in low or ("android" in low and "emulator" in low):
            return [("e2e", "android_emulator", False)]
        if any(k in low for k in ("e2e", "acceptance", "uitest")):
            return [("e2e", "e2e", False)]
        if "smoke" in low:
            return [("testing", "smoke", False)]
        return [("testing", "unit", False)]
    if cmd in ("gradlew", "gradle"):
        if "androidtest" in low:
            return [("e2e", "android_emulator", False)]
        if "test" in low:
            return [("testing", "unit", False)]
        if "ktlintformat" in low:
            return [("linting", "format", False)]
        if "lint" in low:
            return [("linting", "lint", False)]
        return [("building", "compile", False)]
    if cmd in ("adb", "emulator"):
        return [("e2e", "android_emulator", False)]
    if cmd in ("playwright", "cypress"):
        return [("e2e", "browser", False)]
    if cmd == "cargo" and rest:
        sub = rest[0]
        if sub == "test":
            return [("testing", "unit", False)]
        if sub in ("build", "check", "rustc"):
            return [("building", "compile", False)]
        if sub == "fmt":
            return [("linting", "format", False)]
        if sub == "clippy":
            return [("linting", "lint", False)]
        if sub in ("fetch", "update", "add"):
            return [("building", "deps", False)]
    if cmd in ("prettier", "black", "shfmt"):
        return [("linting", "format", False)]
    if cmd in (
        "ruff",
        "eslint",
        "oxlint",
        "biome",
        "shellcheck",
        "pre-commit",
        "yamllint",
        "hadolint",
    ):
        if cmd == "ruff" and rest and rest[0] == "format":
            return [("linting", "format", False)]
        return [("linting", "lint", False)]
    if cmd in ("pyrefly", "mypy", "pyright", "tsc", "basedpyright", "ty"):
        return [("building", "typecheck", False)]
    if cmd in ("make", "cmake", "ninja", "bazel", "buf", "podman", "helm", "terraform"):
        return [("building", "compile", False)]
    if cmd in ("pip", "pip3", "npm", "yarn", "bun", "brew", "apt", "apt-get", "apm"):
        if cmd in ("bun", "npm") and rest and rest[0] == "test":
            return [("testing", "unit", False)]
        if cmd == "npm" and len(rest) >= 2 and rest[0] == "run":
            act, subact = _classify_task_runner(rest[1])
            return [(act, subact, False)]
        return [("building", "deps", False)]
    if cmd == "git":
        gi = 0
        while gi < len(rest):
            if rest[gi] in ("-C", "-c", "--git-dir", "--work-tree") and gi + 1 < len(rest):
                gi += 2
            elif rest[gi].startswith("-"):
                gi += 1
            else:
                break
        gsub = rest[gi] if gi < len(rest) else ""
        if gsub == "diff" and role == "verifier":
            return [("verifying", "review", False)]
        if gsub in ("log", "diff", "show", "blame", "grep", "rev-parse", "ls-files", "merge-base"):
            return [("research", "inspect", False)]
        return [("loop_overhead", "git", False)]
    if cmd == "gh":
        if (
            len(rest) >= 2
            and rest[0] == "pr"
            and rest[1] in ("diff", "view")
            and role == "verifier"
        ):
            return [("verifying", "review", False)]
        return [("loop_overhead", "forge", False)]
    if cmd in ("rg", "grep", "egrep", "fgrep", "ag", "find", "fd"):
        return [("research", "search", _is_test_probe_leaf(cmd, low))]
    if cmd in ("cat", "head", "tail", "less", "wc", "ls", "stat", "jq", "awk", "ps", "pgrep"):
        if cmd == "pgrep" and any(k in low for k in _TEST_PROC_MARKERS):
            return [("testing", "detached_poll", True)]
        return [("research", "read", _is_test_probe_leaf(cmd, low))]
    if cmd in ("sed", "perl", "patch", "tee"):
        if cmd == "sed" and not any(f.startswith("-i") for f in rest):
            return [("research", "read", False)]
        return [("coding", "edit", False)]
    if cmd in ("cp", "mv", "rm", "ln"):
        return [("loop_overhead", "env", False)]
    if cmd in ("curl", "wget", "http"):
        if "api.github.com" in low:
            return [("loop_overhead", "forge", False)]
        if any(k in low for k in ("localhost", "127.0.0.1", ":6767", ":8000")):
            return [("testing", "smoke", False)]
        return [("research", "web", False)]
    if "/" in raw_cmd or cmd.endswith(".sh"):
        script = _classify_script_name(raw_cmd)
        if script is not None:
            return [(script[0], script[1], False)]
    tail_items = _classify_ddash_tail(rest)
    if tail_items:
        return tail_items
    return [("other", "unknown", False)]


def _collect_shell_items(
    cmd_str: str,
    role: str,
    *,
    _depth: int = 0,
    _vars: Mapping[str, str] | None = None,
) -> list[tuple[str, str, bool]]:
    entries: list[list[tuple[str, str, bool]]] = []
    env_vars: dict[str, str] = dict(_vars) if _vars else {}
    for st in _split_shell_statements(cmd_str):
        stripped = st.strip()
        assigns = _parse_pure_assignments(stripped)
        if assigns is not None:
            for name, lit in assigns:
                if lit is None:
                    env_vars.pop(name, None)
                else:
                    env_vars[name] = lit
            continue
        unset_m = re.match(r"^unset\s+(.*)$", stripped)
        if unset_m is not None:
            for tok in unset_m.group(1).split():
                env_vars.pop(tok, None)
            continue
        items = _classify_shell_stmt_items(st, role, _depth=_depth, _vars=env_vars)
        if items:
            entries.append(items)

    def _is_probe_entry(entry: list[tuple[str, str, bool]]) -> bool:
        return any(it[2] for it in entry) and all(
            it[2] or it[0] in ("research", "other") for it in entry
        )

    out: list[tuple[str, str, bool]] = []
    i = 0
    n = len(entries)
    while i < n:
        items = entries[i]
        is_sleep = len(items) == 1 and items[0][0] == "waiting" and items[0][1] == "sync_poll"
        if is_sleep and i + 1 < n and _is_probe_entry(entries[i + 1]):
            out.append(("testing", "detached_poll", False))
            j = i + 1
            while j < n and _is_probe_entry(entries[j]):
                j += 1
            i = j
            continue
        out.extend(items)
        i += 1
    return out


def _pick_dominant(items: list[tuple[str, str]]) -> tuple[str, str]:
    if not items:
        return ("research", "read")
    counts: dict[tuple[str, str], int] = {}
    for pair in items:
        counts[pair] = counts.get(pair, 0) + 1
    return max(
        counts.items(),
        key=lambda kv: (_DOMINANCE_WEIGHTS.get(kv[0][0], 0.0), kv[1], kv[0]),
    )[0]


def _parse_arguments(arguments: Any) -> tuple[dict[str, Any], str]:
    if isinstance(arguments, Mapping):
        return (dict(arguments), "")
    if not isinstance(arguments, str) or not arguments:
        return ({}, "")
    try:
        parsed = json.loads(arguments)
        if isinstance(parsed, dict):
            return (parsed, arguments)
    except ValueError:
        pass
    return ({}, arguments)


def _mcp_name(value: Any) -> str:
    """Return a bounded printable MCP server or tool name, or ``""`` when unusable."""
    if not isinstance(value, str):
        return ""
    name = value.strip()[:_MAX_MCP_NAME_CHARS]
    return name if name.isprintable() else ""


def _mcp_span_attrs(tool_name: str, arguments: Any) -> dict[str, str]:
    """
    Name the inner MCP server and tool of a lazy-loading wrapper call.

    Only the two name arguments are read, so the call's payload never reaches a span.
    A tool other than ``call_mcp_tool`` counts as a wrapper only when it carries both.

    :param tool_name: The called tool, e.g. ``"call_mcp_tool"``.
    :param arguments: The call's arguments, as a mapping or a JSON object string.
    :returns: Span attributes, empty when there is nothing to attribute.
    """
    args, _ = _parse_arguments(arguments)
    server = _mcp_name(args.get("ServerName")) or _mcp_name(args.get("server_name"))
    tool = _mcp_name(args.get("ToolName")) or _mcp_name(args.get("tool_name"))
    if tool_name != "call_mcp_tool" and not (server and tool):
        return {}
    attrs: dict[str, str] = {}
    if server:
        attrs["omnigent.tool.mcp_server"] = server
    if tool:
        attrs["omnigent.tool.mcp_tool"] = tool
    if server and tool:
        attrs["omnigent.tool.input_preview"] = f"{server}/{tool}"
    return attrs


def _is_repl(tool: str) -> bool:
    return tool == "repl" or tool.endswith("__repl")


def _repl_wait_number(arguments: Any) -> int | None:
    """Return the script number of a ``repl`` call that only waits, else ``None``."""
    args, _ = _parse_arguments(arguments)
    if args.get("code") or args.get("script") or args.get("input"):
        return None
    number = args.get("wait")
    if isinstance(number, str) and number.isdecimal():
        return int(number)
    if isinstance(number, int) and not isinstance(number, bool):
        return number
    return None


def _background_script_number(output: Any) -> int | None:
    """Return the script number a background receipt in a ``repl`` result names."""
    if output is None:
        return None
    text = output if isinstance(output, str) else json.dumps(output, default=str)
    match = _BACKGROUND_RECEIPT.search(text)
    return int(match.group(1)) if match else None


def _classify_repl(arguments: Any, role: str) -> tuple[str, str]:
    args, raw = _parse_arguments(arguments)
    code = str(args.get("code") or args.get("script") or args.get("input") or "")
    if not code and raw:
        m = re.search(r'"(?:code|script|input)"\s*:\s*"(.*)$', raw, re.DOTALL)
        if m:
            code = m.group(1).replace("\\n", "\n").replace('\\"', '"')
    if not code:
        if _repl_wait_number(arguments) is not None:
            return ("waiting", "sync_poll")
        return ("other", "unknown")
    code_low = code.lower()
    items: list[tuple[str, str]] = []
    if "sleep(" in code_low and any(k in code_low for k in (*_TEST_PROC_MARKERS, ".log")):
        items.append(("testing", "detached_poll"))
    elif "sleep(" in code_low:
        items.append(("waiting", "sync_poll"))
    for m in re.finditer(r"(?:\$|sh\s*\()\s*`((?:\\.|[^`\\])*)`", code, re.DOTALL):
        for act, sub, _ in _collect_shell_items(m.group(1), role):
            items.append((act, sub))
    for m in re.finditer(r"sh\s*\(\s*(['\"])((?:\\.|(?!\1).)*)\1", code, re.DOTALL):
        for act, sub, _ in _collect_shell_items(m.group(2), role):
            items.append((act, sub))
    if re.search(r"\b(?:write|edit|writeFileSync|writeFile)\s*\(", code):
        items.append(("coding", "edit"))
    if re.search(r"\b(?:readFileSync|readFile|readdirSync|statSync|file)\s*\(", code):
        items.append(("research", "read"))
    if re.search(r"\b(?:glob|grep)\s*\(", code):
        items.append(("research", "search"))
    if re.search(r"browser_", code):
        items.append(("e2e", "browser"))
    if re.search(r"sys_session_|sys_ask_user|sys_read_answer|sys_scheduled_task", code):
        items.append(("loop_overhead", "orchestration"))
    stripped_js, shell_templates, sh_calls = _scan_js_repl(code)
    sh_helpers = _local_sh_helpers(code, stripped_js)
    written_paths = _extract_written_paths(code)
    has_dynamic_source = any(
        _is_dynamic_shell_template(body, ignored_params=_enclosing_helper_params(pos, sh_helpers))
        or _executes_written_path(body, written_paths)
        for pos, body in shell_templates
    ) or any(
        not _in_helper_header(pos, sh_helpers)
        and not _first_call_arg_is_param(
            stripped_js, pos, _enclosing_helper_params(pos, sh_helpers)
        )
        and (is_dyn or (bool(lit) and _executes_written_path(lit, written_paths)))
        for pos, _kind, lit, is_dyn in sh_calls
    )
    if not has_dynamic_source:
        has_dynamic_source = _has_dynamic_helper_call(code, stripped_js, sh_helpers, written_paths)
    if not has_dynamic_source:
        has_dynamic_source = any(
            not _first_call_arg_is_param(
                stripped_js, m.start(), _enclosing_helper_params(m.start(), sh_helpers)
            )
            for m in _DYNAMIC_REPL_SOURCE_RE.finditer(stripped_js)
        ) or any(
            stripped_js[m.start()] != " "
            and not _first_call_arg_is_param(
                stripped_js, m.start(), _enclosing_helper_params(m.start(), sh_helpers)
            )
            for m in _SPAWN_INTERP_C_RE.finditer(code)
        )
    if has_dynamic_source and not any(act in _REPL_HIGH_SIGNAL_ACTIVITIES for act, _ in items):
        return ("other", "unknown")
    return _pick_dominant(items) if items else ("other", "unknown")


def classify_tool_call(
    name: str,
    arguments: Any,
    *,
    role: str | None = None,
) -> tuple[str, str]:
    """Deterministically classify one tool call into ``(activity, subactivity)``."""
    tool = name or ""
    role_s = (role or "").lower()
    if _is_repl(tool):
        return _classify_repl(arguments, role_s)

    args, _ = _parse_arguments(arguments)
    if tool in _SHELL_TOOLS or tool.endswith(("__bash", "__shell", "__run_command")):
        cmd = str(args.get("command") or args.get("CommandLine") or args.get("cmd") or "")
        if not cmd:
            return ("other", "unknown")
        items = [(act, sub) for act, sub, _ in _collect_shell_items(cmd, role_s)]
        return _pick_dominant(items)

    if tool == "NotebookEdit":
        return ("coding", "notebook")
    if tool in _EDIT_TOOLS:
        path = str(
            args.get("file_path")
            or args.get("Path")
            or args.get("TargetFile")
            or args.get("path")
            or ""
        )
        return _coding_sub_for_path(path)
    if tool in _READ_TOOLS:
        return ("research", "read")
    if tool in _SEARCH_TOOLS:
        return ("research", "search")
    if tool in _WEB_TOOLS:
        return ("research", "web")
    if tool in _WAIT_TOOLS:
        return ("waiting", "sync_poll")
    if tool.startswith("browser_") or "__browser_" in tool:
        return ("e2e", "browser")
    if tool == "call_mcp_tool":
        mcp_tool = str(args.get("ToolName") or args.get("tool_name") or "")
        if mcp_tool.startswith("browser_"):
            return ("e2e", "browser")
        if mcp_tool.startswith("sys_"):
            return ("loop_overhead", "orchestration")
        return ("other", "unknown")
    if tool.startswith(("sys_", "mcp__omnigent__sys_")) or tool in (
        "invoke_subagent",
        "define_subagent",
        "manage_subagents",
        "send_message",
        "update_steps",
        "manage_task",
        "swarm",
        "run_workflow",
    ):
        return ("loop_overhead", "orchestration")
    return ("other", "unknown")


@telemetry_guarded
def observe_tool_call(
    session_id: str,
    name: str,
    arguments: Any,
    call_id: str | None = None,
    *,
    labels: Mapping[str, str] | None = None,
    span_attrs: Mapping[str, str] | None = None,
    excluded: bool | None = None,
    now: float | None = None,
    now_ns: int | None = None,
    stored_at: float | None = None,
) -> tuple[str, str] | None:
    """
    Classify one ``function_call``, emit ``omnigent.activity.calls``, and record start time.

    ``stored_at`` marks a re-delivered call by the epoch second it was first stored. Such a call
    is not counted again: it only restores a missing in-flight entry, started at that time, so a
    result that is still to come is recorded.
    """
    if not telemetry.telemetry_enabled():
        return None
    state = _get_or_create_session(session_id)
    if labels is not None:
        state.labels = _normalize_labels(labels)
    if span_attrs is not None:
        state.span_attrs = _normalize_span_attrs(span_attrs)
    if excluded is not None:
        state.excluded = excluded
    if state.excluded:
        return None

    base = state.labels if state.labels is not None else _normalize_labels(None)
    tool_name = str(name or "")
    act, sub = classify_tool_call(tool_name, arguments, role=base["omnigent.role"])
    if _is_repl(tool_name):
        number = _repl_wait_number(arguments)
        waited = None if number is None else state.repl_scripts.get(number)
        if waited is not None and waited != ("other", "unknown"):
            act, sub = waited
    restored = stored_at is not None
    if restored and (not call_id or call_id in state.inflight):
        return (act, sub)
    if not restored:
        calls, _, _ = _instruments()
        calls.add(1, {**base, "activity": act, "subactivity": sub})

    mcp_attrs = _mcp_span_attrs(tool_name, arguments)
    ts = time.monotonic() if now is None else now
    start_ns = time.time_ns() if now_ns is None else now_ns
    if stored_at is not None:
        stored_ns = min(start_ns, int(stored_at * 1e9))
        ts -= (start_ns - stored_ns) / 1e9
        start_ns = stored_ns
    if call_id:
        state.inflight[call_id] = _InflightCall(
            tool_name=tool_name,
            activity=act,
            subactivity=sub,
            start_mono=ts,
            start_ns=start_ns,
            mcp_attrs=mcp_attrs,
            restored=restored,
        )
        state.inflight.move_to_end(call_id)
        while len(state.inflight) > _MAX_INFLIGHT_PER_SESSION:
            evicted_call_id, evicted = state.inflight.popitem(last=False)
            if evicted.restored:
                continue
            _emit_untimed_tool_call_span(
                session_id,
                tool_name=evicted.tool_name,
                call_id=evicted_call_id,
                activity=evicted.activity,
                subactivity=evicted.subactivity,
                start_ns=evicted.start_ns,
                labels=base,
                span_attrs=state.span_attrs,
                mcp_attrs=evicted.mcp_attrs,
            )
    else:
        _emit_untimed_tool_call_span(
            session_id,
            tool_name=tool_name,
            call_id=None,
            activity=act,
            subactivity=sub,
            start_ns=start_ns,
            labels=base,
            span_attrs=state.span_attrs,
            mcp_attrs=mcp_attrs,
        )

    if restored:
        return (act, sub)
    # Small floor ensures completion-only harnesses still attribute turn cost and spans.
    floor = 0.1 if act == "waiting" else 1.0
    state.pending_weights[(act, sub)] = state.pending_weights.get((act, sub), 0.0) + floor
    state.tool_seen = True
    return (act, sub)


def _valid_timestamp_pair(started_at: Any, completed_at: Any) -> tuple[float, float] | None:
    """Return ``(started_at, completed_at)`` as finite epoch seconds when ordered and valid."""
    if (
        isinstance(started_at, (int, float))
        and not isinstance(started_at, bool)
        and isinstance(completed_at, (int, float))
        and not isinstance(completed_at, bool)
        and math.isfinite(started_at)
        and math.isfinite(completed_at)
        and started_at >= 0.0
        and completed_at >= started_at
    ):
        return (float(started_at), float(completed_at))
    return None


def _claim_exclusive_interval(state: _SessionState, start: float, end: float) -> float:
    """Return uncovered seconds in ``[start, end]`` and merge into ``state.counted_intervals``."""
    if end <= start:
        return 0.0
    covered = 0.0
    for iv_start, iv_end in state.counted_intervals:
        if iv_end <= start:
            continue
        if iv_start >= end:
            break
        overlap_start = start if start > iv_start else iv_start
        overlap_end = end if end < iv_end else iv_end
        if overlap_end > overlap_start:
            covered += overlap_end - overlap_start
    exclusive = max(0.0, (end - start) - covered)

    merged: list[tuple[float, float]] = []
    inserted = False
    new_start, new_end = start, end
    for iv_start, iv_end in state.counted_intervals:
        if iv_end < new_start:
            merged.append((iv_start, iv_end))
        elif iv_start > new_end:
            if not inserted:
                merged.append((new_start, new_end))
                inserted = True
            merged.append((iv_start, iv_end))
        else:
            if iv_start < new_start:
                new_start = iv_start
            if iv_end > new_end:
                new_end = iv_end
    if not inserted:
        merged.append((new_start, new_end))
    if len(merged) > _MAX_COUNTED_INTERVALS_PER_SESSION:
        merged = merged[-_MAX_COUNTED_INTERVALS_PER_SESSION:]
    state.counted_intervals = merged
    return exclusive


@telemetry_guarded
def observe_tool_result(
    session_id: str,
    call_id: str | None,
    *,
    labels: Mapping[str, str] | None = None,
    span_attrs: Mapping[str, str] | None = None,
    excluded: bool | None = None,
    is_error: bool = False,
    now: float | None = None,
    now_ns: int | None = None,
    duration_s: float | None = None,
    started_at: float | None = None,
    completed_at: float | None = None,
    output_bytes: int = 0,
    output: Any = None,
    already_stored: bool = False,
) -> float | None:
    """
    Match a ``function_call_output`` to its start time and emit activity seconds and a span.

    ``started_at`` and ``completed_at`` carry the call's real epoch timestamps when the harness
    provides them; otherwise observed start/finish times are used. Only the part of the call's
    interval not already covered by earlier-recorded calls of the session counts toward
    ``omnigent.activity.seconds``, ``pending_weights``, ``tool_wait_s``, and
    ``omnigent.tool.exclusive_s``, while ``omnigent.tool.duration_s`` keeps the full latency.
    ``output`` is read only for a ``repl`` background receipt and is never stored or emitted.
    ``already_stored`` marks a re-delivered result: it closes its in-flight entry and records
    nothing.
    """
    if not telemetry.telemetry_enabled() or not call_id:
        return None
    state = _sessions.get(session_id)
    if state is None:
        return None
    _sessions.move_to_end(session_id)
    if labels is not None:
        state.labels = _normalize_labels(labels)
    if span_attrs is not None:
        state.span_attrs = _normalize_span_attrs(span_attrs)
    if excluded is not None:
        state.excluded = excluded
    if state.excluded:
        state.inflight.pop(call_id, None)
        return None
    started = state.inflight.pop(call_id, None)
    if started is None:
        return None
    if _is_repl(started.tool_name):
        number = _background_script_number(output)
        if number is not None:
            state.repl_scripts[number] = (started.activity, started.subactivity)
            state.repl_scripts.move_to_end(number)
            while len(state.repl_scripts) > _MAX_INFLIGHT_PER_SESSION:
                state.repl_scripts.popitem(last=False)
    if already_stored:
        return None

    obs_ns = time.time_ns() if now_ns is None else now_ns
    ts_pair = _valid_timestamp_pair(started_at, completed_at)
    if ts_pair is not None:
        call_start, call_end = ts_pair
        elapsed = call_end - call_start
        duration_ns = int(elapsed * 1e9)
        span_end_ns = min(int(call_start * 1e9) + duration_ns, obs_ns)
        span_start_ns = span_end_ns - duration_ns
        interval_start, interval_end = call_start, call_end
    elif (
        duration_s is not None
        and not isinstance(duration_s, bool)
        and math.isfinite(duration_s)
        and duration_s >= 0
    ):
        elapsed = float(duration_s)
        duration_ns = int(elapsed * 1e9)
        span_end_ns = min(started.start_ns + duration_ns, obs_ns)
        span_start_ns = span_end_ns - duration_ns
        if now is None:
            interval_start = span_start_ns / 1e9
            interval_end = span_end_ns / 1e9
        else:
            interval_start = started.start_mono
            interval_end = started.start_mono + elapsed
    else:
        ts = time.monotonic() if now is None else now
        elapsed = max(0.0, ts - started.start_mono)
        duration_ns = int(elapsed * 1e9)
        span_start_ns = started.start_ns
        span_end_ns = started.start_ns + duration_ns
        if now is None and span_end_ns > obs_ns:
            span_end_ns = max(span_start_ns, obs_ns)
        if now is None:
            interval_start = span_start_ns / 1e9
            interval_end = span_end_ns / 1e9
        else:
            interval_start = started.start_mono
            interval_end = started.start_mono + elapsed

    exclusive = _claim_exclusive_interval(state, interval_start, interval_end)
    base = state.labels if state.labels is not None else _normalize_labels(None)
    state.tool_wait_s += exclusive
    state.tool_seen = True
    if exclusive > 0:
        _, seconds, _ = _instruments()
        seconds.add(
            exclusive, {**base, "activity": started.activity, "subactivity": started.subactivity}
        )
        state.pending_weights[(started.activity, started.subactivity)] = (
            state.pending_weights.get((started.activity, started.subactivity), 0.0) + exclusive
        )
    _emit_tool_call_span(
        session_id,
        tool_name=started.tool_name,
        call_id=call_id,
        activity=started.activity,
        subactivity=started.subactivity,
        start_ns=span_start_ns,
        end_ns=span_end_ns,
        duration_s=elapsed,
        exclusive_s=exclusive,
        timed=True,
        is_error=is_error,
        labels=base,
        span_attrs=state.span_attrs,
        output_bytes=output_bytes,
        mcp_attrs=started.mcp_attrs,
    )
    return elapsed


def _stamp_turn_split(state: _SessionState, ts: float) -> None:
    """
    Split the time since the previous usage update into model, external and idle time.

    External wait is the measured tool time that finished in the window (capped at the window).
    The rest is model time, except a gap over ``_IDLE_GAP_S`` with no tool seen or running: the
    session was waiting for its user, so it is idle. Window starts at the session's first sight
    when there is no previous update.
    """
    anchor = state.last_usage_mono if state.last_usage_mono is not None else state.created_mono
    wall = max(0.0, ts - anchor)
    external = min(state.tool_wait_s, wall)
    rest = wall - external
    idle = rest if rest > _IDLE_GAP_S and not state.tool_seen and not state.inflight else 0.0
    state.last_split = {
        "llm_ms": int((rest - idle) * 1000),
        "external_wait_ms": int(external * 1000),
        "idle_ms": int(idle * 1000),
    }
    state.last_usage_mono = ts
    state.tool_wait_s = 0.0
    state.tool_seen = bool(state.inflight)


def take_turn_split(session_id: str) -> dict[str, int] | None:
    """
    Return, once, the wall-clock split :func:`record_usage_cost` computed for the session.

    :param session_id: Session id, e.g. ``"conv_abc"``.
    :returns: ``{"llm_ms", "external_wait_ms", "idle_ms"}`` in non-negative ms, or ``None``.
    """
    state = _sessions.get(session_id)
    if state is None:
        return None
    split, state.last_split = state.last_split, None
    return split


@telemetry_guarded
def record_usage_cost(
    session_id: str,
    cost_usd: float | int | None,
    *,
    labels: Mapping[str, str] | None = None,
    span_attrs: Mapping[str, str] | None = None,
    excluded: bool | None = None,
    now: float | None = None,
) -> tuple[str, str] | None:
    """
    Attribute usage-growth cost across pending session activities and return the leader.

    A tool-less update is the model answering: it is ``reasoning.synthesis``, unless a tool
    is still running, when it keeps the activity of the update before (``last_activity``).
    The wall-clock split since the previous update is left for :func:`take_turn_split`.
    """
    state = _sessions.get(session_id)
    if state is not None:
        _sessions.move_to_end(session_id)
        pending = dict(state.pending_weights)
        state.pending_weights.clear()
    else:
        pending = {}

    if not telemetry.telemetry_enabled():
        return None
    if state is not None:
        if labels is not None:
            state.labels = _normalize_labels(labels)
        if span_attrs is not None:
            state.span_attrs = _normalize_span_attrs(span_attrs)
        if excluded is not None:
            state.excluded = excluded
        if state.excluded:
            return None
    elif excluded:
        return None

    if state is not None:
        _stamp_turn_split(state, time.monotonic() if now is None else now)

    # Prefer active categories over blocking waits when attributing LLM cost and spans.
    active_pending = {k: v for k, v in pending.items() if k[0] != "waiting" and v > 0}
    weights = active_pending or {k: v for k, v in pending.items() if v > 0}
    if not weights:
        if state is not None and state.inflight and state.last_activity is not None:
            return state.last_activity  # mid-tool update: cost stays with the running tool
        weights = {SYNTHESIS_ACTIVITY: 1.0}

    dominant = max(weights.items(), key=lambda kv: (kv[1], kv[0]))[0]
    if state is not None:
        state.last_activity = dominant
    if isinstance(cost_usd, (int, float)) and not isinstance(cost_usd, bool) and cost_usd > 0:
        base = (
            _normalize_labels(labels)
            if labels is not None
            else (
                state.labels
                if state is not None and state.labels is not None
                else _normalize_labels(None)
            )
        )
        total_w = sum(weights.values())
        _, _, cost_counter = _instruments()
        for (act, sub), w in weights.items():
            share = float(cost_usd) * (w / total_w)
            if share > 0:
                cost_counter.add(share, {**base, "activity": act, "subactivity": sub})
    return dominant
