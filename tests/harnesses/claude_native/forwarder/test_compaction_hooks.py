"""Compaction hooks tests for Claude-native forwarding."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

import omnigent.harnesses.claude_native.forwarder as forwarder
from omnigent.harnesses.claude_native.bridge import (
    record_hook_event,
)
from tests.harnesses.claude_native.forwarder._support import (
    _CapturedRequest,
    _get_recorded_request,
    _start_recording_server,
)


@pytest.mark.asyncio
async def test_forwarder_posts_compaction_in_progress_on_precompact_hook(
    tmp_path: Path,
) -> None:
    """
    Claude Code's ``PreCompact`` hook surfaces as ``in_progress``.

    Claude compacts its own context in the terminal (manual ``/compact``
    or automatic overflow); the Omnigent server never runs the compaction for
    a claude-native session. Without forwarding ``PreCompact``, the web
    UI gets no signal while Claude compacts — the gap the user reported
    (the summary flushes in with no "Compacting…" spinner). The
    forwarder maps it to ``external_compaction_status: in_progress`` so
    Omnigent can publish the spinner SSE.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text("", encoding="utf-8")
    # SessionStart (no source) populates transcript_path so the forwarder
    # enters its loop; it is NOT a compaction edge and must NOT post.
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "claude-session",
            "transcript_path": str(transcript_path),
        },
    )
    record_hook_event(
        bridge_dir,
        {"hook_event_name": "PreCompact", "session_id": "claude-session"},
    )
    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        request = await _get_recorded_request(server)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    # First POST is the compaction in_progress — the plain SessionStart
    # before it produced no POST (it is not a compaction edge). If this
    # were external_session_status or absent, the spinner would never
    # appear for claude-native compaction.
    assert request["path"] == "/v1/sessions/conv_abc/events"
    assert request["body"] == {
        "type": "external_compaction_status",
        "data": {"status": "in_progress"},
    }


@pytest.mark.asyncio
async def test_compact_refusal_in_progress_precedes_failed_same_poll(
    tmp_path: Path,
) -> None:
    """
    A same-poll ``/compact`` refusal posts ``in_progress`` BEFORE ``failed``.

    Regression for the stranded spinner: the ``PreCompact`` hook (→
    ``in_progress``, which raises the spinner) is forwarded AFTER transcript
    items each poll, and Claude writes the refusal (transcript) and the
    ``PreCompact`` (hook) close enough to land in one poll. If the dismissal
    fired during the transcript phase it would clear nothing, then the hook
    would raise a spinner that never clears. The dismissal is deferred to
    after the hook phase, so the ordered posts are ``in_progress`` then
    ``failed`` — a net-dismissed spinner.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    # The two records Claude writes for a declined /compact: the command echo
    # and the standalone refusal stdout.
    transcript_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "compact-cmd",
                        "message": {
                            "role": "user",
                            "content": (
                                "<command-name>/compact</command-name>\n<command-args></command-args>"
                            ),
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "system",
                        "subtype": "local_command",
                        "uuid": "compact-stdout",
                        "isMeta": False,
                        "content": (
                            "<local-command-stdout>Not enough messages to compact."
                            "</local-command-stdout>"
                        ),
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "claude-session",
            "transcript_path": str(transcript_path),
        },
    )
    record_hook_event(
        bridge_dir,
        {"hook_event_name": "PreCompact", "session_id": "claude-session"},
    )
    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        # Collect compaction-status posts until both edges are seen.
        statuses: list[str] = []
        deadline = asyncio.get_running_loop().time() + 5.0
        while "failed" not in statuses and asyncio.get_running_loop().time() < deadline:
            request = await _get_recorded_request(server)
            if request["body"].get("type") == "external_compaction_status":
                statuses.append(request["body"]["data"]["status"])
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    # in_progress (spinner raised by the hook) must land before failed
    # (the deferred dismissal), so the net effect is a dismissed spinner.
    assert statuses == ["in_progress", "failed"], (
        f"expected in_progress then failed, got {statuses!r}"
    )


@pytest.mark.asyncio
async def test_forwarder_posts_compaction_completed_on_compact_session_start(
    tmp_path: Path,
) -> None:
    """
    Post-compaction ``SessionStart source=compact`` surfaces as ``completed``.

    Claude Code has no dedicated post-compaction hook; it resumes on the
    freshly-compacted context with a ``SessionStart`` whose ``source`` is
    ``"compact"``. The forwarder maps exactly that source to
    ``external_compaction_status: completed`` so the web UI upgrades the
    spinner to the permanent "Conversation compacted" marker. Other
    SessionStart sources (startup/resume/clear) are not compaction and
    must not post this.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text("", encoding="utf-8")
    # Initial SessionStart enters the loop (not a compaction edge).
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "claude-session",
            "transcript_path": str(transcript_path),
        },
    )
    # Post-compaction SessionStart — the completion signal.
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "source": "compact",
            "session_id": "claude-session",
        },
    )
    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        request = await _get_recorded_request(server)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    # First (and only) POST is compaction completed. If the source check
    # regressed (e.g. firing for every SessionStart), startup/resume would
    # spuriously emit completed and flicker the UI marker.
    assert request["path"] == "/v1/sessions/conv_abc/events"
    assert request["body"] == {
        "type": "external_compaction_status",
        "data": {"status": "completed"},
    }


@pytest.mark.asyncio
async def test_forwarder_does_not_post_compaction_on_non_compact_session_start(
    tmp_path: Path,
) -> None:
    """
    A non-compact ``SessionStart`` (``source=startup``) emits no compaction.

    Guards the source check specifically: only ``source == "compact"``
    is the completion signal. A regression that fired on any
    SessionStart — or used ``source is not None`` instead of
    ``== "compact"`` — would spuriously flash the "Conversation
    compacted" marker on every startup/resume. We record a
    ``startup`` SessionStart followed by ``StopFailure``; because records
    are processed in order, a spurious compaction POST would land BEFORE
    the ``StopFailure`` → failed POST, so asserting the first POST is the
    failed status proves the startup SessionStart emitted nothing.
    (``StopFailure`` is used as the anchor because ``Stop`` no longer
    posts a status — idle now comes from PTY pane activity.)
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text("", encoding="utf-8")
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "source": "startup",
            "session_id": "claude-session",
            "transcript_path": str(transcript_path),
        },
    )
    record_hook_event(
        bridge_dir,
        {"hook_event_name": "StopFailure", "session_id": "claude-session"},
    )
    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        request = await _get_recorded_request(server)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    # The first POST is the StopFailure→failed status, NOT a compaction
    # event: the preceding startup SessionStart produced nothing. If this
    # body were external_compaction_status, the source check regressed.
    assert request["path"] == "/v1/sessions/conv_abc/events"
    context = request["body"]["data"].pop("failure_context")
    assert context["native_hook_event"] == "StopFailure"
    assert request["body"] == {
        "type": "external_session_status",
        "data": {"status": "failed"},
    }


async def _run_dismiss_stranded_spinner(
    *,
    bridge_dir: Path,
    seq: int,
    status: int = 200,
) -> list[_CapturedRequest]:
    """
    Drive ``_maybe_dismiss_stranded_compaction_spinner`` against a mock AP.

    :param bridge_dir: Bridge dir holding the compaction state.
    :param seq: The refused compaction's ``PreCompact`` seq to dismiss.
    :param status: HTTP status the mock endpoint returns.
    :returns: Every request the helper issued, in order.
    """
    captured: list[_CapturedRequest] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record the request and return a canned response."""
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        captured.append(_CapturedRequest(method=request.method, path=request.url.path, body=body))
        return httpx.Response(status, json={"queued": False})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        await forwarder._maybe_dismiss_stranded_compaction_spinner(
            client, session_id="conv_x", bridge_dir=bridge_dir, seq=seq
        )
    return captured


async def test_compact_refusal_dismisses_stranded_spinner(tmp_path: Path) -> None:
    """
    A ``/compact`` refusal posts ``failed`` and drops the refused token.

    Claude fired ``PreCompact`` (raising the spinner) but declined to
    compact, so no completion signal follows. The forwarder must dismiss
    the "Compacting…" spinner with ``external_compaction_status: failed``
    and clear the dangling ``PreCompact`` token for that seq.
    """
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    await forwarder._note_precompact(
        bridge_dir, claude_session_id="claude-1", transcript_path="/t/session.jsonl"
    )
    seq = forwarder._read_compaction_state(bridge_dir).pending.seq

    captured = await _run_dismiss_stranded_spinner(bridge_dir=bridge_dir, seq=seq)

    assert captured == [
        _CapturedRequest(
            method="POST",
            path="/v1/sessions/conv_x/events",
            body={"type": "external_compaction_status", "data": {"status": "failed"}},
        )
    ], f"expected one failed compaction-status POST, got {captured!r}"
    # Dangling token cleared so a later genuine compaction reconciles cleanly.
    assert forwarder._read_compaction_state(bridge_dir).pending is None


async def test_compact_refusal_without_pending_token_no_ops(tmp_path: Path) -> None:
    """
    A refusal whose ``PreCompact`` was missed posts nothing.

    No pending token means the ``PreCompact`` was never observed, so no
    spinner is up and a ``failed`` post would be spurious.
    """
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()

    captured = await _run_dismiss_stranded_spinner(bridge_dir=bridge_dir, seq=1)

    assert captured == [], f"expected no POST without a pending token, got {captured!r}"


async def test_compact_refusal_does_not_dismiss_a_different_compaction(tmp_path: Path) -> None:
    """
    A stale refusal seq never dismisses a later genuine compaction's token.

    Regression for the flag-leak hazard: a refusal armed for seq N must not
    fire against a fresh seq N+1 minted by a subsequent real ``/compact`` —
    doing so would clear that live spinner and discard its boundary token.
    """
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    # A genuine, later compaction is pending (seq 1); the refusal we're
    # flushing was armed for a missed earlier compaction (seq 0).
    await forwarder._note_precompact(
        bridge_dir, claude_session_id="claude-1", transcript_path="/t/session.jsonl"
    )
    live_seq = forwarder._read_compaction_state(bridge_dir).pending.seq

    captured = await _run_dismiss_stranded_spinner(bridge_dir=bridge_dir, seq=live_seq - 1)

    assert captured == [], f"a stale refusal seq must post nothing, got {captured!r}"
    # The genuine compaction's token is untouched.
    assert forwarder._read_compaction_state(bridge_dir).pending.seq == live_seq


async def test_compact_refusal_swallows_post_failure(tmp_path: Path) -> None:
    """A failed dismissal POST is best-effort — attempted, logged, never raised."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    await forwarder._note_precompact(
        bridge_dir, claude_session_id="claude-1", transcript_path="/t/session.jsonl"
    )
    seq = forwarder._read_compaction_state(bridge_dir).pending.seq

    captured = await _run_dismiss_stranded_spinner(bridge_dir=bridge_dir, seq=seq, status=503)

    # Attempted once, the 503 swallowed. The token is still cleared (the
    # spinner-owning PreCompact will never complete regardless).
    assert len(captured) == 1
    assert captured[0].method == "POST"
    assert forwarder._read_compaction_state(bridge_dir).pending is None


def _stop_record(*, recorded_at: float | None, session: str = "claude-1", name: str = "Stop"):
    """Build the minimal hook record the turn-boundary dismissal reads."""
    from types import SimpleNamespace

    return SimpleNamespace(
        recorded_at=recorded_at, claude_session_id=session, event_name=name, transcript_path=None
    )


async def _run_turn_boundary_dismiss(bridge_dir: Path, record: object) -> list[_CapturedRequest]:
    """Drive the turn-boundary dismissal against a mock AP; return its POSTs."""
    captured: list[_CapturedRequest] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record the request and return a canned response."""
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        captured.append(_CapturedRequest(method=request.method, path=request.url.path, body=body))
        return httpx.Response(200, json={"queued": False})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:
        await forwarder._dismiss_stranded_precompact_at_turn_boundary(
            client,
            session_id="conv_x",
            bridge_dir=bridge_dir,
            record=record,  # type: ignore[arg-type]
        )
    return captured


@pytest.mark.parametrize("event_name", ["Stop", "StopFailure", "UserPromptSubmit"])
async def test_turn_boundary_after_precompact_dismisses_stranded_token(
    tmp_path: Path, event_name: str
) -> None:
    """A turn boundary recorded after a PreCompact that never compacted posts failed."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    await forwarder._note_precompact(
        bridge_dir, claude_session_id="claude-1", transcript_path=None, recorded_at=100.0
    )

    captured = await _run_turn_boundary_dismiss(
        bridge_dir, _stop_record(recorded_at=103.0, name=event_name)
    )

    assert [c.body for c in captured] == [
        {"type": "external_compaction_status", "data": {"status": "failed"}}
    ]
    assert forwarder._read_compaction_state(bridge_dir).pending is None


async def test_turn_boundary_not_after_precompact_keeps_pending(tmp_path: Path) -> None:
    """A Stop recorded at or before the PreCompact (a prior turn's) must not dismiss."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    await forwarder._note_precompact(
        bridge_dir, claude_session_id="claude-1", transcript_path=None, recorded_at=100.0
    )

    for at in (99.0, 100.0):
        captured = await _run_turn_boundary_dismiss(bridge_dir, _stop_record(recorded_at=at))
        assert captured == []
    assert forwarder._read_compaction_state(bridge_dir).pending is not None


async def test_turn_boundary_after_completed_compaction_posts_nothing(tmp_path: Path) -> None:
    """A genuine compaction already persisted (token consumed) is never reported failed."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    await forwarder._note_precompact(
        bridge_dir, claude_session_id="claude-1", transcript_path=None, recorded_at=100.0
    )
    seq = forwarder._read_compaction_state(bridge_dir).pending.seq
    # The transcript isCompactSummary / SessionStart(compact) path consumed it first.
    await forwarder._mark_compaction_persisted(bridge_dir, seq, expect_completion_ack=True)

    captured = await _run_turn_boundary_dismiss(bridge_dir, _stop_record(recorded_at=103.0))

    assert captured == []
    state = forwarder._read_compaction_state(bridge_dir)
    assert seq in state.persisted_seqs


async def test_turn_boundary_ignores_other_session_and_undated_token(tmp_path: Path) -> None:
    """A different Claude session's Stop, or an undated token, is left alone."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    await forwarder._note_precompact(
        bridge_dir, claude_session_id="claude-1", transcript_path=None, recorded_at=100.0
    )
    assert (
        await _run_turn_boundary_dismiss(
            bridge_dir, _stop_record(recorded_at=103.0, session="other")
        )
        == []
    )
    await forwarder._note_precompact(
        bridge_dir, claude_session_id="claude-1", transcript_path=None
    )
    assert await _run_turn_boundary_dismiss(bridge_dir, _stop_record(recorded_at=999.0)) == []
    assert forwarder._read_compaction_state(bridge_dir).pending is not None


async def _collect_posts(
    bridge_dir: Path, *, until: tuple[str, str], wait_s: float = 8.0
) -> list[tuple[str, str]]:
    """
    Run the forwarder and collect ``(event type, status)`` posts until ``until`` arrives.

    Waiting for the turn-boundary's own post (e.g. the ``idle`` edge) proves the
    boundary hook was fully processed before the forwarder is cancelled.
    """
    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    posts: list[tuple[str, str]] = []
    try:
        deadline = asyncio.get_running_loop().time() + wait_s
        while until not in posts and asyncio.get_running_loop().time() < deadline:
            request = await _get_recorded_request(server)
            body = request["body"]
            posts.append((body.get("type", ""), body.get("data", {}).get("status", "")))
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)
    return posts


def _compaction_statuses(posts: list[tuple[str, str]]) -> list[str]:
    """Return only the compaction-status values from collected posts."""
    return [s for t, s in posts if t == "external_compaction_status"]


def _seed_precompact(bridge_dir: Path, tmp_path: Path, boundary: dict[str, str]) -> None:
    """Record SessionStart, an auto PreCompact, then the given boundary hook(s)."""
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text("", encoding="utf-8")
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "claude-session",
            "transcript_path": str(transcript_path),
        },
    )
    record_hook_event(
        bridge_dir,
        {"hook_event_name": "PreCompact", "trigger": "auto", "session_id": "claude-session"},
    )
    record_hook_event(bridge_dir, {"session_id": "claude-session", **boundary})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("boundary", "until"),
    [
        ({"hook_event_name": "Stop"}, ("external_session_status", "idle")),
        ({"hook_event_name": "StopFailure"}, ("external_session_status", "failed")),
        ({"hook_event_name": "UserPromptSubmit"}, ("external_compaction_status", "failed")),
    ],
)
async def test_auto_precompact_then_turn_boundary_without_compaction_clears_spinner(
    tmp_path: Path, boundary: dict[str, str], until: tuple[str, str]
) -> None:
    """PreCompact(auto) then Stop/StopFailure/UserPromptSubmit with no compaction posts failed."""
    bridge_dir = tmp_path / "bridge"
    _seed_precompact(bridge_dir, tmp_path, boundary)

    posts = await _collect_posts(bridge_dir, until=until)

    assert _compaction_statuses(posts) == ["in_progress", "failed"], posts
    assert forwarder._read_compaction_state(bridge_dir).pending is None


def _held_stop_dismissal(tmp_path: Path, dedupe: object) -> list[_CapturedRequest]:
    """Run the turn-boundary dismissal for a dated pending token with the given dedupe."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    asyncio.run(
        forwarder._note_precompact(
            bridge_dir, claude_session_id="claude-1", transcript_path=None, recorded_at=100.0
        )
    )
    record = _stop_record(recorded_at=103.0)
    captured: list[_CapturedRequest] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record the request and return a canned response."""
        captured.append(_CapturedRequest(method=request.method, path=request.url.path, body=None))
        return httpx.Response(200, json={"queued": False})

    async def _run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://ap"
        ) as client:
            await forwarder._dismiss_stranded_precompact_at_turn_boundary(
                client,
                session_id="conv_x",
                bridge_dir=bridge_dir,
                record=record,  # type: ignore[arg-type]
                dedupe=dedupe,  # type: ignore[arg-type]
            )

    asyncio.run(_run())
    assert forwarder._read_compaction_state(bridge_dir).pending is not None
    return captured


def test_turn_boundary_keeps_token_whose_boundary_persist_is_retrying(tmp_path: Path) -> None:
    """A Stop in the same poll as a held (retrying) summary persist must not drop the token."""
    dedupe = forwarder._ForwardDedupeState()
    dedupe.compaction_held_seq = 1
    assert _held_stop_dismissal(tmp_path, dedupe) == []


def test_turn_boundary_keeps_token_when_transcript_unreadable(tmp_path: Path) -> None:
    """A hooks-only poll (transcript unusable) cannot prove no summary exists."""
    dedupe = forwarder._ForwardDedupeState()
    dedupe.transcript_unreadable_poll = True
    assert _held_stop_dismissal(tmp_path, dedupe) == []


_TOOL_CALL_TS = "2026-05-27T22:53:13.245Z"  # == 1779922393.245


async def _forward_tool_call_after_precompact(
    tmp_path: Path, *, precompact_at: float
) -> tuple[forwarder._ForwardDedupeState, int]:
    """Forward one mid-turn tool call after a PreCompact; return dedupe and its seq."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "assistant",
                "uuid": "a1",
                "timestamp": _TOOL_CALL_TS,
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {}}
                    ],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    await forwarder._note_precompact(
        bridge_dir,
        claude_session_id="claude-1",
        transcript_path=str(transcript_path),
        recorded_at=precompact_at,
    )
    seq = forwarder._read_compaction_state(bridge_dir).pending.seq
    state = forwarder.TranscriptForwardState(
        transcript_path=transcript_path,
        line_cursor=0,
        byte_offset=0,
        cursor_fingerprint=forwarder._jsonl_cursor_fingerprint(transcript_path, 0),
    )
    dedupe = forwarder._ForwardDedupeState()
    transport = httpx.MockTransport(lambda _request: httpx.Response(202, json={}))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await forwarder._forward_available_items(
            client=client,
            session_id="conv_x",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            state=state,
            retry_tracker=forwarder._PostRetryTracker(),
            dedupe=dedupe,
        )
    return dedupe, seq


async def test_tool_call_after_precompact_queues_stranded_spinner_dismissal(
    tmp_path: Path,
) -> None:
    """
    A tool call written after a PreCompact proves no compaction is running.

    Claude writes no tool call while it compacts, so a later one means the
    compaction was declined or aborted mid-turn. Without a dismissal the
    "Compacting conversation..." banner ticks beside live tool calls until
    the turn ends.
    """
    dedupe, seq = await _forward_tool_call_after_precompact(
        tmp_path, precompact_at=1779922393.245 - 30
    )

    assert dedupe.pending_compaction_dismiss_seq == seq


async def test_tool_call_before_precompact_keeps_the_pending_compaction(
    tmp_path: Path,
) -> None:
    """A tool call older than the PreCompact (replayed history) dismisses nothing."""
    dedupe, _seq = await _forward_tool_call_after_precompact(
        tmp_path, precompact_at=1779922393.245 + 30
    )

    assert dedupe.pending_compaction_dismiss_seq is None
