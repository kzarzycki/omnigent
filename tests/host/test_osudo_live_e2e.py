"""Live end-to-end verification of the privileged-action flow: `osudo` -> broker -> Inbox -> root
(#2478).

Unlike the ASGI-transport tests in `tests/server/test_approval_sudo.py` and the stubbed-broker
tests in `tests/host/test_sudo_gate.py`, nothing here is faked on the wire. A real uvicorn
server (accounts auth, approval broker, host store, SQLite) listens on loopback; the real
`omnigent-sudo-gate` pipeline (`run_gate`) talks to it with its real stdlib `HttpBrokerClient`
and a real per-host osudo token; the "owner" approves through the same HTTP endpoints the Inbox
UI uses, with a virtual WebAuthn passkey or the account password (step-up).

Failure modes covered here (see #2478): real caller attribution through a managed `tmux` server
(agy shape) and a direct runner with `require_session_attribution: true` (#2471); the full
background-request -> pending Inbox card (host name) -> step-up approval -> offline Ed25519
verification -> root execution (`uid=0`) -> audit-log round trip (#2449, #2461); denial, expiry
and unattributed refusal. The installer (#2470/#2474) is covered in
`tests/cli/test_osudo_install_e2e.py`; the browser half in
`tests/e2e_ui/approvals/test_osudo_inbox_badge.py`.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import textwrap
import threading
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
import yaml

from omnigent.host.osudo.attribution import (
    CallerAttribution,
    attribute_caller,
    record_terminal_root,
)
from omnigent.host.osudo.constants import EXIT_REFUSED
from omnigent.host.osudo.gate import HttpBrokerClient, load_config, run_gate
from omnigent.runtime import init as init_runtime
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.accounts_config import AccountsConfig
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.app import create_app
from omnigent.server.approval_broker import ApprovalBroker
from omnigent.server.approval_signing import GrantSigner
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.oidc import mint_session_cookie
from omnigent.server.passwords import hash_password
from omnigent.server.step_up import STEP_UP_PASSWORD_PROOF_ID
from omnigent.server.webauthn_service import WebAuthnService
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.approval_store import SqlAlchemyApprovalStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.live_server import find_free_port
from tests._helpers.polling import poll_until
from tests.server._reauth_test_helper import ENROL, approval
from tests.server._webauthn_test_helper import VirtualPasskey

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="osudo is POSIX-only (Linux and macOS)"
)

_PASSWORD = "correct-horse-battery-staple"  # pragma: allowlist secret
_HOST_NAME = "e2e-box"
# Attribution walks real process ancestry and demands uid == SUDO_UID > 0, so when the suite
# runs as root (CI containers, cloud VMs) the agent-side processes drop to an ordinary uid.
_AS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0
_CALLER_UID = 1000 if _AS_ROOT else os.getuid()
_DROP: dict[str, Any] = {"user": _CALLER_UID} if _AS_ROOT else {}
_ID_BIN = next((p for p in ("/usr/bin/id", "/bin/id") if Path(p).exists()), None)


@dataclass
class Stack:
    """A live server plus the owner's credentials and one enrolled host."""

    base_url: str
    host_id: str
    osudo_token: str
    broker: ApprovalBroker
    owner: httpx.Client
    tmp_path: Path
    signer: GrantSigner
    passkey: VirtualPasskey | None = None
    runs: list[Any] = field(default_factory=list)
    conversations: Any = None
    permissions: Any = None

    def new_session(self) -> str:
        """Create a real conversation the owner can see, so a gate can attribute to it."""
        conv = self.conversations.create_conversation(host_id=self.host_id, workspace="/srv/app")
        self.permissions.grant("alice", conv.id, LEVEL_OWNER)
        return conv.id

    def write_config(self, **overrides: Any) -> Path:
        """Write a gate config pinned to this server's grant key, as the installer does."""
        cfg = {
            "server_url": self.base_url,
            "host_id": self.host_id,
            "token": self.osudo_token,
            "pinned_public_key": self.signer.public_jwk(),
            "pinned_kid": self.signer.kid,
            "allowed_uids": [_CALLER_UID],
            "require_session_attribution": True,
            "audit_log_path": str(self.tmp_path / "audit.jsonl"),
            "consumed_db_path": str(self.tmp_path / "consumed.db"),
            "timeout_seconds": 20,
            "poll_interval_seconds": 2,
            **overrides,
        }
        path = self.tmp_path / "sudo-gate.yaml"
        path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
        os.chmod(path, 0o600)
        return path

    def pending(self) -> list[dict[str, Any]]:
        resp = self.owner.get("/v1/approvals/requests")
        assert resp.status_code == 200, resp.text
        return resp.json()["data"]

    def wait_pending(self, expected: int = 1, timeout_s: float = 15.0) -> list[dict[str, Any]]:

        def _ready() -> bool:
            if len(self.pending()) >= expected:
                return True
            for run in self.runs:  # a gate that already ended will never raise a card
                if run.done():
                    raise AssertionError(f"gate ended early: {run.stderr.getvalue()!r}")
            return False

        poll_until(_ready, timeout_s=timeout_s, interval_s=0.05)
        return self.pending()

    def __repr__(self) -> str:  # keep secrets out of assertion output
        return f"Stack({self.base_url}, host={self.host_id})"

    def approve_with_passkey(self, card: dict[str, Any], *, duration: str = "once") -> dict:
        choice = {"duration": duration, "scope": card["default_scope"]}
        finished = self.reauth(approval(card["id"], **choice), passkey=self.passkey)
        assert finished.status_code == 200, finished.text
        resp = self.owner.post(
            f"/v1/approvals/requests/{card['id']}/approve",
            json={**choice, "reauth_proof": finished.json()["proof"]},
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    def reauth(
        self,
        action: dict[str, Any],
        *,
        passkey: VirtualPasskey | None = None,
        password: str | None = None,
    ) -> httpx.Response:
        """Re-authenticate the owner for *action*; return the ``finish`` response."""
        begun = self.owner.post("/auth/reauth/begin", json=action)
        assert begun.status_code == 200, begun.text
        body: dict[str, Any] = {"challenge_id": begun.json()["challenge_id"]}
        if passkey is not None:
            body["credential"] = passkey.authenticate(
                begun.json()["options"], origin=self.base_url
            )
        else:
            body["password"] = password
        return self.owner.post("/auth/reauth/finish", json=body)


@pytest.fixture
def stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Stack]:
    port = find_free_port()
    origin = f"http://localhost:{port}"
    monkeypatch.setenv("OMNIGENT_WS_ALLOWED_ORIGINS", origin)
    # The gate's stdlib urllib honours proxy env vars; loopback must never go through one.
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "localhost,127.0.0.1")
    db_uri = f"sqlite:///{tmp_path / 'e2e.db'}"
    cookie_secret = secrets.token_bytes(32)
    accounts_cfg = AccountsConfig(
        cookie_secret=cookie_secret,
        session_ttl_hours=8,
        base_url=origin,
        init_admin_password=None,
        invite_ttl_seconds=3600,
        magic_ttl_seconds=600,
    )
    auth_provider = UnifiedAuthProvider(source="accounts", accounts_config=accounts_cfg)
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password(
        "alice", password_hash=hash_password(_PASSWORD), is_admin=True
    )
    signer = GrantSigner()
    broker = ApprovalBroker(
        SqlAlchemyApprovalStore(db_uri),
        signer,
        WebAuthnService(origin=origin, rp_id="localhost"),
        default_timeout_seconds=20.0,
    )
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_store = SqlAlchemyAgentStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    permission_store = SqlAlchemyPermissionStore(db_uri)
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
        artifact_store=artifact_store,
    )
    app = create_app(
        agent_store=agent_store,
        file_store=file_store,
        conversation_store=conversation_store,
        artifact_store=artifact_store,
        agent_cache=agent_cache,
        host_store=HostStore(db_uri),
        permission_store=permission_store,
        auth_provider=auth_provider,
        account_store=account_store,
        approval_broker=broker,
        feature_flags=FeatureFlags(frozenset({Feature.APPROVAL_BROKER})),
    )
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    poll_until(lambda: server.started, timeout_s=20.0, interval_s=0.05)

    _hash, generation = account_store.login_snapshot("alice")
    cookie = mint_session_cookie(
        "alice", cookie_secret, 8, "accounts", account_generation=generation
    )
    owner = httpx.Client(
        base_url=origin,
        headers={"Origin": origin, "Cookie": f"{accounts_cfg.session_cookie_name}={cookie}"},
        timeout=30.0,
    )
    host_id = uuid.uuid4().hex
    minted = owner.post(f"/v1/hosts/{host_id}/osudo-token", json={"name": _HOST_NAME})
    assert minted.status_code == 200, minted.text
    try:
        yield Stack(
            base_url=origin,
            host_id=host_id,
            osudo_token=minted.json()["token"],
            broker=broker,
            owner=owner,
            tmp_path=tmp_path,
            signer=signer,
            conversations=conversation_store,
            permissions=permission_store,
        )
    finally:
        owner.close()
        server.should_exit = True
        thread.join(timeout=10)


def _enrol_passkey(stack: Stack) -> VirtualPasskey:
    finished = stack.reauth(ENROL, password=_PASSWORD)
    assert finished.status_code == 200, finished.text
    begin = stack.owner.post(
        "/v1/passkeys/enrol/begin",
        json={"name": "Owner Key", "reauth_proof": finished.json()["proof"]},
    )
    assert begin.status_code == 200, begin.text
    passkey = VirtualPasskey(name="Owner Key")
    cred = passkey.register(begin.json()["options"], origin=stack.base_url)
    finish = stack.owner.post(
        "/v1/passkeys/enrol/finish",
        json={
            "challenge_id": begin.json()["challenge_id"],
            "name": "Owner Key",
            "credential": cred,
        },
    )
    assert finish.status_code == 200, finish.text
    stack.passkey = passkey
    return passkey


def _gate_env() -> dict[str, str]:
    return {
        "SUDO_UID": str(_CALLER_UID),
        "SUDO_GID": str(_CALLER_UID),
        "SUDO_USER": "alice",
        "TERM": "xterm-256color",
        "LD_PRELOAD": "/tmp/evil.so",
    }


def _verified_attribution(session_id: str) -> Callable[[int], CallerAttribution]:
    def _attr(uid: int) -> CallerAttribution:
        return CallerAttribution(
            session_id=session_id,
            runner_id="run_e2e",
            harness="claude-code",
            caller_pid=os.getpid(),
            caller_uid=uid,
            method="runner_registry",
            verified=True,
        )

    return _attr


class GateRun:
    """The real gate pipeline running in a worker thread against the live server."""

    def __init__(
        self,
        stack: Stack,
        *,
        attribution_fn: Any,
        argv: list[str] | None = None,
        config: dict[str, Any] | None = None,
        cwd: Path | None = None,
    ) -> None:
        assert _ID_BIN, "needs /usr/bin/id"
        self.executed: list[tuple[str, list[str], dict[str, str]]] = []
        self.stderr = __import__("io").StringIO()
        self.config_path = stack.write_config(**(config or {}))
        self._stack = stack
        stack.runs.append(self)
        self._pool = ThreadPoolExecutor(max_workers=1)
        self._future: Future[int] = self._pool.submit(
            lambda: run_gate(
                ["--", *(argv or [_ID_BIN])],
                config_path=self.config_path,
                env=_gate_env(),
                cwd=str(cwd or stack.tmp_path),
                check_root=False,
                broker_client=HttpBrokerClient(
                    load_config(self.config_path, check_permissions=False)
                ),
                exec_fn=lambda path, a, env: self.executed.append((path, a, env)),
                attribution_fn=attribution_fn,
                stderr=self.stderr,
            )
        )

    def done(self) -> bool:
        return self._future.done()

    def result(self, timeout: float = 30.0) -> int:
        try:
            return self._future.result(timeout=timeout)
        finally:
            self._pool.shutdown(wait=False)
            if self in self._stack.runs:
                self._stack.runs.remove(self)


def _audit(stack: Stack) -> list[dict[str, Any]]:
    path = stack.tmp_path / "audit.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


# ── Round trip: pending Inbox card -> step-up approval -> verified grant -> exec ─────────


@pytest.mark.skipif(_ID_BIN is None, reason="needs /usr/bin/id")
def test_passkey_round_trip_over_real_http_executes_and_audits(stack: Stack) -> None:
    _enrol_passkey(stack)
    session_id = stack.new_session()
    run = GateRun(stack, attribution_fn=_verified_attribution(session_id))

    (card,) = stack.wait_pending()
    assert card["action_kind"] == "sudo"
    assert card["host_id"] == stack.host_id
    assert card["host_name"] == _HOST_NAME  # #2473: human-readable host on the Inbox card
    assert card["exec_constraints"]["argv"] == [_ID_BIN]
    assert card["session_id"] == session_id
    assert card["session_attribution_verified"] is True
    assert "passkey" in card["step_up_methods"]
    assert run.executed == [], "nothing may run while the card is pending"

    stack.approve_with_passkey(card)

    assert run.result() == 0, run.stderr.getvalue()
    ((path, argv, env),) = run.executed
    assert (path, argv) == (os.path.realpath(_ID_BIN), [os.path.realpath(_ID_BIN)])
    assert "LD_PRELOAD" not in env  # the clean root environment drops loader injection
    assert stack.pending() == [], "the card drains once approved"
    (entry,) = _audit(stack)
    assert entry["outcome"] == "exec"
    assert entry["request_id"] == card["id"]
    assert entry["session_id"] == session_id
    assert entry["session_attribution_verified"] is True
    assert entry["duration"] == "once"


@pytest.mark.skipif(_ID_BIN is None, reason="needs /usr/bin/id")
def test_password_step_up_round_trip_without_a_passkey(stack: Stack) -> None:
    run = GateRun(stack, attribution_fn=_verified_attribution(stack.new_session()))
    (card,) = stack.wait_pending()
    assert card["step_up_methods"] == ["password"]

    url = f"/v1/approvals/requests/{card['id']}/approve"
    body = {"duration": "once", "scope": card["default_scope"]}
    # The ambient owner session alone never approves; a wrong password never approves.
    assert stack.owner.post(url, json=body).status_code == 403
    action = approval(card["id"], **body)
    assert stack.reauth(action, password="nope").status_code == 403  # pragma: allowlist secret
    assert run.executed == []
    assert len(stack.pending()) == 1

    proof = stack.reauth(action, password=_PASSWORD).json()["proof"]
    ok = stack.owner.post(url, json={**body, "reauth_proof": proof})
    assert ok.status_code == 200, ok.text
    assert ok.json()["grant"]["passkey_id"] == STEP_UP_PASSWORD_PROOF_ID
    assert run.result() == 0, run.stderr.getvalue()
    assert len(run.executed) == 1
    assert _audit(stack)[-1]["outcome"] == "exec"


@pytest.mark.skipif(_ID_BIN is None, reason="needs /usr/bin/id")
def test_denied_request_never_executes_and_is_audited(stack: Stack) -> None:
    _enrol_passkey(stack)
    run = GateRun(stack, attribution_fn=_verified_attribution(stack.new_session()))
    (card,) = stack.wait_pending()

    denied = stack.owner.post(f"/v1/approvals/requests/{card['id']}/deny", json={})
    assert denied.status_code == 200, denied.text

    assert run.result() == EXIT_REFUSED
    assert run.executed == []
    assert stack.pending() == []
    (entry,) = _audit(stack)
    assert entry["outcome"] == "refused"
    assert entry["request_id"] == card["id"]


@pytest.mark.skipif(_ID_BIN is None, reason="needs /usr/bin/id")
def test_expired_request_fails_closed_and_leaves_no_card(stack: Stack) -> None:
    _enrol_passkey(stack)
    run = GateRun(
        stack,
        attribution_fn=_verified_attribution(stack.new_session()),
        config={"timeout_seconds": 2, "poll_interval_seconds": 1},
    )
    stack.wait_pending()
    assert run.result(timeout=40) != 0
    assert run.executed == []
    poll_until(lambda: stack.pending() == [], timeout_s=15.0, interval_s=0.2)
    assert _audit(stack)[-1]["outcome"] == "refused"


@pytest.mark.skipif(_ID_BIN is None, reason="needs /usr/bin/id")
def test_unattributed_caller_is_refused_before_any_inbox_card(stack: Stack) -> None:
    _enrol_passkey(stack)
    run = GateRun(stack, attribution_fn=lambda uid: None)  # require_session_attribution: true
    assert run.result() == EXIT_REFUSED
    assert "attribute" in run.stderr.getvalue().lower()
    assert run.executed == []
    assert stack.pending() == []


@pytest.mark.skipif(_ID_BIN is None, reason="needs /usr/bin/id")
def test_once_grant_is_single_use_a_repeat_needs_a_fresh_card(stack: Stack) -> None:
    """Approving once never pre-approves the same command again."""
    _enrol_passkey(stack)
    run = GateRun(stack, attribution_fn=_verified_attribution(stack.new_session()))
    (card,) = stack.wait_pending()
    stack.approve_with_passkey(card)
    assert run.result() == 0
    # The same command again needs a fresh card: a once grant is single-use.
    run2 = GateRun(stack, attribution_fn=_verified_attribution(stack.new_session()))
    (card2,) = stack.wait_pending()
    assert card2["id"] != card["id"]
    stack.owner.post(f"/v1/approvals/requests/{card2['id']}/deny", json={})
    assert run2.result() == EXIT_REFUSED


@pytest.mark.skipif(
    not Path("/usr/bin/df").exists() or Path(os.path.realpath("/usr/bin/df")).name != "df",
    reason="needs a /usr/bin/df that is not a multi-call binary",
)
def test_template_grant_covers_variants_without_a_card_until_revoked(stack: Stack) -> None:
    """#3902: approve `df` once as a template, then other flags, paths and directories run."""
    attribution = _verified_attribution(stack.new_session())
    first = GateRun(stack, attribution_fn=attribution, argv=["df", "-h", "/"])
    (card,) = stack.wait_pending()
    template = card["target_options"][1]
    choice = {"duration": "1h", "scope": "host", "target_pattern": template["target_pattern"]}
    proof = stack.reauth(approval(card["id"], **choice), password=_PASSWORD).json()["proof"]
    granted = stack.owner.post(
        f"/v1/approvals/requests/{card['id']}/approve", json={**choice, "reauth_proof": proof}
    )
    assert granted.status_code == 200, granted.text
    assert first.result() == 0, first.stderr.getvalue()

    variant = GateRun(
        stack, attribution_fn=attribution, argv=["df", "-T", "/tmp", "--total"], cwd=Path("/")
    )
    assert variant.result() == 0, variant.stderr.getvalue()
    ((_path, ran, _env),) = variant.executed
    assert ran == [os.path.realpath("/usr/bin/df"), "-T", "/tmp", "--total"]
    assert stack.pending() == []
    entry = _audit(stack)[-1]
    assert (entry["outcome"], entry["template_id"]) == ("exec", "df@1")
    assert entry["resolved_argv"] == ran

    outside = GateRun(stack, attribution_fn=attribution, argv=["df", "relative"])
    (outside_card,) = stack.wait_pending()
    assert "target_options" not in outside_card
    stack.owner.post(f"/v1/approvals/requests/{outside_card['id']}/deny", json={})
    assert outside.result() == EXIT_REFUSED

    grant_id = granted.json()["grant"]["id"]
    assert stack.owner.delete(f"/v1/approvals/grants/{grant_id}").status_code == 200
    after = GateRun(stack, attribution_fn=attribution, argv=["df", "-h", "/"])
    (again,) = stack.wait_pending()
    stack.owner.post(f"/v1/approvals/requests/{again['id']}/deny", json={})
    assert after.result() == EXIT_REFUSED
    assert after.executed == []


# ── Real caller attribution (#2471): managed tmux (agy) and a direct runner ─────────────


def _real_attribution(
    tmp_path: Path, caller_pid: int
) -> Callable[[int], CallerAttribution | None]:
    # Registry files live under tmp, so they are caller-owned: the result is advisory
    # (verified=False), which is exactly the same-UID default the gate must still accept.
    return lambda uid: attribute_caller(
        uid,
        start_pid=caller_pid,
        user_data_dir=tmp_path,
        trust_checker=lambda path, u: False,
    )


@pytest.mark.skipif(_ID_BIN is None or shutil.which("tmux") is None, reason="needs id + tmux")
def test_agy_managed_tmux_caller_is_attributed_and_round_trips(stack: Stack) -> None:
    from omnigent.host.runner_registry import RunnerRegistry

    _enrol_passkey(stack)
    sock_dir = Path(f"/tmp/omnigent-terminal-{uuid.uuid4().hex[:8]}")
    sock_dir.mkdir(mode=0o700)
    if _AS_ROOT:
        os.chown(sock_dir, _CALLER_UID, _CALLER_UID)
    sock = sock_dir / "tmux.sock"
    session_id = stack.new_session()
    tmux_env = {**os.environ, "HOME": str(stack.tmp_path), "TMUX_TMPDIR": str(stack.tmp_path)}
    runner = subprocess.Popen(["sleep", "120"], **_DROP)
    try:
        # The agent's own managed tmux server, as the agy runner launches it.
        subprocess.run(
            ["tmux", "-S", str(sock), "new-session", "-d", "-s", "agy", "sleep 120"],
            check=True,
            env=tmux_env,
            **_DROP,
        )
        tmux_pid = int(
            subprocess.check_output(
                ["tmux", "-S", str(sock), "display", "-p", "#{pid}"],
                text=True,
                env=tmux_env,
                **_DROP,
            )
        )
        pane_pid = int(
            subprocess.check_output(
                ["tmux", "-S", str(sock), "display", "-p", "-t", "agy", "#{pane_pid}"],
                text=True,
                env=tmux_env,
                **_DROP,
            )
        )
        registry = RunnerRegistry(stack.tmp_path / "daemons" / "local.runners")
        registry.claim()
        # agy shape: the runner was started before its session was bound.
        registry.add(
            "run_agy",
            runner.pid,
            session_id=None,
            log_path=stack.tmp_path / "r.log",
            connect_marker=None,
        )
        record_terminal_root(
            tmux_pid=tmux_pid,
            pane_leader_pid=pane_pid,
            runner_pid=runner.pid,
            base_dir=stack.tmp_path,
            session_id=session_id,
            socket_path=sock,
        )

        run = GateRun(stack, attribution_fn=_real_attribution(stack.tmp_path, pane_pid))
        (card,) = stack.wait_pending()
        assert card["session_id"] == session_id
        assert card["session_attribution_verified"] is False  # same-UID registry: advisory
        assert card["available_scopes"] == ["host"]
        stack.approve_with_passkey(card)
        assert run.result() == 0, run.stderr.getvalue()
        assert _audit(stack)[-1]["session_id"] == session_id
    finally:
        subprocess.run(
            ["tmux", "-S", str(sock), "kill-server"], check=False, env=tmux_env, **_DROP
        )
        runner.kill()
        runner.wait()
        shutil.rmtree(sock_dir, ignore_errors=True)


@pytest.mark.skipif(_ID_BIN is None, reason="needs /usr/bin/id")
def test_direct_runner_caller_is_attributed_through_process_ancestry(stack: Stack) -> None:
    """claude/codex shape: the caller is a child of a registered runner process."""
    from omnigent.host.runner_registry import RunnerRegistry

    _enrol_passkey(stack)
    session_id = stack.new_session()
    runner = subprocess.Popen(["sh", "-c", "sleep 120 & wait"], **_DROP)
    try:
        children: list[Any] = []
        import psutil

        poll_until(
            lambda: bool(children.extend(psutil.Process(runner.pid).children()) or children),
            timeout_s=5.0,
            interval_s=0.05,
        )
        registry = RunnerRegistry(stack.tmp_path / "daemons" / "local.runners")
        registry.claim()
        registry.add(
            "run_direct",
            runner.pid,
            session_id=session_id,
            log_path=stack.tmp_path / "r.log",
            connect_marker=None,
        )
        run = GateRun(stack, attribution_fn=_real_attribution(stack.tmp_path, children[0].pid))
        (card,) = stack.wait_pending()
        assert card["session_id"] == session_id
        stack.approve_with_passkey(card)
        assert run.result() == 0, run.stderr.getvalue()
    finally:
        runner.kill()
        runner.wait()


# ── Real root execution: the whole flow in a subprocess that execve()s as uid 0 ─────────


@pytest.mark.skipif(
    _ID_BIN is None or sys.platform != "linux" or os.geteuid() != 0,
    reason="needs a Linux root runner (CI containers, cloud VMs) to observe uid=0 execution",
)
def test_real_execve_as_root_prints_uid_zero_and_audits(stack: Stack) -> None:
    _enrol_passkey(stack)
    stack.write_config(require_session_attribution=False, allow_unattributed=True)
    script = textwrap.dedent(
        f"""
        import sys
        from pathlib import Path
        from omnigent.host.osudo.gate import run_gate
        raise SystemExit(run_gate(["--", {_ID_BIN!r}],
            config_path=Path({str(stack.tmp_path / "sudo-gate.yaml")!r}), check_root=False,
            cwd={str(stack.tmp_path)!r}))
        """
    )
    env = {**os.environ, **_gate_env(), "PATH": "/usr/bin:/bin"}
    proc = subprocess.Popen(
        [sys.executable, "-I", "-c", script],
        env=env,
        cwd=stack.tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        (card,) = stack.wait_pending(timeout_s=30)
        assert card["unattributed"] is True
        stack.approve_with_passkey(card)
        out, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 0, err
    assert out.startswith("uid=0("), out  # the approved command really ran as root
    assert _audit(stack)[-1]["outcome"] == "exec"
