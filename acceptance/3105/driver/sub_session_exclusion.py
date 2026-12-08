"""Spec #3105 end to end: a sub-session follows its root's exclusion in the server's own export.

Runs the server image's entrypoint (``python deploy/docker/entrypoint.py``) with its
export pointed at a local OTLP/HTTP receiver that checks the bearer, and
``harness_telemetry.exclude.projects`` naming a project. A root session in that
project starts a sub-session with no project of its own; an included root starts
one too, and all four make requests. No server span or log of the excluded pair may
arrive, the included pair's must, and the host decision for the excluded
sub-session must be ``{"enabled": false}``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

_DRIVER_3100 = Path(__file__).resolve().parents[2] / "3100" / "driver"
sys.path.insert(0, str(_DRIVER_3100))
from entrypoint_otel import (  # noqa: E402  (the #3100 driver's receiver and image env)
    WAIT_S,
    Receiver,
    create_session,
    free_port,
    image_env,
    session_of,
    wait,
)

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN  # noqa: E402
from tests._helpers.session import bundle_files, post_session_bundle  # noqa: E402

QUIET_WAIT_S = 5.0


def write_config(path: Path, port: int, excluded_project: str) -> None:
    path.write_text(
        "harness_telemetry:\n"
        f"  endpoint: http://127.0.0.1:{port}\n"
        "  defaults:\n    omnigent: true\n    omnigent_logs: true\n"
        "  exclude:\n"
        f"    projects: [{excluded_project}]\n"
    )


def create_root(client: httpx.Client, project_id: str) -> str:
    bundle = bundle_files(
        {
            "agent.yaml": b"name: otel-3105\n"
            b"executor:\n  harness: openai-agents\n  model: mock-model\n"
            b"prompt: Reply briefly.\n"
        }
    )
    response = post_session_bundle(
        client.post, "/v1/sessions", bundle, metadata={"project_id": project_id}, timeout=60.0
    )
    response.raise_for_status()
    return str(response.json()["session_id"])


def create_sub_session(client: httpx.Client, parent_id: str) -> str:
    agent_id = client.get(f"/v1/sessions/{parent_id}").json()["agent_id"]
    response = client.post(
        "/v1/sessions", json={"agent_id": agent_id, "parent_session_id": parent_id}
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


def host_decision(env: dict[str, str], session_id: str) -> Any:
    """``harness_telemetry_decision`` for *session_id*, read from the server's own database."""
    code = (
        "import json, sys\n"
        "from omnigent.server.harness_telemetry import harness_telemetry_decision\n"
        "from omnigent.stores.conversation_store.sqlalchemy_store import "
        "SqlAlchemyConversationStore\n"
        "store = SqlAlchemyConversationStore(sys.argv[1])\n"
        "conv = store.get_conversation(sys.argv[2])\n"
        "print(json.dumps(harness_telemetry_decision(conv, store)))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code, env["DATABASE_URL"], session_id],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    import json

    return json.loads(out.strip().splitlines()[-1])


def main(root: Path) -> None:
    receiver = Receiver()
    port = free_port()
    env = image_env(root, receiver, port)
    config = Path(env["OMNIGENT_CONFIG"])
    write_config(config, receiver.port, "none-yet")
    log_path = root / "entrypoint.log"
    with log_path.open("w") as log:
        proc = subprocess.Popen(
            [sys.executable, "deploy/docker/entrypoint.py"],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    try:
        with httpx.Client(
            base_url=f"http://127.0.0.1:{port}",
            timeout=60.0,
            trust_env=False,
            headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
        ) as client:

            def healthy() -> bool:
                assert proc.poll() is None, log_path.read_text(errors="replace")[-4000:]
                try:
                    return client.get("/health", timeout=2).status_code == 200
                except httpx.HTTPError:
                    return False

            wait(healthy, WAIT_S, "the entrypoint's server to answer /health")
            project = client.post("/v1/projects", json={"name": "excluded-3105"})
            project.raise_for_status()
            project_id = str(project.json()["id"])
            # The server reads its harness_telemetry setting afresh for each decision.
            write_config(config, receiver.port, project_id)

            excluded_root = create_root(client, project_id)
            excluded_sub = create_sub_session(client, excluded_root)
            included_root = create_session(client, {})
            included_sub = create_sub_session(client, included_root)
            sub = client.get(f"/v1/sessions/{excluded_sub}").json()
            root_row = client.get(f"/v1/sessions/{excluded_root}").json()
            print(
                f"sessions: excluded root={excluded_root} (project {root_row.get('project_id')}) "
                f"sub={excluded_sub} (project {sub.get('project_id')}); "
                f"included root={included_root} sub={included_sub}"
            )
            assert root_row.get("project_id") == project_id, root_row
            assert not sub.get("project_id"), f"the sub-session has a project: {sub}"
            for session_id in (excluded_root, excluded_sub, included_root, included_sub):
                client.get(f"/v1/sessions/{session_id}").raise_for_status()
                client.get(f"/v1/sessions/{session_id}/items").raise_for_status()

            def of(session_id: str) -> list[dict[str, Any]]:
                return [row for row in receiver.select() if session_of(row) == session_id]

            for session_id in (included_root, included_sub):
                wait(lambda s=session_id: of(s), WAIT_S, f"server records of {session_id}")
            time.sleep(QUIET_WAIT_S)

        for name, session_id in (("included root", included_root), ("included sub", included_sub)):
            rows = of(session_id)
            kinds = sorted({row["kind"] for row in rows})
            print(f"{name}: {len(rows)} server records ({', '.join(kinds)})")
        for name, session_id in (("excluded root", excluded_root), ("excluded sub", excluded_sub)):
            leaked = of(session_id)
            assert not leaked, f"{name} exported {len(leaked)} records, e.g. {leaked[:2]}"
            print(f"{name}: no server spans and no log records")
        decision = host_decision(env, excluded_sub)
        print(f"host decision for the excluded sub-session: {decision}")
        assert decision == {"enabled": False}, decision
        included_decision = host_decision(env, included_sub)
        assert included_decision and included_decision.get("enabled") is True, included_decision
        print("host decision for the included sub-session: enabled")
        assert receiver.rejected == 0, f"{receiver.rejected} requests without the bearer"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    print("ACCEPTANCE_3105_OK")


if __name__ == "__main__":
    os.environ.setdefault("PYTHONPATH", ".")
    main(Path(sys.argv[1]))
