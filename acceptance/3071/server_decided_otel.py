"""Spec #3071 end to end: the server's harness_telemetry decides a runner's own OTel export.

A local server with ``defaults.omnigent: true`` points at a local OTLP/HTTP receiver
that answers 401 without the bearer header. A host daemon with no ``OTEL_*`` of its
own launches three sessions: one included, one the server excludes by label, one
excluded by its checkout's repository. Only the included session's runner may export.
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
    """OTLP/HTTP receiver recording each span with its resource; 401 without the bearer."""

    def __init__(self) -> None:
        self.spans: list[dict[str, Any]] = []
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
                if self.path == "/v1/traces":
                    receiver.record(body)
                self.send_response(200)
                self.send_header("Content-Type", "application/x-protobuf")
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def record(self, body: bytes) -> None:
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
            ExportTraceServiceRequest,
        )

        def values(attributes: Any) -> dict[str, str]:
            out = {}
            for attr in attributes:
                kind = attr.value.WhichOneof("value")
                out[attr.key] = str(getattr(attr.value, kind)) if kind else ""
            return out

        request = ExportTraceServiceRequest()
        request.ParseFromString(body)
        rows = []
        for resource_spans in request.resource_spans:
            resource = values(resource_spans.resource.attributes)
            for scope_spans in resource_spans.scope_spans:
                for span in scope_spans.spans:
                    rows.append(
                        {
                            "name": span.name,
                            "resource": resource,
                            "attributes": values(span.attributes),
                        }
                    )
        with self.lock:
            self.spans.extend(rows)

    def of_session(self, session_id: str) -> list[dict[str, Any]]:
        with self.lock:
            return [
                s for s in self.spans if s["resource"].get("omnigent.session.id") == session_id
            ]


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
    client: httpx.Client, host_id: str, workspace: Path, labels: dict[str, str]
) -> str:
    bundle = bundle_files(
        {
            "agent.yaml": b"name: otel-3071\n"
            b"executor:\n  harness: openai-agents\n  model: mock-model\n"
            b"prompt: Reply briefly.\n"
        }
    )
    response = post_session_bundle(
        client.post,
        "/v1/sessions",
        bundle,
        metadata={"host_id": host_id, "workspace": str(workspace), "labels": labels},
        timeout=60.0,
    )
    response.raise_for_status()
    return str(response.json()["session_id"])


def main(root: Path) -> None:
    receiver = Receiver()
    included_ws = checkout(root / "public", "https://git.example.test/team/public.git")
    label_ws = checkout(root / "labelled", "https://git.example.test/team/public.git")
    repo_ws = checkout(root / "private", "git@git.example.test:team/private.git")
    server_config = root / "server.yaml"
    server_config.write_text(
        "harness_telemetry:\n"
        f"  endpoint: http://127.0.0.1:{receiver.port}\n"
        "  defaults:\n    omnigent: true\n"
        "  exclude:\n"
        '    labels: ["privacy=private"]\n'
        "    repos: [git.example.test/team/private]\n"
    )
    server_env = {
        "OMNIGENT_CONFIG": str(server_config),
        "OMNIGENT_HARNESS_TELEMETRY_HEADERS": f"Authorization=Bearer%20{TOKEN}",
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

        # The excluded sessions launch first, so their runners have longest to export.
        by_label = create_session(client, host.host_id, label_ws, {"privacy": "private"})
        by_repo = create_session(client, host.host_id, repo_ws, {})
        included = create_session(client, host.host_id, included_ws, {})
        print(f"sessions: included={included} label-excluded={by_label} repo-excluded={by_repo}")

        def launched(session_id: str) -> bool:
            return f"Runner env for session {session_id}" in host.log_path.read_text(
                errors="replace"
            )

        for session_id in (by_label, by_repo, included):
            wait(lambda s=session_id: launched(s), 60, f"the runner launch of {session_id}")
        wait(
            lambda: any(
                s["resource"].get("service.name") == "omni-runner"
                for s in receiver.of_session(included)
            ),
            EXPORT_WAIT_S,
            "omni-runner spans of the included session",
        )
        time.sleep(QUIET_WAIT_S)
        # The zygote replaces os.environ with the launch env, so forked runners count.
        forked = host.log_path.read_text(errors="replace").count("Forked runner via zygote")
        print(f"runners forked via the zygote: {forked}")
        assert forked == 3, f"expected all 3 runners zygote-forked, got {forked}"

        spans = receiver.of_session(included)
        runner_spans = [s for s in spans if s["resource"].get("service.name") == "omni-runner"]
        print(f"included session: {len(runner_spans)} omni-runner spans, e.g.")
        print(json.dumps(runner_spans[0], indent=2, sort_keys=True))
        for span in runner_spans:
            assert span["resource"].get("host.name") == HOST_NAME, span
        for excluded in (by_label, by_repo):
            assert receiver.of_session(excluded) == [], f"{excluded} exported spans"
        with receiver.lock:
            sessions = {s["resource"].get("omnigent.session.id") for s in receiver.spans}
            total = len(receiver.spans)
            rejected = receiver.rejected
        assert sessions == {included}, f"spans from other sessions: {sessions}"
        assert rejected == 0, f"{rejected} export requests came without the bearer header"
        print(f"receiver: {total} spans, all from {included}; {rejected} rejected requests")

        # The ingest token is never logged nor put on a span attribute.
        leaks = [
            str(path) for path in root.rglob("*.log") if TOKEN in path.read_text(errors="replace")
        ]
        assert not leaks, f"ingest token in logs: {leaks}"
        with receiver.lock:
            assert TOKEN not in json.dumps(receiver.spans)
        print("ingest token: in no log file and no span")
    print("ACCEPTANCE_3071_OK")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
