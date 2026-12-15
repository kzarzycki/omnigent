#!/usr/bin/env python3
"""The legacy docs/agents/*.md copies hold the same values as .gatekeeper.yml and .agents/loop.yml.

The pack pinned in apm.yml (before engineering-v0.37.44) reads only the legacy files, the
current pack only the YAML ones, so a value changed in one and not the other would gate CI and
the loop's leads differently. Delete this test with the legacy files when the pack bump lands.

Usage: legacy-policy-test.py [repo root]   (exit 1 naming each value that differs)
"""

import re
import sys
from pathlib import Path

import yaml


def block(text: str, heading: str) -> dict:
    """The fenced yaml block under `heading`."""
    found = re.search(rf"^{re.escape(heading)}\n.*?^```yaml\n(.*?)^```", text, re.M | re.S)
    if not found:
        raise SystemExit(f"legacy-policy-test: no yaml block under {heading!r}")
    return yaml.safe_load(found[1])


def line(text: str, key: str) -> str:
    found = re.search(rf"^{re.escape(key)}: (.+)$", text, re.M)
    if not found:
        raise SystemExit(f"legacy-policy-test: no {key!r} line in docs/agents/loop.md")
    return found[1].strip()


def differences(root: Path) -> list[str]:
    policy = yaml.safe_load((root / ".gatekeeper.yml").read_text())
    loop = yaml.safe_load((root / ".agents/loop.yml").read_text())
    agents = root / "docs/agents"
    legacy = block((agents / "gatekeeper.md").read_text(), "## Policy")
    tracker = block((agents / "issue-tracker.md").read_text(), "## Settings")
    facts = (agents / "loop.md").read_text()
    worker, gate, env = (
        part.split(" ", 1)[-1] for part in line(facts, "Cloud worker").split(", ")
    )
    # the legacy line's `mid for size/S or smaller` is the sonnet model for XS and S
    small = {size: {"model": "sonnet"} for size in ("XS", "S")}
    pairs = {
        "policy (docs/agents/gatekeeper.md)": (
            legacy,
            {k: v for k, v in policy.items() if k not in ("checks", "tracker")},
        ),
        "tracker (docs/agents/issue-tracker.md)": (tracker, policy.get("tracker")),
        "checks.affected (Affected tests:)": (
            line(facts, "Affected tests"),
            policy.get("checks", {}).get("affected"),
        ),
        "agents.lead.autocompact (Lead autocompact:)": (
            line(facts, "Lead autocompact"),
            str(loop["agents"]["lead"]["autocompact"]),
        ),
        "agents.worker.by_size (Worker model:)": (
            small if line(facts, "Worker model") == "mid for size/S or smaller" else None,
            loop["agents"]["worker"].get("by_size"),
        ),
        "cloud.worker, cloud.gate, cloud.env (Cloud worker:)": (
            [worker, gate, env],
            [loop["cloud"].get(k) for k in ("worker", "gate", "env")],
        ),
        "cloud.verifier (Cloud verifier:)": (
            line(facts, "Cloud verifier"),
            loop["cloud"].get("verifier"),
        ),
    }
    return [
        f"{name}: legacy {old!r} != {new!r}" for name, (old, new) in pairs.items() if old != new
    ]


if __name__ == "__main__":
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[3]
    found = differences(root)
    for problem in found:
        print(f"!! legacy-policy-test: {problem}")
    if found:
        sys.exit(1)
    print("cloud-dev legacy policy copies: ok")
