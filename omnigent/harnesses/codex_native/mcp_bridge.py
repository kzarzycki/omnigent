"""Start the shared MCP bridge with optional diagnostics before its imports."""

from __future__ import annotations

from omnigent.native.mcp_startup_trace import trace


def main(argv: list[str] | None = None) -> None:
    """Run the bridge and record failures without including their messages."""
    trace.start()
    try:
        from omnigent.harnesses.native_mcp_server import main as bridge_main

        trace.record("imports_done")
        bridge_main(argv)
    except BaseException:
        trace.record("process_failed")
        raise
    finally:
        trace.record("process_exit")


if __name__ == "__main__":
    main()
