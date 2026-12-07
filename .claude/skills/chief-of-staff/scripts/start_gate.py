#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""The start gate: whether a lead for a repo may start on a host (SKILL.md, "Start gate").

    start_gate.py check --repo <repo> --host <host> [--owner-requested] [--registry <name>] [--role <role>] [--agent <agent>]

Exit 0 allows the start; exit 1 refuses it and prints each reason; exit 2 is a bad values file.
It reads ``hosts.table``, ``hosts.owner_requested_only``, ``hosts.owner_requested_except``, ``hosts.orchestration`` and ``managers``
through ``cos_values``, and refuses:

* a host in ``hosts.owner_requested_only`` when the start is not ``--owner-requested``: such a
  host takes only starts the owner asked for, except for a repo whose
  ``hosts.owner_requested_except`` row lists the host (a standing owner rule, no ask per start);
* on ``hosts.orchestration``, any ``verifier`` role start, and any ``agy`` / ``antigravity``
  start whose role is not ``manager``;
* a host the table does not list for the repo, once the table has any row (except a ``manager``
  start on ``hosts.orchestration``). A repo the table does not list at all is refused too
  (ponytail: the epic leaves "absent repo" open; a table that names some repos is read as the
  whole list). A setup with no table is not restricted here;
* a repo in a manager's ``scope`` without that manager's registry (except a ``manager`` start):
  the lead must be recorded in the registry the manager's supervisor follows, so ``--registry``
  must name it.

The gate does not measure the host: the capacity check (``omnigent_agent.py capacity``) stays the
one place that judges memory and CPU, and a setup with no table gets what it allows today.
Common options: ``--file`` (the values file), ``--home`` (the setup's home folder).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cos_values

MANAGER_ROLES = ("cos", "pm", "manager")


def _role_stem(role: str | None) -> str:
    return Path(str(role)).stem.lower() if role else ""


def _is_manager(role: str | None) -> bool:
    return _role_stem(role) in MANAGER_ROLES


def _is_verifier(role: str | None) -> bool:
    return _role_stem(role) == "verifier"


def _hosts(v) -> list[str]:
    return [v] if isinstance(v, str) else list(v or [])


def _is_agy(agent: str | None) -> bool:
    if not agent:
        return False
    low = agent.lower()
    return low == "agy" or "antigravity" in low


def refusals(
    values: cos_values.Values,
    repo: str,
    host: str,
    owner_requested: bool = False,
    registry: str | None = None,
    role: str | None = None,
    agent: str | None = None,
) -> list[str]:
    """Every reason the start is refused; empty when it is allowed."""
    out: list[str] = []
    standing = _hosts(values.get("hosts.owner_requested_except").get(repo))
    if (
        host in values.get("hosts.owner_requested_only")
        and not owner_requested
        and host not in standing
    ):
        out.append(f"host {host} takes only starts the owner asked for (pass --owner-requested)")
    orch = values.get("hosts.orchestration")
    on_orch = bool(orch and host == orch)
    manager = _is_manager(role)
    if on_orch:
        if _is_verifier(role):
            out.append(f"host {host} is the orchestration host: verifiers never start there")
        elif _is_agy(agent) and not manager:
            out.append(
                f"host {host} is the orchestration host: only a manager role may start an agy session there"
            )
    table = values.get("hosts.table")
    if table and not (on_orch and manager):
        allowed = _hosts(table.get(repo))
        if repo not in table:
            out.append(f"repo {repo} is not in hosts.table")
        elif host not in allowed:
            out.append(f"host {host} is not allowed for {repo} (hosts.table: {', '.join(allowed)})")
    if not manager:
        for m in values.get("managers"):
            if repo in m["scope"] and registry != m["registry"]:
                out.append(
                    f"repo {repo} is managed: start it in its manager's registry {m['registry']}"
                    + (f", not {registry}" if registry else " (pass --registry)")
                )
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Refuse a lead start the hosts table does not allow.")
    ap.add_argument("--file", help="the values file")
    ap.add_argument("--home", help="the setup's home folder")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="exit 0 to allow the start, 1 to refuse it")
    c.add_argument("--repo", required=True)
    c.add_argument("--host", required=True)
    c.add_argument("--owner-requested", action="store_true")
    c.add_argument("--registry", help="the registry the lead will be recorded in")
    c.add_argument("--role", help="session role (e.g. lead, manager, verifier, worker)")
    c.add_argument("--agent", help="agent or harness name (e.g. antigravity-native-ui, agy)")
    a = ap.parse_args(argv)
    try:
        values = cos_values.load(a.file, home=a.home)
    except cos_values.ValuesError as e:
        print(f"start_gate: {e}", file=sys.stderr)
        return 2
    why = refusals(values, a.repo, a.host, a.owner_requested, a.registry, a.role, a.agent)
    for r in why:
        print(f"REFUSED: {r}")
    if not why:
        print(f"ALLOWED: {a.repo} on {a.host}")
    return 1 if why else 0


if __name__ == "__main__":
    sys.exit(main())
