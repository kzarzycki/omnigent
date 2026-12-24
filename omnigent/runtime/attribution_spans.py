"""
Latency-attribution spans for native session bootstrap and prompt injection.

Attributes are limited to harness, session id, outcome, retry counts and a few
fixed labels. Exceptions are recorded by type only: their messages can quote the
terminal pane, which holds prompt text.

A :func:`span` opens a tree; :func:`child_span` and :func:`traced` record only
inside one, so shared helpers stay silent on their other call paths. Both
follow ``asyncio.to_thread`` through its copied context. Every helper is a no-op
when telemetry is off.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, TypeVar, cast

from omnigent.runtime import telemetry

_Function = TypeVar("_Function", bound=Callable[..., Any])

# The enclosing tree's root span and the current attribution span.
_root: contextvars.ContextVar[AttributionSpan | None] = contextvars.ContextVar(
    "omnigent_attribution_root", default=None
)
_current: contextvars.ContextVar[AttributionSpan | None] = contextvars.ContextVar(
    "omnigent_attribution_current", default=None
)
_phases: contextvars.ContextVar[_Phases | None] = contextvars.ContextVar(
    "omnigent_attribution_phases", default=None
)


class AttributionSpan:
    """One attribution span; a silent stand-in when nothing is recorded."""

    def __init__(self, otel_span: Any = None) -> None:
        self.otel_span = otel_span
        self._outcome = "ok"

    def set(
        self,
        *,
        harness: str | None = None,
        session_id: str | None = None,
        outcome: str | None = None,
        retries: int | None = None,
        stage: str | None = None,
        error_type: str | None = None,
    ) -> None:
        """Set whichever of the allowed attributes are given."""
        if outcome is not None:
            self._outcome = outcome
        if self.otel_span is None:
            return
        given = {
            "omnigent.harness": harness,
            "session.id": session_id,
            "omnigent.retries": retries,
            "omnigent.stage": stage,
            "error.type": error_type,
        }
        for key, value in given.items():
            if value is not None:
                self.otel_span.set_attribute(key, value)

    def failed(self, error: BaseException) -> None:
        """Record *error* by type, never by message."""
        cancelled = isinstance(error, asyncio.CancelledError)
        self.set(outcome="cancelled" if cancelled else "error", error_type=type(error).__name__)

    def end(self) -> None:
        """Stamp the outcome and end the span; later calls do nothing."""
        if self.otel_span is None:
            return
        self.otel_span.set_attribute("omnigent.outcome", self._outcome)
        self.otel_span.end()
        self.otel_span = None


def _start(name: str, *, start_time: int | None = None, **attributes: Any) -> AttributionSpan:
    if not telemetry.telemetry_enabled():
        return AttributionSpan()
    from opentelemetry import trace

    started = AttributionSpan(trace.get_tracer("omnigent").start_span(name, start_time=start_time))
    started.set(**attributes)
    return started


@contextmanager
def _as_current(started: AttributionSpan) -> Iterator[AttributionSpan]:
    """Make *started* the parent of spans opened in this block, then end it."""
    token = _current.set(started)
    try:
        if started.otel_span is None:
            yield started
            return
        from opentelemetry import trace

        with trace.use_span(
            started.otel_span, record_exception=False, set_status_on_exception=False
        ):
            yield started
    except GeneratorExit:
        raise
    except BaseException as error:
        started.failed(error)
        raise
    finally:
        _current.reset(token)
        started.end()


@contextmanager
def span(name: str, **attributes: Any) -> Iterator[AttributionSpan]:
    """Open a span that starts (or continues) an attribution tree."""
    with _as_current(_start(name, **attributes)) as started:
        token = _root.set(_root.get() or started)
        try:
            yield started
        finally:
            _root.reset(token)


@contextmanager
def child_span(name: str, **attributes: Any) -> Iterator[AttributionSpan]:
    """Open a span only when an attribution tree is already open."""
    if _root.get() is None:
        yield AttributionSpan()
        return
    with _as_current(_start(name, **attributes)) as started:
        yield started


def start_child(name: str, **attributes: Any) -> AttributionSpan:
    """
    Start a child span the caller ends, without making it anyone's parent.

    For a wait that is over part-way through a block, such as taking a lock.
    """
    if _root.get() is None:
        return AttributionSpan()
    return _start(name, **attributes)


def record_since(name: str, start_time_ns: int, **attributes: Any) -> None:
    """Record a span for work that began at *start_time_ns* and ends now."""
    _start(name, start_time=start_time_ns, **attributes).end()


def traced(name: str, **attributes: Any) -> Callable[[_Function], _Function]:
    """Run the decorated function in a :func:`child_span`."""

    def decorate(function: _Function) -> _Function:
        if inspect.iscoroutinefunction(function):

            @functools.wraps(function)
            async def run_async(*args: Any, **kwargs: Any) -> Any:
                with child_span(name, **attributes):
                    return await function(*args, **kwargs)

            return cast(_Function, run_async)

        @functools.wraps(function)
        def run(*args: Any, **kwargs: Any) -> Any:
            with child_span(name, **attributes):
                return function(*args, **kwargs)

        return cast(_Function, run)

    return decorate


def annotate(**attributes: Any) -> None:
    """Set attributes on the current attribution span, if any."""
    current = _current.get()
    if current is not None:
        current.set(**attributes)


def annotate_root(**attributes: Any) -> None:
    """Set attributes on the enclosing tree's root span, if any."""
    root = _root.get()
    if root is not None:
        root.set(**attributes)


class _Phases:
    """Back-to-back sibling spans splitting one long function."""

    def __init__(self, harness: str, session_id: str | None) -> None:
        self._harness = harness
        self._session_id = session_id
        self.current = AttributionSpan()

    def enter(self, name: str) -> None:
        self.current.end()
        self.current = _start(name, harness=self._harness, session_id=self._session_id)


def phased(harness: str, first_phase: str) -> Callable[[_Function], _Function]:
    """
    Split an async function taking a session id first into phase spans.

    It starts in *first_phase*; :func:`enter_phase` moves to the next one and
    :func:`end_phase` closes the last. An exception fails the open phase.
    """

    def decorate(function: _Function) -> _Function:
        @functools.wraps(function)
        async def run(*args: Any, **kwargs: Any) -> Any:
            session_id = kwargs.get("session_id", args[0] if args else None)
            phases = _Phases(harness, session_id if isinstance(session_id, str) else None)
            phases.enter(first_phase)
            token = _phases.set(phases)
            try:
                return await function(*args, **kwargs)
            except BaseException as error:
                phases.current.failed(error)
                raise
            finally:
                _phases.reset(token)
                phases.current.end()

        return cast(_Function, run)

    return decorate


def enter_phase(name: str) -> None:
    """End the open phase of the enclosing :func:`phased` function and start *name*."""
    phases = _phases.get()
    if phases is not None:
        phases.enter(name)


def end_phase() -> None:
    """End the open phase of the enclosing :func:`phased` function."""
    phases = _phases.get()
    if phases is not None:
        phases.current.end()
