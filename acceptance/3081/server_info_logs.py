"""Spec #3081 end to end: the server's own INFO log records reach an OTLP/HTTP collector.

A local server exports to a local OTLP/HTTP receiver. A request sent in a known
trace must produce at least one log record with ``service.name=omni-server`` from
an ``omnigent.*`` logger, carrying that request's trace id.
"""

from __future__ import annotations

import gzip
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.live_server import find_free_port, isolated_local_server
from tests._helpers.session import bundle_files, post_session_bundle

TOKEN = "made-up-ingest-token-3081"
WAIT_S = 60.0


class Receiver:
    """OTLP/HTTP receiver recording log records and span trace ids; 401 without the bearer."""

    def __init__(self) -> None:
        self.logs: list[dict[str, Any]] = []
        self.span_traces: set[str] = set()
        self.lock = threading.Lock()
        self.port = find_free_port()
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # http.server API name
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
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

        if path == "/v1/traces":
            traces = ExportTraceServiceRequest()
            traces.ParseFromString(body)
            ids = {
                span.trace_id.hex()
                for resource_spans in traces.resource_spans
                for scope_spans in resource_spans.scope_spans
                for span in scope_spans.spans
            }
            with self.lock:
                self.span_traces |= ids
        elif path == "/v1/logs":
            logs = ExportLogsServiceRequest()
            logs.ParseFromString(body)
            rows = []
            for resource_logs in logs.resource_logs:
                service = next(
                    (
                        a.value.string_value
                        for a in resource_logs.resource.attributes
                        if a.key == "service.name"
                    ),
                    "",
                )
                for scope_logs in resource_logs.scope_logs:
                    for record in scope_logs.log_records:
                        rows.append(
                            {
                                "service": service,
                                "logger": scope_logs.scope.name,
                                "severity": record.severity_text,
                                "trace_id": record.trace_id.hex(),
                                "body": record.body.string_value[:160],
                            }
                        )
            with self.lock:
                self.logs.extend(rows)


def main(root: Path) -> None:
    receiver = Receiver()
    server_env = {
        "OMNIGENT_TELEMETRY_ENABLED": "1",
        "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{receiver.port}",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
        "OTEL_EXPORTER_OTLP_HEADERS": f"Authorization=Bearer%20{TOKEN}",
        "OTEL_LOGS_EXPORTER": "otlp",
        "OTEL_METRICS_EXPORTER": "none",
        "OTEL_BSP_SCHEDULE_DELAY": "200",
        "OTEL_BLRP_SCHEDULE_DELAY": "200",
    }
    trace_id = secrets.token_hex(16)
    with (
        isolated_local_server(root / "server", env=server_env) as base_url,
        httpx.Client(
            base_url=base_url,
            timeout=60.0,
            trust_env=False,
            headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
        ) as client,
    ):
        bundle = bundle_files(
            {
                "agent.yaml": b"name: logs-3081\n"
                b"executor:\n  harness: openai-agents\n  model: mock-model\n"
                b"prompt: Reply briefly.\n"
            }
        )
        # Creating a session is a request the server logs at INFO.
        response = post_session_bundle(
            client.post,
            "/v1/sessions",
            bundle,
            headers={"traceparent": f"00-{trace_id}-{secrets.token_hex(8)}-01"},
        )
        response.raise_for_status()

        def request_logged() -> list[dict[str, Any]]:
            with receiver.lock:
                return [
                    row
                    for row in receiver.logs
                    if row["service"] == "omni-server"
                    and row["logger"].startswith("omnigent")
                    and row["trace_id"] == trace_id
                    and row["severity"] in ("INFO", "WARN", "WARNING", "ERROR")
                ]

        deadline = time.monotonic() + WAIT_S
        while not request_logged() and time.monotonic() < deadline:
            time.sleep(0.5)
        with receiver.lock:
            total = len(receiver.logs)
            by_service = sorted({row["service"] for row in receiver.logs})
            request_spans = trace_id in receiver.span_traces
        logged = request_logged()
        print(f"receiver: {total} log records from {by_service}; request spans: {request_spans}")
        assert logged, f"no omni-server omnigent.* record of the request's trace among {total}"
        print(f"the request's omni-server records: {len(logged)}, e.g.")
        for row in logged[:3]:
            print(f"  {row['severity']} {row['logger']}: {row['body']}")
    print("ACCEPTANCE_3081_OK")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
