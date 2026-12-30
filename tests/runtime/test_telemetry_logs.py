"""
Unit tests for the OTel log bridge wired up in
``omnigent.runtime.telemetry``.

Exercises ``_init_otel_logs`` and verifies that log records emitted
inside an active span carry the span's trace_id and span_id once the
bridge is installed.
"""

from __future__ import annotations

import contextlib
import gzip
import logging
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from opentelemetry import trace as otel_trace
from opentelemetry.instrumentation.logging.handler import LoggingHandler
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import (
    ExportLogsServiceRequest,
)
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.resources import SERVICE_NAME
from opentelemetry.sdk.trace import TracerProvider

from omnigent.process_logging import configure_process_logging
from omnigent.runtime import telemetry
from tests._helpers.live_server import find_free_port, isolated_local_server
from tests._helpers.polling import poll_until

_BRIDGE_NAME = "omnigent-otel-log-bridge"
_MANAGED_LOGGERS = (
    "",
    "omnigent",
    "omnigent_ui_sdk",
    "uvicorn",
    "uvicorn.error",
    "uvicorn.access",
)


def _remove_bridge_handlers() -> None:
    """
    Strip any leftover OTel log bridge handlers from root and managed loggers.

    Loggers are process-global. Without an explicit cleanup step, handlers
    attached by one test leak into the next. Each handler's provider is shut
    down once so its background batch flush thread stops before pytest exits.

    :returns: ``None``.
    """
    providers: list[Any] = []
    seen_providers: set[int] = set()
    for logger_name in _MANAGED_LOGGERS:
        logger = logging.getLogger(logger_name)
        for handler in list(logger.handlers):
            if handler.get_name() != _BRIDGE_NAME:
                continue
            provider = getattr(handler, "_logger_provider", None)
            logger.removeHandler(handler)
            if provider is not None and id(provider) not in seen_providers:
                seen_providers.add(id(provider))
                providers.append(provider)
    for provider in providers:
        if hasattr(provider, "shutdown"):
            with contextlib.suppress(Exception):
                provider.shutdown()


@pytest.fixture(autouse=True)
def _opt_in_telemetry(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """
    Telemetry is opt-in (``OMNIGENT_TELEMETRY_ENABLED``, off by default);
    these log-bridge tests opt in for every test, and reset global tracing
    state afterward so init()/enable_tracing() can't leak into other suites.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setenv("OMNIGENT_TELEMETRY_ENABLED", "true")
    provider = otel_trace._TRACER_PROVIDER  # type: ignore[attr-defined]
    provider_done = otel_trace._TRACER_PROVIDER_SET_ONCE._done  # type: ignore[attr-defined]
    try:
        yield
    finally:
        # A provider left installed would put a trace context into other suites' frames.
        otel_trace._TRACER_PROVIDER = provider  # type: ignore[attr-defined]
        otel_trace._TRACER_PROVIDER_SET_ONCE._done = provider_done  # type: ignore[attr-defined]
        from omnigent.inner.tracing import disable_tracing

        disable_tracing()
        telemetry._initialized = False


@pytest.fixture
def reset_log_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """
    Reset the telemetry log bridge state between tests.

    Removes any handler the test installed on the root logger and
    clears the module-level ``_logs_initialized`` guard so the next
    test starts fresh.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setattr(telemetry, "_logs_initialized", False)
    monkeypatch.setattr(telemetry, "_otel_log_bridge_handler", None)
    _remove_bridge_handlers()
    yield
    _remove_bridge_handlers()
    monkeypatch.setattr(telemetry, "_otel_log_bridge_handler", None)
    monkeypatch.setattr(telemetry, "_logs_initialized", False)


@pytest.fixture
def log_exporter(monkeypatch: pytest.MonkeyPatch) -> InMemoryLogRecordExporter:
    """Keep log export in memory while exercising the real bridge setup."""
    exporter = InMemoryLogRecordExporter()
    monkeypatch.setattr(telemetry, "_create_otlp_log_exporter", lambda: exporter)
    return exporter


# ── _logs_exporter_name ─────────────────────────────────


def test_logs_exporter_name_otlp_from_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    When only ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set, the helper
    returns ``"otlp"`` so logs ride the same OTLP path as traces.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.delenv("OTEL_LOGS_EXPORTER", raising=False)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4317")
    assert telemetry._logs_exporter_name() == "otlp"


def test_logs_exporter_name_none_when_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    With no endpoint and no explicit exporter, logs default off.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.delenv("OTEL_LOGS_EXPORTER", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    assert telemetry._logs_exporter_name() == "none"


def test_logs_exporter_name_explicit_none_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Operators can pin ``OTEL_LOGS_EXPORTER=none`` even when an OTLP
    endpoint is configured for traces.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setenv("OTEL_LOGS_EXPORTER", "none")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4317")
    assert telemetry._logs_exporter_name() == "none"


# ── _init_otel_logs ─────────────────────────────────────


def test_init_otel_logs_attaches_handler_with_endpoint(
    monkeypatch: pytest.MonkeyPatch,
    reset_log_state: None,
    log_exporter: InMemoryLogRecordExporter,
) -> None:
    """
    With an OTLP endpoint set, ``_init_otel_logs`` installs a
    ``LoggingHandler`` on the root logger so logs flow into the OTel
    bridge.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param reset_log_state: Bridge state reset fixture.
    """
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4317")
    monkeypatch.delenv("OTEL_LOGS_EXPORTER", raising=False)

    telemetry._init_otel_logs()

    root_logger = logging.getLogger()
    bridge_handlers = [
        handler for handler in root_logger.handlers if handler.get_name() == _BRIDGE_NAME
    ]
    assert len(bridge_handlers) == 1, (
        f"expected exactly one OTel log bridge handler, got {len(bridge_handlers)}"
    )
    assert isinstance(bridge_handlers[0], LoggingHandler)


def test_init_otel_logs_noop_without_endpoint(
    monkeypatch: pytest.MonkeyPatch,
    reset_log_state: None,
) -> None:
    """
    With no endpoint and no explicit exporter, no handler is
    attached. Operators who never opt in pay no overhead.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param reset_log_state: Bridge state reset fixture.
    """
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_LOGS_EXPORTER", raising=False)

    telemetry._init_otel_logs()

    root_logger = logging.getLogger()
    bridge_handlers = [
        handler for handler in root_logger.handlers if handler.get_name() == _BRIDGE_NAME
    ]
    assert bridge_handlers == [], (
        "expected no OTel log bridge handler when no endpoint is configured"
    )


def test_init_otel_logs_idempotent_via_init(
    monkeypatch: pytest.MonkeyPatch,
    reset_log_state: None,
    log_exporter: InMemoryLogRecordExporter,
) -> None:
    """
    Calling :func:`telemetry.init` twice does not stack a second
    OTel log bridge handler on the root logger.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param reset_log_state: Bridge state reset fixture.
    """
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4317")
    monkeypatch.delenv("OTEL_LOGS_EXPORTER", raising=False)
    monkeypatch.setenv("OTEL_METRICS_EXPORTER", "none")
    # Trace export is independent of the log bridge under test.
    monkeypatch.setattr(telemetry, "_init_otel_traces", lambda *_args: None)
    monkeypatch.setattr(telemetry, "_initialized", False)
    monkeypatch.setattr(telemetry, "_metrics_initialized", False)

    telemetry.init()
    # Reset the one-shot guard so init() runs again and we can
    # verify the bridge does not double-attach.
    monkeypatch.setattr(telemetry, "_initialized", False)
    monkeypatch.setattr(telemetry, "_logs_initialized", False)
    telemetry.init()

    root_logger = logging.getLogger()
    bridge_handlers = [
        handler for handler in root_logger.handlers if handler.get_name() == _BRIDGE_NAME
    ]
    assert len(bridge_handlers) == 1, (
        f"expected exactly one OTel log bridge handler after two init() "
        f"calls, got {len(bridge_handlers)}"
    )


# ── trace_id / span_id propagation ──────────────────────


def test_log_emitted_in_span_carries_trace_and_span_ids(
    monkeypatch: pytest.MonkeyPatch,
    reset_log_state: None,
    log_exporter: InMemoryLogRecordExporter,
) -> None:
    """
    A log record emitted inside an active span carries the span's
    trace_id and span_id on the exported ``LogRecord``.

    Uses an ``InMemoryLogRecordExporter`` wired through a fresh
    ``LoggerProvider`` so the test never touches the network and
    can assert directly on emitted records.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param reset_log_state: Bridge state reset fixture.
    """
    # Fresh OTel tracer provider so we control the trace context.
    tracer_provider = TracerProvider()
    monkeypatch.setattr(otel_trace, "_TRACER_PROVIDER", tracer_provider)
    monkeypatch.setattr(otel_trace._TRACER_PROVIDER_SET_ONCE, "_done", True)

    monkeypatch.setenv("OTEL_LOGS_EXPORTER", "otlp")
    telemetry._init_otel_logs()
    root_logger = logging.getLogger()
    handler = next(h for h in root_logger.handlers if h.get_name() == _BRIDGE_NAME)
    assert isinstance(handler, LoggingHandler)
    previous_level = root_logger.level
    root_logger.setLevel(logging.DEBUG)

    try:
        tracer = otel_trace.get_tracer("tests.runtime.telemetry_logs")
        with tracer.start_as_current_span("test-span") as span:
            expected_trace_id = span.get_span_context().trace_id
            expected_span_id = span.get_span_context().span_id
            logging.getLogger("omnigent.test").info("hello from inside the span")
    finally:
        root_logger.setLevel(previous_level)
        tracer_provider.shutdown()

    assert handler._logger_provider.force_flush()
    records = log_exporter.get_finished_logs()
    matched = [
        record for record in records if record.log_record.body == "hello from inside the span"
    ]
    assert len(matched) == 1, (
        f"expected one matching log record, got {len(matched)} (total records: {len(records)})"
    )
    log_record = matched[0].log_record
    assert log_record.trace_id == expected_trace_id, (
        f"log trace_id {log_record.trace_id:032x} does not match "
        f"span trace_id {expected_trace_id:032x}"
    )
    assert log_record.span_id == expected_span_id, (
        f"log span_id {log_record.span_id:016x} does not match "
        f"span span_id {expected_span_id:016x}"
    )


# ── service.name & non-propagating loggers ──────────────


def test_init_otel_logs_sets_process_service_name_over_env(
    monkeypatch: pytest.MonkeyPatch,
    reset_log_state: None,
) -> None:
    """
    An explicit process ``service_name`` names the ``LoggerProvider``
    resource even when ``OTEL_SERVICE_NAME`` is pre-set in the env.
    """
    exporter = InMemoryLogRecordExporter()
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")
    monkeypatch.delenv("OTEL_LOGS_EXPORTER", raising=False)
    monkeypatch.setenv("OTEL_SERVICE_NAME", "ambient-override")
    monkeypatch.setattr(telemetry, "_create_otlp_log_exporter", lambda: exporter)

    telemetry._init_otel_logs("omni-server")

    handler = telemetry._otel_log_bridge_handler
    assert isinstance(handler, LoggingHandler)
    provider = handler._logger_provider
    assert isinstance(provider, LoggerProvider)
    assert provider.resource.attributes[SERVICE_NAME] == "omni-server"


def test_attach_log_bridge_covers_non_propagating_loggers_without_duplication(
    monkeypatch: pytest.MonkeyPatch,
    reset_log_state: None,
) -> None:
    """
    Non-propagating loggers (such as ``omnigent`` under CLI diagnostics or
    ``uvicorn.access`` after ``dictConfig``) receive the bridge handler once,
    while propagating loggers flow through root without double export.
    """
    exporter = InMemoryLogRecordExporter()
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")
    monkeypatch.delenv("OTEL_LOGS_EXPORTER", raising=False)
    monkeypatch.setenv("OTEL_METRICS_EXPORTER", "none")
    monkeypatch.setenv("OTEL_SERVICE_NAME", "ambient-override")
    monkeypatch.setattr(telemetry, "_initialized", False)
    monkeypatch.setattr(telemetry, "_metrics_initialized", False)
    monkeypatch.setattr(telemetry, "_init_otel_traces", lambda *_args: None)
    monkeypatch.setattr(telemetry, "_create_otlp_log_exporter", lambda: exporter)

    omnigent_logger = logging.getLogger("omnigent")
    ui_sdk_logger = logging.getLogger("omnigent_ui_sdk")
    uvicorn_logger = logging.getLogger("uvicorn")
    uvicorn_error = logging.getLogger("uvicorn.error")
    uvicorn_access = logging.getLogger("uvicorn.access")
    root_logger = logging.getLogger()

    saved = [
        (logger, logger.propagate, logger.level)
        for logger in (
            root_logger,
            omnigent_logger,
            ui_sdk_logger,
            uvicorn_logger,
            uvicorn_error,
            uvicorn_access,
        )
    ]
    try:
        root_logger.setLevel(logging.INFO)
        omnigent_logger.setLevel(logging.INFO)
        omnigent_logger.propagate = False
        ui_sdk_logger.setLevel(logging.INFO)
        ui_sdk_logger.propagate = False
        uvicorn_logger.setLevel(logging.INFO)
        uvicorn_logger.propagate = False
        uvicorn_error.setLevel(logging.INFO)
        uvicorn_error.propagate = True
        uvicorn_access.setLevel(logging.INFO)
        uvicorn_access.propagate = False

        telemetry.init("omni-server")
        # Immediately after init(), non-propagating package loggers already export.
        logging.getLogger("omnigent.server.early").info("omnigent-early-record")
        logging.getLogger("omnigent_ui_sdk.early").info("ui-sdk-early-record")

        # Re-attaching after uvicorn's dictConfig covers uvicorn.* without duplicates.
        telemetry.attach_log_bridge(("omnigent", "uvicorn", "uvicorn.error", "uvicorn.access"))

        logging.getLogger("omnigent.server.test").info("omnigent-record")
        uvicorn_error.info("uvicorn-error-via-parent")
        uvicorn_access.info("uvicorn-access-record")
        logging.getLogger("thirdparty.test").info("root-record")

        # Flipping propagate back to True detaches the logger-level bridge so root exports once.
        uvicorn_access.propagate = True
        telemetry.attach_log_bridge(("uvicorn.access",))
        uvicorn_access.info("uvicorn-access-propagating")

        handler = telemetry._otel_log_bridge_handler
        assert isinstance(handler, LoggingHandler)
        provider = handler._logger_provider
        assert isinstance(provider, LoggerProvider)
        provider.force_flush()
    finally:
        for logger, propagate, level in saved:
            logger.propagate = propagate
            logger.setLevel(level)

    exported = [
        (record.resource.attributes.get(SERVICE_NAME), record.log_record.body)
        for record in exporter.get_finished_logs()
    ]
    for body in (
        "omnigent-early-record",
        "ui-sdk-early-record",
        "omnigent-record",
        "uvicorn-error-via-parent",
        "uvicorn-access-record",
        "root-record",
        "uvicorn-access-propagating",
    ):
        matches = [row for row in exported if row[1] == body]
        assert matches == [("omni-server", body)], (
            f"expected exactly one omni-server record for {body!r}, got {matches!r}"
        )


def test_attach_log_bridge_noop_when_logs_disabled(
    monkeypatch: pytest.MonkeyPatch,
    reset_log_state: None,
) -> None:
    """``attach_log_bridge`` attaches nothing when OTel log export is inactive."""
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.setenv("OTEL_LOGS_EXPORTER", "none")

    target = logging.getLogger("uvicorn.access")
    previous_propagate = target.propagate
    try:
        target.propagate = False
        telemetry._init_otel_logs("omni-server")
        telemetry.attach_log_bridge(("uvicorn.access",))
        assert all(h.get_name() != _BRIDGE_NAME for h in logging.getLogger().handlers)
        assert all(h.get_name() != _BRIDGE_NAME for h in target.handlers)
    finally:
        target.propagate = previous_propagate


def test_configure_process_logging_preserves_otel_log_bridge(
    monkeypatch: pytest.MonkeyPatch,
    reset_log_state: None,
    tmp_path: Path,
) -> None:
    """
    ``configure_process_logging(..., force=True)`` resets root handlers via
    ``basicConfig(force=True)``; it must restore the OTel log bridge on root
    and attach it to non-propagating configured loggers.
    """
    exporter = InMemoryLogRecordExporter()
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")
    monkeypatch.delenv("OTEL_LOGS_EXPORTER", raising=False)
    monkeypatch.setenv("OTEL_METRICS_EXPORTER", "none")
    monkeypatch.setattr(telemetry, "_initialized", False)
    monkeypatch.setattr(telemetry, "_metrics_initialized", False)
    monkeypatch.setattr(telemetry, "_init_otel_traces", lambda *_args: None)
    monkeypatch.setattr(telemetry, "_create_otlp_log_exporter", lambda: exporter)

    root_logger = logging.getLogger()
    uvicorn_access = logging.getLogger("uvicorn.access")
    saved_root_handlers = list(root_logger.handlers)
    saved_root_level = root_logger.level
    saved_access_handlers = list(uvicorn_access.handlers)
    saved_access_propagate = uvicorn_access.propagate
    saved_access_level = uvicorn_access.level

    try:
        uvicorn_access.propagate = False
        telemetry.init("omni-server")
        configure_process_logging(
            "server",
            log_path=tmp_path / "server.log",
            logger_names=("uvicorn.access",),
            force=True,
            log_to_stderr=False,
        )

        logging.getLogger("thirdparty.after_force").info("after-force-root")
        uvicorn_access.info("after-force-access")

        handler = telemetry._otel_log_bridge_handler
        assert isinstance(handler, LoggingHandler)
        provider = handler._logger_provider
        assert isinstance(provider, LoggerProvider)
        provider.force_flush()
    finally:
        for handler in list(root_logger.handlers):
            root_logger.removeHandler(handler)
            if handler not in saved_root_handlers and handler.get_name() != _BRIDGE_NAME:
                handler.close()
        for handler in saved_root_handlers:
            root_logger.addHandler(handler)
        root_logger.setLevel(saved_root_level)
        for handler in list(uvicorn_access.handlers):
            uvicorn_access.removeHandler(handler)
            if handler not in saved_access_handlers and handler.get_name() != _BRIDGE_NAME:
                handler.close()
        for handler in saved_access_handlers:
            uvicorn_access.addHandler(handler)
        uvicorn_access.propagate = saved_access_propagate
        uvicorn_access.setLevel(saved_access_level)

    bodies = [
        (record.resource.attributes.get(SERVICE_NAME), record.log_record.body)
        for record in exporter.get_finished_logs()
    ]
    assert ("omni-server", "after-force-root") in bodies
    assert ("omni-server", "after-force-access") in bodies


# ── Server-startup seam (live OTLP/HTTP export) ─────────


class _OtlpLogsReceiver:
    """Minimal local OTLP/HTTP receiver recording exported log records."""

    def __init__(self) -> None:
        self._records: list[dict[str, str]] = []
        self._lock = threading.Lock()
        self.port = find_free_port()
        receiver = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length)
                if self.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                if self.path == "/v1/logs":
                    receiver._record_logs(body)
                self.send_response(200)
                self.send_header("Content-Type", "application/x-protobuf")
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _record_logs(self, body: bytes) -> None:
        request = ExportLogsServiceRequest()
        request.ParseFromString(body)
        rows: list[dict[str, str]] = []
        for resource_logs in request.resource_logs:
            service = next(
                (
                    attr.value.string_value
                    for attr in resource_logs.resource.attributes
                    if attr.key == SERVICE_NAME
                ),
                "",
            )
            for scope_logs in resource_logs.scope_logs:
                for log_record in scope_logs.log_records:
                    rows.append(
                        {
                            "service": service,
                            "scope": scope_logs.scope.name,
                            "severity": log_record.severity_text,
                            "body": log_record.body.string_value,
                        }
                    )
        with self._lock:
            self._records.extend(rows)

    def snapshot(self) -> list[dict[str, str]]:
        with self._lock:
            return list(self._records)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def test_server_startup_exports_info_logs_over_otlp_http(tmp_path: Path) -> None:
    """
    A server started through the real CLI entrypoint (``setup_cli_logging`` ->
    ``telemetry.init("omni-server")`` -> ``configure_process_logging`` ->
    ``uvicorn.Config``) exports INFO+ request and server log records over
    OTLP/HTTP with ``service.name=omni-server``.
    """
    receiver = _OtlpLogsReceiver()
    probe_path = "/health?probe=otel-log-check"
    try:
        server_env: dict[str, str | None] = {
            "OMNIGENT_TELEMETRY_ENABLED": "1",
            "OTEL_EXPORTER_OTLP_ENDPOINT": receiver.endpoint,
            "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
            "OTEL_LOGS_EXPORTER": "otlp",
            "OTEL_METRICS_EXPORTER": "none",
            "OTEL_SERVICE_NAME": "should-not-override-omni-server",
            "OTEL_BLRP_SCHEDULE_DELAY": "100",
            "OTEL_BSP_SCHEDULE_DELAY": "200",
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
        }
        with (
            isolated_local_server(tmp_path / "srv", env=server_env) as base_url,
            httpx.Client(base_url=base_url, trust_env=False) as client,
        ):
            resp = client.get(probe_path, timeout=5.0)
            assert resp.status_code == 200

            poll_until(
                lambda: (
                    any(
                        row["scope"] == "uvicorn.access" and probe_path in row["body"]
                        for row in receiver.snapshot()
                    )
                    and any(row["scope"].startswith("omnigent.") for row in receiver.snapshot())
                ),
                timeout_s=20.0,
                interval_s=0.2,
            )

        records = receiver.snapshot()
        assert records, "expected OTLP log records from omnigent server"
        assert {row["service"] for row in records} == {"omni-server"}, (
            f"expected every server log record to carry service.name=omni-server, got {records!r}"
        )
        probe_records = [
            row
            for row in records
            if row["scope"] == "uvicorn.access"
            and probe_path in row["body"]
            and row["severity"] == "INFO"
        ]
        assert len(probe_records) == 1, (
            f"expected exactly one INFO uvicorn.access record for {probe_path!r}, "
            f"got {probe_records!r}"
        )
        omnigent_info = [
            row
            for row in records
            if row["scope"].startswith("omnigent.") and row["severity"] == "INFO"
        ]
        assert omnigent_info, (
            f"expected at least one INFO omnigent.* record exported over OTLP, got {records!r}"
        )
    finally:
        receiver.close()


@pytest.fixture
def no_export_filter() -> Iterator[None]:
    """Clear the session export filter a test installs."""
    yield
    telemetry.set_session_export_filter(None)


def test_init_otel_logs_drops_an_excluded_sessions_records(
    monkeypatch: pytest.MonkeyPatch, reset_log_state: None, no_export_filter: None
) -> None:
    """The bridge binds each record to its session and the export filter drops excluded ones."""
    from omnigent.debug_logging import current_session_id_scope

    exporter = InMemoryLogRecordExporter()
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://otlp.example.test")
    monkeypatch.delenv("OTEL_LOGS_EXPORTER", raising=False)
    monkeypatch.setattr(telemetry, "_create_otlp_log_exporter", lambda: exporter)
    telemetry._init_otel_logs()
    telemetry.set_session_export_filter(lambda session_id: session_id == "conv_excluded")
    handler = next(h for h in logging.getLogger().handlers if h.get_name() == _BRIDGE_NAME)
    emitting = logging.getLogger("tests.runtime.export_filter")
    emitting.setLevel(logging.INFO)

    emitting.info("explicit excluded", extra={"session_id": "conv_excluded"})
    with current_session_id_scope("conv_excluded"):
        emitting.info("bound excluded")
    with current_session_id_scope("conv_included"):
        emitting.info("bound included")
    emitting.info("no session")
    handler._logger_provider.force_flush()  # type: ignore[attr-defined]

    assert [record.log_record.body for record in exporter.get_finished_logs()] == [
        "bound included",
        "no session",
    ]


def test_init_otel_traces_drops_an_excluded_sessions_spans(
    monkeypatch: pytest.MonkeyPatch, no_export_filter: None
) -> None:
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    installed: list[TracerProvider] = []
    monkeypatch.setattr(telemetry, "_create_otlp_span_exporter", lambda: exporter)
    monkeypatch.setattr(otel_trace, "set_tracer_provider", installed.append)
    telemetry._init_otel_traces("http://otlp.example.test")
    telemetry.set_session_export_filter(lambda session_id: session_id == "conv_excluded")
    tracer = installed[0].get_tracer("tests.runtime.export_filter")

    tracer.start_span("excluded", attributes={"session.id": "conv_excluded"}).end()
    tracer.start_span("included", attributes={"session.id": "conv_included"}).end()
    installed[0].force_flush()

    assert [span.name for span in exporter.get_finished_spans()] == ["included"]
    installed[0].shutdown()
