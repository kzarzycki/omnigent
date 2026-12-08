"""Spec #3100 end to end: the server image's entrypoint exports as ``omni-server``.

Runs ``python deploy/docker/entrypoint.py`` as the image does (a SQLite database,
header auth) with its own OTel export pointed at a local OTLP/HTTP receiver that
answers 401 without the bearer header, and ``harness_telemetry`` excluding a label.
Every span, metric and log record must name ``service.name=omni-server``, the
``uvicorn.access`` lines must arrive as log records, and the labelled session's
records must never arrive while an included session's do.
"""

from __future__ import annotations

import gzip
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.session import bundle_files, post_session_bundle

TOKEN = "made-up-ingest-token-3100"
WAIT_S = 90.0
# Past the batch and metric export intervals, so a record that leaked would show.
QUIET_WAIT_S = 5.0


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class Receiver:
    """OTLP/HTTP receiver of spans, metrics and log records; 401 without the bearer."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.rejected = 0
        self.lock = threading.Lock()
        self.port = free_port()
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
        from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
            ExportMetricsServiceRequest,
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
            request = ExportTraceServiceRequest()
            request.ParseFromString(body)
            for resource_spans in request.resource_spans:
                service = values(resource_spans.resource.attributes).get("service.name")
                for scope_spans in resource_spans.scope_spans:
                    for span in scope_spans.spans:
                        rows.append(
                            {"kind": "span", "service": service, "scope": scope_spans.scope.name}
                            | {"name": span.name, "attributes": values(span.attributes)}
                        )
        elif path == "/v1/logs":
            request = ExportLogsServiceRequest()
            request.ParseFromString(body)
            for resource_logs in request.resource_logs:
                service = values(resource_logs.resource.attributes).get("service.name")
                for scope_logs in resource_logs.scope_logs:
                    for log in scope_logs.log_records:
                        rows.append(
                            {"kind": "log", "service": service, "scope": scope_logs.scope.name}
                            | {
                                "name": log.body.string_value[:160],
                                "attributes": values(log.attributes),
                            }
                        )
        elif path == "/v1/metrics":
            request = ExportMetricsServiceRequest()
            request.ParseFromString(body)
            for resource_metrics in request.resource_metrics:
                service = values(resource_metrics.resource.attributes).get("service.name")
                for scope_metrics in resource_metrics.scope_metrics:
                    for metric in scope_metrics.metrics:
                        rows.append(
                            {
                                "kind": "metric",
                                "service": service,
                                "scope": scope_metrics.scope.name,
                            }
                            | {"name": metric.name, "attributes": {}}
                        )
        with self.lock:
            self.rows.extend(rows)

    def select(self, kind: str | None = None) -> list[dict[str, Any]]:
        with self.lock:
            return [row for row in self.rows if kind in (None, row["kind"])]


def session_of(row: dict[str, Any]) -> str | None:
    return row["attributes"].get("session.id") or row["attributes"].get("session_id")


def wait(predicate: Any, timeout: float, what: str) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.5)
    raise AssertionError(f"timed out after {timeout}s waiting for {what}")


def create_session(client: httpx.Client, labels: dict[str, str]) -> str:
    bundle = bundle_files(
        {
            "agent.yaml": b"name: otel-3100\n"
            b"executor:\n  harness: openai-agents\n  model: mock-model\n"
            b"prompt: Reply briefly.\n"
        }
    )
    response = post_session_bundle(
        client.post, "/v1/sessions", bundle, metadata={"labels": labels}, timeout=60.0
    )
    response.raise_for_status()
    return str(response.json()["session_id"])


def image_env(root: Path, receiver: Receiver, port: int) -> dict[str, str]:
    """The image's environment shape, with the server's own export on."""
    config = root / "config.yaml"
    config.write_text(
        "harness_telemetry:\n"
        f"  endpoint: http://127.0.0.1:{receiver.port}\n"
        "  defaults:\n    omnigent: true\n    omnigent_logs: true\n"
        "  exclude:\n"
        '    labels: ["privacy=private"]\n'
    )
    keep = {"PATH", "LANG", "LC_ALL", "TMPDIR", "VIRTUAL_ENV", "UV_CACHE_DIR"}
    env = {name: value for name, value in os.environ.items() if name in keep}
    env.update(
        {
            "HOME": str(root / "home"),
            "PYTHONPATH": str(Path.cwd()),
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
            "DATABASE_URL": f"sqlite:///{root / 'omnigent.db'}",
            "ARTIFACT_DIR": str(root / "artifacts"),
            "OMNIGENT_DATA_DIR": str(root / "data"),
            "OMNIGENT_CONFIG": str(config),
            "HOST": "127.0.0.1",
            "PORT": str(port),
            "OMNIGENT_AUTH_PROVIDER": "header",
            "OMNIGENT_LOCAL_SINGLE_USER": "1",
            "OMNIGENT_HARNESS_TELEMETRY_HEADERS": f"Authorization=Bearer%20{TOKEN}",
            "OMNIGENT_TELEMETRY_ENABLED": "1",
            "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{receiver.port}",
            "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
            "OTEL_EXPORTER_OTLP_HEADERS": f"Authorization=Bearer%20{TOKEN}",
            "OTEL_LOGS_EXPORTER": "otlp",
            "OTEL_METRICS_EXPORTER": "otlp",
            "OTEL_METRIC_EXPORT_INTERVAL": "1000",
            "OTEL_BSP_SCHEDULE_DELAY": "200",
            "OTEL_BLRP_SCHEDULE_DELAY": "200",
        }
    )
    (root / "home").mkdir()
    return env


def main(root: Path) -> None:
    receiver = Receiver()
    port = free_port()
    log_path = root / "entrypoint.log"
    with log_path.open("w") as log:
        proc = subprocess.Popen(
            [sys.executable, "deploy/docker/entrypoint.py"],
            env=image_env(root, receiver, port),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    try:
        base_url = f"http://127.0.0.1:{port}"
        with httpx.Client(
            base_url=base_url,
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
            excluded = create_session(client, {"privacy": "private"})
            included = create_session(client, {})
            print(f"sessions: included={included} label-excluded={excluded}")
            for session_id in (excluded, included):
                client.get(f"/v1/sessions/{session_id}").raise_for_status()
                client.get(f"/v1/sessions/{session_id}/items").raise_for_status()

            def of(kind: str, session_id: str) -> list[dict[str, Any]]:
                return [row for row in receiver.select(kind) if session_of(row) == session_id]

            wait(lambda: of("span", included), WAIT_S, "the included session's spans")
            wait(lambda: of("log", included), WAIT_S, "the included session's log records")
            wait(
                lambda: any(row["scope"] == "uvicorn.access" for row in receiver.select("log")),
                WAIT_S,
                "uvicorn.access log records",
            )
            wait(lambda: receiver.select("metric"), WAIT_S, "metrics")
            time.sleep(QUIET_WAIT_S)

        counts = {kind: len(receiver.select(kind)) for kind in ("span", "metric", "log")}
        services = {(row["kind"], row["service"]) for row in receiver.select()}
        print(f"receiver: {counts}; (kind, service.name): {sorted(services)}")
        assert services == {
            ("span", "omni-server"),
            ("metric", "omni-server"),
            ("log", "omni-server"),
        }, f"records not named omni-server: {sorted(services)}"
        access = [row for row in receiver.select("log") if row["scope"] == "uvicorn.access"]
        print(f"uvicorn.access log records: {len(access)}, e.g. {access[0]['name']!r}")
        print(
            f"included session: {len(of('span', included))} spans, "
            f"{len(of('log', included))} log records"
        )
        leaked = [row for row in receiver.select() if session_of(row) == excluded]
        assert not leaked, f"records of the excluded session: {json.dumps(leaked[:3])}"
        print("label-excluded session: no spans and no log records")
        assert receiver.rejected == 0, f"{receiver.rejected} requests without the bearer"
        print("receiver: 0 requests without the bearer")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    print("ACCEPTANCE_3100_OK")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
