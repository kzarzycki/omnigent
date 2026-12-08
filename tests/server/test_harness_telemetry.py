"""The server's harness telemetry setting and the launch decision it makes per session."""

from __future__ import annotations

import logging

import httpx
import pytest

from omnigent.host.frames import CAP_HARNESS_TELEMETRY
from omnigent.server.harness_telemetry import harness_telemetry_launch, harness_telemetry_setting
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_PROJECT = "0123456789abcdef0123456789abcd02"
_OTHER_PROJECT = "0123456789abcdef0123456789abcd03"
_CAPS = [CAP_HARNESS_TELEMETRY]


class _Owners:
    """Conversation-store stand-in answering the owner lookup, and the session lookup if given."""

    def __init__(self, owners: dict[str, str], store: SqlAlchemyConversationStore | None = None):
        self.owners = owners
        self.store = store

    def get_session_owner(self, conversation_id: str) -> str | None:
        return self.owners.get(conversation_id)

    def get_conversation(self, conversation_id: str):
        return self.store.get_conversation(conversation_id) if self.store else None


@pytest.fixture
def server_config(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Write the server config YAML the launch decision reads, and its headers env."""
    path = tmp_path / "server.yaml"
    monkeypatch.setenv("OMNIGENT_CONFIG", str(path))
    monkeypatch.setenv("OMNIGENT_HARNESS_TELEMETRY_HEADERS", "x-ingest-token=made-up%2Ctoken")

    def write(text: str) -> None:
        path.write_text(text)

    return write


_SETTING = f"""
harness_telemetry:
  endpoint: https://otlp.example.test/
  exclude:
    users: [excluded@example.test]
    projects: [{_PROJECT}]
    threads: [THREAD]
    repos: [git.example.test/team/private]
    labels: ["omni.role=verifier"]
"""


def test_launch_decision_for_each_exclusion_kind(db_uri: str, server_config) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    thread = store.create_conversation()
    server_config(_SETTING.replace("THREAD", thread.id))
    by_user = store.create_conversation()
    by_project = store.create_conversation(project_id=_PROJECT)
    by_label = store.create_conversation()
    store.set_labels(by_label.id, {"omni.role": "verifier"})
    by_label = store.get_conversation(by_label.id)
    sub_session = store.create_conversation(parent_conversation_id=thread.id)
    owners = _Owners({by_user.id: "excluded@example.test"})

    for conv in (thread, by_user, by_project, by_label, sub_session):
        assert conv is not None
        assert harness_telemetry_launch(conv, _CAPS, owners) == {"enabled": False}, conv.id


def test_launch_decision_for_an_allowed_session_carries_endpoint_headers_and_attributes(
    db_uri: str, server_config
) -> None:
    server_config(_SETTING.replace("THREAD", "conv_other"))
    store = SqlAlchemyConversationStore(db_uri)
    root = store.create_conversation(project_id=_OTHER_PROJECT)
    child = store.create_conversation(parent_conversation_id=root.id, project_id=_OTHER_PROJECT)
    # A sub-session without its own grant takes its root's owner, who is allowed.
    owners = _Owners({root.id: "member@example.test"})

    decision = harness_telemetry_launch(child, _CAPS, owners)

    assert decision == {
        "enabled": True,
        "endpoint": "https://otlp.example.test",
        "headers": {"x-ingest-token": "made-up,token"},
        "exclude_repos": ["git.example.test/team/private"],
        "resource_attributes": {
            "omnigent.session.id": child.id,
            "omnigent.root_session.id": root.id,
            "omnigent.project": _OTHER_PROJECT,
        },
        # No ``defaults``: today's harness telemetry, none of Omnigent's own.
        "harness": True,
        "omnigent": False,
        "omnigent_logs": False,
        "capture_content": False,
    }


def test_a_sub_session_of_an_excluded_users_thread_is_excluded(db_uri: str, server_config) -> None:
    server_config(_SETTING)
    store = SqlAlchemyConversationStore(db_uri)
    root = store.create_conversation()
    child = store.create_conversation(parent_conversation_id=root.id)

    owners = _Owners({root.id: "excluded@example.test"})

    assert harness_telemetry_launch(child, _CAPS, owners) == {"enabled": False}


def test_no_setting_or_a_host_without_the_capability_gets_no_field(
    db_uri: str, server_config
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation()
    owners = _Owners({})
    server_config("session_recaps: true\n")
    assert harness_telemetry_launch(conv, _CAPS, owners) is None
    server_config(_SETTING)
    assert harness_telemetry_launch(conv, [], owners) is None


def test_a_setting_without_an_endpoint_is_ignored() -> None:
    assert harness_telemetry_setting({"harness_telemetry": {"exclude": {}}}) is None
    assert harness_telemetry_setting({"harness_telemetry": "https://otlp.example.test"}) is None


_DEFAULTS_SETTING = f"""
harness_telemetry:
  endpoint: https://otlp.example.test
  defaults:
    omnigent: true
  include:
    capture_content: {{users: [chosen@example.test]}}
    omnigent_logs: {{projects: [{_PROJECT}], threads: [THREAD], labels: ["omni.role=lead"]}}
  exclude:
    users: [excluded@example.test]
"""


def _switches(decision: dict | None) -> dict:
    assert decision is not None
    return {key: decision.get(key) for key in _SWITCH_KEYS}


_SWITCH_KEYS = ("enabled", "harness", "omnigent", "omnigent_logs", "capture_content")


def test_defaults_and_include_decide_each_sessions_switches(db_uri: str, server_config) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    thread = store.create_conversation()
    server_config(_DEFAULTS_SETTING.replace("THREAD", thread.id))
    chosen = store.create_conversation()
    member = store.create_conversation()
    excluded = store.create_conversation()
    by_project = store.create_conversation(project_id=_PROJECT)
    sub_session = store.create_conversation(parent_conversation_id=thread.id)
    by_label = store.create_conversation()
    store.set_labels(by_label.id, {"omni.role": "lead"})
    by_label = store.get_conversation(by_label.id)
    owners = _Owners(
        {
            chosen.id: "chosen@example.test",
            member.id: "member@example.test",
            excluded.id: "excluded@example.test",
        }
    )
    plain = {
        "enabled": True,
        "harness": True,
        "omnigent": True,
        "omnigent_logs": False,
        "capture_content": False,
    }

    assert _switches(harness_telemetry_launch(member, _CAPS, owners)) == plain
    assert _switches(harness_telemetry_launch(chosen, _CAPS, owners)) == {
        **plain,
        "capture_content": True,
    }
    for conv in (by_project, sub_session, by_label):
        assert conv is not None
        assert _switches(harness_telemetry_launch(conv, _CAPS, owners)) == {
            **plain,
            "omnigent_logs": True,
        }, conv.id
    assert harness_telemetry_launch(excluded, _CAPS, owners) == {"enabled": False}


def test_defaults_can_turn_harness_telemetry_off_and_an_include_back_on(
    db_uri: str, server_config
) -> None:
    server_config(
        """
harness_telemetry:
  endpoint: https://otlp.example.test
  defaults: {harness: false, omnigent: true, omnigent_logs: true, capture_content: true}
  include:
    harness: {users: [chosen@example.test]}
"""
    )
    store = SqlAlchemyConversationStore(db_uri)
    chosen = store.create_conversation()
    other = store.create_conversation()
    owners = _Owners({chosen.id: "chosen@example.test"})

    on = dict.fromkeys(_SWITCH_KEYS, True)
    assert _switches(harness_telemetry_launch(other, _CAPS, owners)) == {**on, "harness": False}
    assert _switches(harness_telemetry_launch(chosen, _CAPS, owners)) == on


def test_unknown_defaults_and_include_keys_warn_and_are_ignored(
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = {
        "harness_telemetry": {
            "endpoint": "https://otlp.example.test",
            "defaults": {"omnigent": True, "traces": True, "capture_content": "yes"},
            "include": {
                "capture_content": {"users": ["chosen@example.test"], "repos": ["a/b/c"]},
                "spans": {"users": ["chosen@example.test"]},
                "omnigent_logs": ["chosen@example.test"],
            },
        }
    }
    with caplog.at_level(logging.WARNING, logger="omnigent.server.harness_telemetry"):
        setting = harness_telemetry_setting(config, environ={})

    assert setting is not None
    assert setting.defaults == {
        "harness": True,
        "omnigent": True,
        "omnigent_logs": False,
        "capture_content": False,
    }
    assert set(setting.include) == {"capture_content"}
    assert setting.include["capture_content"].users == {"chosen@example.test"}
    warnings = " ".join(record.getMessage() for record in caplog.records)
    for name in ("'traces'", "capture_content is not true/false", "'repos'", "'spans'"):
        assert name in warnings
    assert "include.omnigent_logs is not a mapping" in warnings


class _CountingStore:
    """Conversation store wrapper counting session reads."""

    def __init__(self, store: SqlAlchemyConversationStore) -> None:
        self.store = store
        self.reads = 0

    def get_conversation(self, conversation_id: str):
        self.reads += 1
        return self.store.get_conversation(conversation_id)

    def get_session_owner(self, conversation_id: str) -> str | None:
        return self.store.get_session_owner(conversation_id)


@pytest.fixture
def server_export():
    """The server's own span and log export, into memory, with its exclusion filter."""
    from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
    from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from omnigent.runtime import telemetry
    from omnigent.server import harness_telemetry

    spans, logs = InMemorySpanExporter(), InMemoryLogRecordExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(
        telemetry._session_filtering_span_processor(SimpleSpanProcessor(spans))
    )
    logger_provider = LoggerProvider()
    logger_provider.add_log_record_processor(
        telemetry._session_filtering_log_processor(SimpleLogRecordProcessor(logs))
    )
    handler = LoggingHandler(logger_provider=logger_provider)
    exported_logger = logging.getLogger("tests.server_export")
    exported_logger.addHandler(handler)
    exported_logger.setLevel(logging.INFO)
    harness_telemetry._export_exclusions.clear()
    try:
        yield tracer_provider.get_tracer("test"), exported_logger, spans, logs
    finally:
        exported_logger.removeHandler(handler)
        telemetry.set_session_export_filter(None)
        harness_telemetry._export_exclusions.clear()


def test_the_servers_export_drops_an_excluded_sessions_spans_and_logs(
    db_uri: str, server_config, server_export
) -> None:
    from omnigent.debug_logging import current_session_id_scope
    from omnigent.runtime import telemetry
    from omnigent.server.harness_telemetry import (
        HARNESS_TELEMETRY_LABEL_KEY,
        export_excluded,
        record_host_harness_telemetry,
    )

    tracer, exported_logger, spans, logs = server_export
    server_config(_SETTING.replace("THREAD", "conv_other"))
    sqlalchemy_store = SqlAlchemyConversationStore(db_uri)
    store = _CountingStore(sqlalchemy_store)
    by_project = sqlalchemy_store.create_conversation(project_id=_PROJECT)
    included = sqlalchemy_store.create_conversation()
    host_off = sqlalchemy_store.create_conversation()
    telemetry.set_session_export_filter(lambda session_id: export_excluded(session_id, store))
    # Exported, and cached, until its host reports otherwise.
    tracer.start_span("before the host reported", attributes={"session.id": host_off.id}).end()
    # The host's runner reported this session's repository excluded.
    response = httpx.Response(201, json={"harness_telemetry_enabled": False})
    record_host_harness_telemetry(host_off, response, sqlalchemy_store)
    assert (
        sqlalchemy_store.get_conversation(host_off.id).labels[HARNESS_TELEMETRY_LABEL_KEY] == "off"
    )

    for conv in (by_project, included, host_off):
        for _ in range(3):
            tracer.start_span(
                "GET /v1/sessions/{session_id}", attributes={"session.id": conv.id}
            ).end()
        exported_logger.info("explicit", extra={"session_id": conv.id})
        with current_session_id_scope(conv.id):
            exported_logger.info("bound")
    tracer.start_span("startup").end()
    exported_logger.info("sign-in")

    def sessions_of(records: list[dict]) -> list[str | None]:
        return [r.get("session.id") or r.get("session_id") for r in records]

    span_sessions = sessions_of(
        [dict(span.attributes or {}) for span in spans.get_finished_spans()]
    )
    log_sessions = sessions_of(
        [dict(record.log_record.attributes or {}) for record in logs.get_finished_logs()]
    )
    assert span_sessions == [host_off.id] + [included.id] * 3 + [None]
    assert log_sessions == [included.id, included.id, None]
    assert store.reads == 4  # once per session, and again once its host reported


def test_a_failed_exclusion_check_drops_the_record(server_export) -> None:
    from omnigent.runtime import telemetry

    tracer, _logger, spans, _logs = server_export

    def unreadable(_session_id: str) -> bool:
        raise RuntimeError("database unavailable")

    telemetry.set_session_export_filter(unreadable)
    tracer.start_span("GET", attributes={"session.id": "conv_unknown"}).end()
    tracer.start_span("startup").end()

    assert [span.name for span in spans.get_finished_spans()] == ["startup"]


def test_without_a_setting_the_servers_export_drops_nothing(
    db_uri: str, server_config, server_export
) -> None:
    from omnigent.runtime import telemetry
    from omnigent.server.harness_telemetry import export_excluded

    tracer, _logger, spans, _logs = server_export
    server_config("session_recaps: true\n")
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(project_id=_PROJECT)
    telemetry.set_session_export_filter(lambda session_id: export_excluded(session_id, store))

    tracer.start_span("GET", attributes={"session.id": conv.id}).end()

    assert len(spans.get_finished_spans()) == 1


def test_the_exclusion_check_runs_in_the_records_own_workspace_and_context(
    server_export,
) -> None:
    from omnigent.db.db_models import current_workspace_id, workspace_scope
    from omnigent.runtime import telemetry

    tracer, exported_logger, spans, logs = server_export
    checked: list[tuple[str, int]] = []

    def excluded(session_id: str) -> bool:
        checked.append((session_id, current_workspace_id()))
        # The lookup's own records are dropped, never checked again.
        tracer.start_span("lookup", attributes={"session.id": session_id}).end()
        exported_logger.info("lookup", extra={"session_id": session_id})
        return session_id == "conv_excluded"

    telemetry.set_session_export_filter(excluded)
    with workspace_scope(7):
        tracer.start_span("GET", attributes={"session.id": "conv_included"}).end()
        exported_logger.info("excluded", extra={"session_id": "conv_excluded"})

    assert checked == [("conv_included", 7), ("conv_excluded", 7)]
    assert [span.name for span in spans.get_finished_spans()] == ["GET"]
    assert logs.get_finished_logs() == ()


def test_a_label_or_project_commit_drops_the_cached_export_exclusion(
    db_uri: str, server_config, server_export
) -> None:
    """A session newly filed into an excluded project, or labelled, stops exporting at once."""
    from omnigent.server.harness_telemetry import export_excluded

    server_config(_SETTING.replace("THREAD", "conv_other"))
    store = SqlAlchemyConversationStore(db_uri)
    labelled = store.create_conversation()
    filed = store.create_conversation()
    assert not export_excluded(labelled.id, store)
    assert not export_excluded(filed.id, store)

    store.set_labels(labelled.id, {"omni.role": "verifier"})
    assert store.set_conversation_project(filed.id, _PROJECT)

    assert export_excluded(labelled.id, store)
    assert export_excluded(filed.id, store)


def test_a_sub_session_follows_its_roots_exclusion_for_hosts_and_the_servers_export(
    db_uri: str, server_config
) -> None:
    """A sub-agent's own project is usually empty; its root's exclusion decides it."""
    from omnigent.server.harness_telemetry import export_excluded, record_host_harness_telemetry

    server_config(_SETTING.replace("THREAD", "conv_other"))
    store = SqlAlchemyConversationStore(db_uri)
    by_project = store.create_conversation(project_id=_PROJECT)
    by_label = store.create_conversation()
    store.set_labels(by_label.id, {"omni.role": "verifier"})
    host_off = store.create_conversation()
    record_host_harness_telemetry(
        host_off, httpx.Response(201, json={"harness_telemetry_enabled": False}), store
    )
    included = store.create_conversation(project_id=_OTHER_PROJECT)
    owners = _Owners({}, store)

    for root in (by_project, by_label, host_off):
        child = store.create_conversation(parent_conversation_id=root.id)
        assert child.project_id is None and child.root_conversation_id == root.id
        assert harness_telemetry_launch(child, _CAPS, owners) == {"enabled": False}, root.id
        assert export_excluded(child.id, store), root.id
    included_child = store.create_conversation(parent_conversation_id=included.id)
    assert harness_telemetry_launch(included_child, _CAPS, owners)["enabled"] is True
    assert not export_excluded(included_child.id, store)


def test_a_roots_project_commit_drops_its_sub_sessions_cached_export_exclusion(
    db_uri: str, server_config, server_export
) -> None:
    from omnigent.server.harness_telemetry import export_excluded

    server_config(_SETTING.replace("THREAD", "conv_other"))
    store = SqlAlchemyConversationStore(db_uri)
    root = store.create_conversation()
    child = store.create_conversation(parent_conversation_id=root.id)
    assert not export_excluded(child.id, store)  # cached as exporting

    assert store.set_conversation_project(root.id, _PROJECT)

    assert export_excluded(child.id, store)
