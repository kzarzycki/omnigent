"""Built-in tool: sys_list_models — per-worker model availability.

Registers alongside the sub-agent dispatch surface so an orchestrator
can deterministically learn which models each worker (and it itself)
can run before passing an ``args.model`` to ``sys_session_send``. The
enumeration logic lives in :mod:`omnigent.models.model_catalog`; the runner
dispatches this tool locally (see ``omnigent/runner/tool_dispatch.py``)
and the in-process path runs the same enumerator via :meth:`invoke`.
"""

from __future__ import annotations

import json

# Any: tool schemas are heterogeneous dicts.
from typing import Any

from omnigent.spec.types import AgentSpec
from omnigent.tools.base import Tool, ToolContext


class SysListModelsTool(Tool):
    """
    List the models each sub-agent worker (and the caller) can run.

    Returns a JSON object mapping each declared sub-agent name — plus
    ``"self"`` for the calling agent's own harness — to
    ``{source, verified, models: [{id, family, context_window?}], note}``.
    Lists are resolved from each worker's actual model provider and
    filtered to the model family its harness can run, so every id in a
    worker's list is dispatchable to that worker via
    ``sys_session_send`` ``args.model``.

    :param spec: The calling agent's parsed :class:`AgentSpec`.
    """

    def __init__(self, spec: AgentSpec) -> None:
        """
        Create a list-models tool bound to the calling agent's spec.

        :param spec: The calling agent's spec (sub-agents enumerated
            from ``spec.sub_agents``).
        """
        self._spec = spec

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_list_models"``."""
        return "sys_list_models"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "List the models each sub-agent worker — and this agent "
            "itself, under 'self' — can actually run here, resolved from "
            "each worker's real model provider and filtered to its "
            "harness's model family. Call this BEFORE passing an "
            "unfamiliar 'args.model' to sys_session_send, when the user "
            "asks which models are available, or to preflight a worker "
            "(source 'none' means dispatches to that worker cannot run "
            "in this deployment). Each entry reports {source, verified, "
            "models: [{id, family, context_window?}], note}; pick "
            "'args.model' values verbatim from the target worker's list. "
            "Optionally pass both 'host_id' and 'harness' together to query "
            "a specific owned host's live harness model and reasoning-effort "
            "catalog instead."
        )

    def get_schema(self) -> dict[str, Any]:
        """
        Return the OpenAI-format tool schema.

        :returns: Dict with ``"type": "function"`` and a
            ``"function"`` sub-dict.
        """
        return {
            "type": "function",
            "function": {
                "name": SysListModelsTool.name(),
                "description": SysListModelsTool.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "host_id": {
                            "type": "string",
                            "description": (
                                "Optional owned host ID (from sys_host_list) to query "
                                "that host's live harness model catalog. Must be passed "
                                "together with 'harness'."
                            ),
                        },
                        "harness": {
                            "type": "string",
                            "description": (
                                "Optional harness identifier on the target host (e.g. "
                                "'claude-native', 'codex-native', 'antigravity-native'). "
                                "Must be passed together with 'host_id'."
                            ),
                        },
                    },
                    "required": [],
                    "additionalProperties": False,
                },
            },
        }

    def invoke(self, arguments: str, ctx: ToolContext) -> str:
        """
        Enumerate per-worker model availability (in-process path).

        :param arguments: Optional JSON arguments. Zero-arg calls enumerate
            the calling spec; host-scoped ``(host_id, harness)`` calls require
            runner server dispatch.
        :param ctx: Tool execution context (unused).
        :returns: JSON mapping of worker name (plus ``"self"``) to its
            ``{source, verified, models, note}`` row.
        """
        del ctx
        parsed: dict[str, Any] = {}
        if arguments and arguments.strip():
            try:
                raw = json.loads(arguments)
                if isinstance(raw, dict):
                    parsed = raw
            except ValueError:
                return json.dumps({"error": "invalid_arguments: expected JSON object"})
        host_id = parsed.get("host_id")
        harness = parsed.get("harness")
        if host_id is not None or harness is not None:
            if (
                not isinstance(host_id, str)
                or not host_id.strip()
                or not isinstance(harness, str)
                or not harness.strip()
            ):
                return json.dumps(
                    {
                        "host_id": host_id,
                        "harness": harness,
                        "models": [],
                        "routable_models": [],
                        "error": (
                            "invalid_arguments: host_id and harness must both be non-empty strings"
                        ),
                    }
                )
            return json.dumps(
                {
                    "host_id": host_id.strip(),
                    "harness": harness.strip(),
                    "models": [],
                    "routable_models": [],
                    "error": "sys_list_models with host_id/harness requires server access",
                }
            )
        from omnigent.models.model_catalog import catalog_for_spec

        return json.dumps(catalog_for_spec(self._spec))
