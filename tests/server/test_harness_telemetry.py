"""The server's harness telemetry setting and the launch decision it makes per session."""

from __future__ import annotations

import logging

import pytest

from omnigent.host.frames import CAP_HARNESS_TELEMETRY
from omnigent.server.harness_telemetry import harness_telemetry_launch, harness_telemetry_setting
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_PROJECT = "0123456789abcdef0123456789abcd02"
_OTHER_PROJECT = "0123456789abcdef0123456789abcd03"
_CAPS = [CAP_HARNESS_TELEMETRY]


class _Owners:
    """Conversation-store stand-in answering only the owner lookup."""

    def __init__(self, owners: dict[str, str]) -> None:
        self.owners = owners

    def get_session_owner(self, conversation_id: str) -> str | None:
        return self.owners.get(conversation_id)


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
