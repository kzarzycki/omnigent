"""Spec #3071 end to end: the server's harness_telemetry decides Omnigent's own OTel export.

A local server with ``defaults.omnigent: true`` and its own export point at a local
OTLP/HTTP receiver that answers 401 without the bearer header. A host daemon with no
``OTEL_*`` of its own launches four sessions: one included, and ones the server
excludes by label and by project, or the host by the checkout's repository. Only the
included session's runner may export, and the server's own export carries none of the
label- or project-excluded sessions' records.
"""

from __future__ import annotations

import gzip
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.host import isolated_host
from tests._helpers.live_server import find_free_port, isolated_local_server
from tests._helpers.session import bundle_files, post_session_bundle

TOKEN = "made-up-ingest-token-3071"
HOST_NAME = "acceptance-3071-host"
EXPORT_WAIT_S = 90.0
# Past the default 5 s batch delay, so an excluded runner that exported would show.
QUIET_WAIT_S = 12.0


class Receiver:
    """OTLP/HTTP receiver recording each span and log record; 401 without the bearer."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.rejected = 0
        self.lock = threading.Lock()
        self.port = find_free_port()
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # http.server API name
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    with receiver.lock:
                        receiver.rejected += 1
                    self.send_response(401)
                    self.end_headers()
                    return
                if self.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                receiver.record(self.path, body)
                self.send_response(200)
                self.send_header("Content-Type", "application/x-protobuf")
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def record(self, path: str, body: bytes) -> None:
        from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import (
            ExportLogsServiceRequest,
        )
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
            ExportTraceServiceRequest,
        )

        def values(attributes: Any) -> dict[str, str]:
            out = {}
            for attr in attributes:
                kind = attr.value.WhichOneof("value")
                out[attr.key] = str(getattr(attr.value, kind)) if kind else ""
            return out

        rows = []
        if path == "/v1/traces":
            traces = ExportTraceServiceRequest()
            traces.ParseFromString(body)
            for resource_spans in traces.resource_spans:
                resource = values(resource_spans.resource.attributes)
                for scope_spans in resource_spans.scope_spans:
                    for span in scope_spans.spans:
                        attributes = values(span.attributes)
                        rows.append(
                            {"kind": "span", "name": span.name, "resource": resource}
                            | {"attributes": attributes}
                        )
        elif path == "/v1/logs":
            logs = ExportLogsServiceRequest()
            logs.ParseFromString(body)
            for resource_logs in logs.resource_logs:
                resource = values(resource_logs.resource.attributes)
                for scope_logs in resource_logs.scope_logs:
                    for record in scope_logs.log_records:
                        name = record.body.string_value[:120]
                        rows.append(
                            {"kind": "log", "name": name, "resource": resource}
                            | {"attributes": values(record.attributes)}
                        )
        with self.lock:
            self.rows.extend(rows)

    def select(self, service: str, kind: str | None = None) -> list[dict[str, Any]]:
        with self.lock:
            return [
                row
                for row in self.rows
                if row["resource"].get("service.name") == service and kind in (None, row["kind"])
            ]


def session_of(row: dict[str, Any]) -> str | None:
    """A runner's records name their session in the resource; the server's per record."""
    attributes = row["attributes"]
    return (
        row["resource"].get("omnigent.session.id")
        or attributes.get("session.id")
        or attributes.get("session_id")
    )


def of_session(rows: list[dict[str, Any]], session_id: str) -> list[dict[str, Any]]:
    return [row for row in rows if session_of(row) == session_id]


def wait(predicate: Any, timeout: float, what: str) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.5)
    raise AssertionError(f"timed out after {timeout}s waiting for {what}")


def checkout(path: Path, origin: str) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", origin], check=True)
    return path


def create_session(
    client: httpx.Client,
    host_id: str,
    workspace: Path,
    labels: dict[str, str],
    project_id: str | None = None,
) -> str:
    bundle = bundle_files(
        {
            "agent.yaml": b"name: otel-3071\n"
            b"executor:\n  harness: openai-agents\n  model: mock-model\n"
            b"prompt: Reply briefly.\n"
        }
    )
    metadata: dict[str, Any] = {"host_id": host_id, "workspace": str(workspace), "labels": labels}
    if project_id:
        metadata["project_id"] = project_id
    response = post_session_bundle(
        client.post, "/v1/sessions", bundle, metadata=metadata, timeout=60.0
    )
    response.raise_for_status()
    return str(response.json()["session_id"])


def write_server_config(path: Path, port: int, excluded_project: str) -> None:
    path.write_text(
        "harness_telemetry:\n"
        f"  endpoint: http://127.0.0.1:{port}\n"
        # The team deployment keeps logs on.
        "  defaults:\n    omnigent: true\n    omnigent_logs: true\n"
        "  exclude:\n"
        '    labels: ["privacy=private"]\n'
        "    repos: [git.example.test/team/private]\n"
        f"    projects: [{excluded_project}]\n"
    )


def main(root: Path) -> None:
    receiver = Receiver()
    endpoint = f"http://127.0.0.1:{receiver.port}"
    included_ws = checkout(root / "public", "https://git.example.test/team/public.git")
    label_ws = checkout(root / "labelled", "https://git.example.test/team/public.git")
    project_ws = checkout(root / "project", "https://git.example.test/team/public.git")
    repo_ws = checkout(root / "private", "git@git.example.test:team/private.git")
    server_config = root / "server.yaml"
    write_server_config(server_config, receiver.port, "none-yet")
    server_env = {
        "OMNIGENT_CONFIG": str(server_config),
        "OMNIGENT_HARNESS_TELEMETRY_HEADERS": f"Authorization=Bearer%20{TOKEN}",
        # The server's own export goes to the same receiver, as its operator sets it.
        "OMNIGENT_TELEMETRY_ENABLED": "1",
        "OTEL_EXPORTER_OTLP_ENDPOINT": endpoint,
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
        "OTEL_EXPORTER_OTLP_HEADERS": f"Authorization=Bearer%20{TOKEN}",
        "OTEL_LOGS_EXPORTER": "otlp",
        "OTEL_METRICS_EXPORTER": "none",
        "OTEL_BSP_SCHEDULE_DELAY": "200",
        "OTEL_BLRP_SCHEDULE_DELAY": "200",
    }
    # The host daemon has no OTel settings of its own: the server decides.
    host_env: dict[str, str | None] = {
        name: None for name in os.environ if name.startswith("OTEL_")
    }
    host_env["OMNIGENT_TELEMETRY_ENABLED"] = None
    with (
        isolated_local_server(root / "server", env=server_env) as base_url,
        httpx.Client(
            base_url=base_url,
            timeout=60.0,
            trust_env=False,
            headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
        ) as client,
        isolated_host(root / "host", base_url, env=host_env, name=HOST_NAME) as host,
    ):
        host.wait_online(client, timeout=90)
        host_proc_env = Path(f"/proc/{host.proc.pid}/environ").read_bytes().split(b"\0")
        own_otel = [c.split(b"=")[0].decode() for c in host_proc_env if c.startswith(b"OTEL_")]
        assert not own_otel, f"host daemon has OTel settings of its own: {own_otel}"
        project = client.post("/v1/projects", json={"name": "excluded-3071"})
        project.raise_for_status()
        project_id = str(project.json()["id"])
        # The server reads its harness_telemetry setting afresh for each decision.
        write_server_config(server_config, receiver.port, project_id)

        # The excluded sessions launch first, so their runners have longest to export.
        by_label = create_session(client, host.host_id, label_ws, {"privacy": "private"})
        by_project = create_session(client, host.host_id, project_ws, {}, project_id)
        by_repo = create_session(client, host.host_id, repo_ws, {})
        included = create_session(client, host.host_id, included_ws, {})
        print(
            f"sessions: included={included} label-excluded={by_label} "
            f"project-excluded={by_project} repo-excluded={by_repo}"
        )

        def launched(session_id: str) -> bool:
            return f"Runner env for session {session_id}" in host.log_path.read_text(
                errors="replace"
            )

        for session_id in (by_label, by_project, by_repo, included):
            wait(lambda s=session_id: launched(s), 60, f"the runner launch of {session_id}")
        # Requests on each session's routes, for the server's own export.
        for session_id in (by_label, by_project, included):
            client.get(f"/v1/sessions/{session_id}").raise_for_status()
            client.get(f"/v1/sessions/{session_id}/items").raise_for_status()
        wait(
            lambda: of_session(receiver.select("omni-runner", "span"), included),
            EXPORT_WAIT_S,
            "omni-runner spans of the included session",
        )
        wait(
            lambda: of_session(receiver.select("omni-server", "span"), included),
            EXPORT_WAIT_S,
            "omni-server spans of the included session",
        )
        time.sleep(QUIET_WAIT_S)
        # The zygote replaces the child's environment with the launch env, so forks count.
        forked = host.log_path.read_text(errors="replace").count("Forked runner via zygote")
        print(f"runners forked via the zygote: {forked}")
        assert forked == 4, f"expected all 4 runners zygote-forked, got {forked}"

        runner_spans = of_session(receiver.select("omni-runner", "span"), included)
        runner_logs = of_session(receiver.select("omni-runner", "log"), included)
        print(f"included session: {len(runner_spans)} omni-runner spans, e.g.")
        print(json.dumps(runner_spans[0], indent=2, sort_keys=True))
        print(f"included session: {len(runner_logs)} omni-runner log records")
        assert runner_logs, "omnigent_logs: true sent no runner log records"
        for row in runner_spans + runner_logs:
            assert row["resource"].get("host.name") == HOST_NAME, row
        runner_sessions = {session_of(row) for row in receiver.select("omni-runner")}
        assert runner_sessions == {included}, (
            f"runner records of other sessions: {runner_sessions}"
        )

        server_rows = receiver.select("omni-server")
        server_spans = of_session(receiver.select("omni-server", "span"), included)
        server_logs = of_session(receiver.select("omni-server", "log"), included)
        print(
            f"omni-server: {len(server_spans)} spans and {len(server_logs)} log records "
            "of the included session"
        )
        all_server_logs = receiver.select("omni-server", "log")
        assert server_logs, (
            f"no omni-server log records of the included session among "
            f"{len(all_server_logs)}: {[(r['name'][:60], session_of(r)) for r in all_server_logs[:40]]}"
        )
        for session_id in (by_label, by_project):
            leaked = of_session(server_rows, session_id)
            assert not leaked, f"omni-server exported records of {session_id}: {leaked[:3]}"
        print("omni-server: no records of the label- or project-excluded session")
        with receiver.lock:
            total = len(receiver.rows)
            rejected = receiver.rejected
        assert rejected == 0, f"{rejected} export requests came without the bearer header"
        print(f"receiver: {total} records; {rejected} rejected requests")

        # The ingest token is never logged nor put on an exported record.
        leaks = [
            str(path) for path in root.rglob("*.log") if TOKEN in path.read_text(errors="replace")
        ]
        assert not leaks, f"ingest token in logs: {leaks}"
        with receiver.lock:
            assert TOKEN not in json.dumps(receiver.rows)
        print("ingest token: in no log file and no exported record")
    print("ACCEPTANCE_3071_OK")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
