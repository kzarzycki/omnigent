"""The Omnigent server's own OpenTelemetry setup, shared by every launcher.

``omnigent server`` and the deploy entrypoints (Docker image, Databricks app)
all call :func:`setup_server_telemetry` at startup, and
:class:`omnigent.server.graceful_shutdown.ShutdownSignalingServer` calls
:func:`attach_server_log_bridge` again once uvicorn has applied its logging
config, so no launcher can export under another name or skip a step.
"""

from __future__ import annotations

SERVER_SERVICE_NAME = "omni-server"
# Loggers whose records the server exports; uvicorn's stop at their own handlers.
SERVER_LOGGER_NAMES = ("omnigent", "omnigent_ui_sdk", "uvicorn", "uvicorn.error", "uvicorn.access")


def setup_server_telemetry() -> None:
    """
    Start the server's own export: ``omni-server``, without excluded sessions.

    Initializes telemetry as :data:`SERVER_SERVICE_NAME`, drops the spans and
    log records of sessions ``harness_telemetry`` excludes, and attaches the
    log bridge to the server's loggers. A no-op export while telemetry is off.
    """
    from omnigent.runtime import telemetry
    from omnigent.server.harness_telemetry import export_excluded

    telemetry.init(SERVER_SERVICE_NAME)
    telemetry.set_session_export_filter(export_excluded)
    attach_server_log_bridge()


def attach_server_log_bridge() -> None:
    """Attach the OTel log bridge to the server's loggers, e.g. after uvicorn's dictConfig."""
    from omnigent.runtime import telemetry

    telemetry.attach_log_bridge(SERVER_LOGGER_NAMES)
