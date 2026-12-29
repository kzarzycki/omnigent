"""Command-template options on sudo approval cards, and the grants they mint (#3902)."""

from __future__ import annotations

import secrets
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
import pytest_asyncio

from omnigent.host.osudo.constants import (
    OSUDO_HOST_ID_HEADER,
    OSUDO_TEMPLATES_HEADER,
    OSUDO_TOKEN_HEADER,
)
from omnigent.host.osudo.security import verify_sudo_grant_offline
from omnigent.host.osudo.templates import COMMAND_TEMPLATES
from omnigent.server.approval_broker import ApprovalBroker
from omnigent.server.approval_matching import grant_matches_request
from omnigent.server.auth import LEVEL_OWNER
from tests.server._reauth_test_helper import approval, reauth, reauth_proof
from tests.server.test_approval_sudo import _ORIGIN, _PASSWORD, _build_app

pytestmark = pytest.mark.asyncio

_SHA = "b" * 64
_PS = ["/usr/bin/docker", "ps", "-a"]
_TEMPLATE = "template:docker-ps@1"


@dataclass
class Osudo:
    """One host's gate and its owner, talking to a real app over HTTP."""

    client: httpx.AsyncClient
    broker: ApprovalBroker
    host_id: str
    gate: dict[str, str]
    owner: dict[str, str]
    session_id: str

    async def submit(self, argv: list[str], *, headers: Any = None, **body: Any) -> httpx.Response:
        payload = {
            "argv": argv,
            "cwd": "/srv/app",
            "caller_uid": 1000,
            "unattributed": True,
            "request_nonce": secrets.token_hex(16),
            "argv0_sha256": _SHA,
            **body,
        }
        return await self.client.post(
            "/v1/approvals/requests", json=payload, headers={**self.gate, **(headers or {})}
        )

    async def card(self, argv: list[str], **kwargs: Any) -> dict[str, Any]:
        """Submit *argv*, which must need the owner, and return its Inbox card."""
        resp = await self.submit(argv, **kwargs)
        assert resp.status_code == 202, resp.text
        cards = (await self.client.get("/v1/approvals/requests", headers=self.owner)).json()
        return next(c for c in cards["data"] if c["id"] == resp.json()["request_id"])

    async def approve(self, card: dict[str, Any], **choice: Any) -> dict[str, Any]:
        proof = await reauth_proof(
            self.client,
            approval(card["id"], **choice),
            headers=self.owner,
            password=_PASSWORD,
        )
        resp = await self.client.post(
            f"/v1/approvals/requests/{card['id']}/approve",
            json={**choice, "reauth_proof": proof},
            headers=self.owner,
        )
        assert resp.status_code == 200, resp.text
        return resp.json()["grant"]

    async def refusal(self, card: dict[str, Any], **choice: Any) -> str:
        resp = await self.client.post(
            "/auth/reauth/begin", json=approval(card["id"], **choice), headers=self.owner
        )
        assert resp.status_code == 400, resp.text
        return resp.json()["detail"]

    def verify(self, token: str, argv: list[str], **changes: Any) -> dict[str, Any]:
        expected: dict[str, Any] = {
            "public_key": self.broker.signer.public_jwk(),
            "pinned_kid": self.broker.signer.kid,
            "expected_host_id": self.host_id,
            "expected_argv": argv,
            "expected_cwd": "/srv/app",
            "expected_caller_uid": 1000,
            "expected_argv0_sha256": _SHA,
            **changes,
        }
        return verify_sudo_grant_offline(token, **expected)


@pytest_asyncio.fixture
async def osudo(tmp_path, monkeypatch) -> AsyncIterator[Osudo]:
    monkeypatch.setenv("OMNIGENT_WS_ALLOWED_ORIGINS", _ORIGIN)
    app, broker, _hosts, owner = _build_app(tmp_path)
    host_id = uuid.uuid4().hex
    conv = app.state.test_conversation_store.create_conversation(
        host_id=host_id, workspace="/srv/app"
    )
    app.state.test_permission_store.grant("alice", conv.id, LEVEL_OWNER)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=_ORIGIN) as client:
        minted = await client.post(
            f"/v1/hosts/{host_id}/osudo-token", json={"name": "example-host"}, headers=owner
        )
        gate = {
            "Origin": _ORIGIN,
            OSUDO_HOST_ID_HEADER: host_id,
            OSUDO_TOKEN_HEADER: minted.json()["token"],
            OSUDO_TEMPLATES_HEADER: ",".join(COMMAND_TEMPLATES),
        }
        yield Osudo(client, broker, host_id, gate, owner, conv.id)


async def test_matched_card_offers_once_for_the_exact_command_beside_the_template(osudo) -> None:
    card = await osudo.card(_PS)
    exact, template = card["target_options"]
    assert exact == {
        "kind": "exact",
        "label": "This exact command",
        "target_pattern": "/usr/bin/docker ps -a",
        "available_durations": ["once"],
    }
    assert template["kind"] == "template"
    assert template["label"] == "docker ps"
    assert template["description"].endswith("from any directory")
    assert template["target_pattern"] == _TEMPLATE
    assert template["available_durations"] == ["1h", "until_revoked"]
    # The wider grant is a deliberate tap, so nothing lasting is preselected.
    assert card["default_duration"] == "once"

    bound = await osudo.card(["/usr/bin/du", "-sh"])
    assert bound["target_options"][1]["description"].endswith("from this directory only")


@pytest.mark.parametrize(
    ("argv", "durations"),
    [
        (["/usr/bin/docker", "run", "alpine"], ["once", "1h", "until_revoked"]),
        (["/usr/bin/docker", "system", "prune", "--volumes"], ["once", "1h", "until_revoked"]),
        (["/usr/bin/python3", "-c", "0"], ["once"]),
        (["/usr/bin/env", "docker", "ps"], ["once"]),
        (["/usr/bin/find", "/", "-exec", "id", ";"], ["once"]),
        (["/usr/bin/find", "/", "-name", "x"], ["once", "1h", "until_revoked"]),
    ],
)
async def test_unmatched_card_offers_only_the_exact_command(osudo, argv, durations) -> None:
    card = await osudo.card(argv)
    assert "target_options" not in card
    assert card["available_durations"] == durations
    assert card["default_duration"] == ("1h" if "1h" in durations else "once")
    assert "exact command" in await osudo.refusal(
        card, duration="1h", scope="host", target_pattern=_TEMPLATE
    )
    if durations == ["once"]:
        assert "interpreters" in await osudo.refusal(card, duration="1h", scope="host")


async def test_no_template_is_offered_when_the_host_could_not_verify_or_trust_it(osudo) -> None:
    old_gate = await osudo.card(_PS, headers={OSUDO_TEMPLATES_HEADER: ""})
    other_catalog = await osudo.card(_PS, headers={OSUDO_TEMPLATES_HEADER: "df@1,docker-ps@2"})
    no_digest = await osudo.card(_PS, argv0_sha256=None)
    writable = await osudo.card(
        _PS,
        risk_warnings=[{"code": "writable_executable", "severity": "high", "message": "writable"}],
    )
    for card in (old_gate, other_catalog, no_digest, writable):
        assert "target_options" not in card
        assert "exact command" in await osudo.refusal(
            card, duration="1h", scope="host", target_pattern=_TEMPLATE
        )


async def test_only_the_matched_template_may_be_granted_and_only_as_a_lasting_grant(osudo) -> None:
    card = await osudo.card(_PS)
    assert "only the exact command" in await osudo.refusal(
        card, duration="once", scope="host", target_pattern=_TEMPLATE
    )
    for other in ("template:docker-images@1", "template:docker-ps@2", "/usr/bin/docker *"):
        assert "exact command" in await osudo.refusal(
            card, duration="1h", scope="host", target_pattern=other
        )
    assert "everywhere" in await osudo.refusal(
        card, duration="1h", scope="everywhere", target_pattern=_TEMPLATE
    )
    assert "verified session" in await osudo.refusal(
        await osudo.card(_PS, unattributed=False, session_id=osudo.session_id),
        duration="1h",
        scope="session",
        target_pattern=_TEMPLATE,
    )


async def test_template_grant_covers_later_variants_until_revoked(osudo) -> None:
    card = await osudo.card(_PS)
    grant = await osudo.approve(
        card, duration="until_revoked", scope="host", target_pattern=_TEMPLATE
    )
    assert grant["target_pattern"] == _TEMPLATE
    assert grant["template"]["label"] == "docker ps"
    assert grant["exec_constraints"]["template_id"] == "docker-ps@1"
    assert not {"argv", "cwd", "nonce"} & set(grant["exec_constraints"])

    variant = ["/usr/bin/docker", "ps", "-q", "--filter", "name=web"]
    repeat = await osudo.submit(variant, cwd="/elsewhere")
    assert repeat.status_code == 200, repeat.text
    assert repeat.json()["status"] == "granted"
    token = repeat.json()["grant"]["signed_token"]
    claims = osudo.verify(token, variant, expected_cwd="/elsewhere")
    assert claims["template_id"] == "docker-ps@1"

    audit = (await osudo.client.get("/v1/approvals/audit", headers=osudo.owner)).json()["data"]
    used = next(e for e in audit if e["event_type"] == "grant_used")
    assert used["target"] == "/usr/bin/docker ps -q --filter name=web"
    assert used["detail"]["target_pattern"] == _TEMPLATE

    # Outside the template, another user, a changed binary, a gate that lacks it: a new card.
    for argv, change in [
        (["/usr/bin/docker", "images"], {}),
        (["/usr/bin/docker", "ps", "web"], {}),
        (_PS, {"caller_uid": 1001}),
        (_PS, {"argv0_sha256": "c" * 64}),
        (_PS, {"headers": {OSUDO_TEMPLATES_HEADER: "df@1"}}),
    ]:
        assert (await osudo.submit(argv, **change)).status_code == 202, (argv, change)

    live = (await osudo.client.get("/v1/approvals/grants", headers=osudo.owner)).json()["data"]
    assert [g["id"] for g in live] == [grant["id"]]
    revoked = await osudo.client.delete(f"/v1/approvals/grants/{grant['id']}", headers=osudo.owner)
    assert revoked.status_code == 200
    assert (await osudo.submit(variant)).status_code == 202


async def test_a_template_that_keeps_the_directory_binds_it(osudo) -> None:
    card = await osudo.card(["/usr/bin/du", "-sh"])
    grant = await osudo.approve(card, duration="1h", scope="host", target_pattern="template:du@1")
    assert grant["exec_constraints"]["cwd"] == "/srv/app"
    argv = ["/usr/bin/du", "-m", "/var"]
    assert (await osudo.submit(argv)).status_code == 200
    assert (await osudo.submit(argv, cwd="/elsewhere")).status_code == 202


async def test_session_scoped_template_grant_stays_in_its_session(osudo) -> None:
    session = {
        "unattributed": False,
        "session_id": osudo.session_id,
        "session_attribution_verified": True,
    }
    card = await osudo.card(_PS, **session)
    await osudo.approve(card, duration="1h", scope="session", target_pattern=_TEMPLATE)
    assert (await osudo.submit(_PS, **session)).status_code == 200
    forged = {**session, "session_attribution_verified": False}
    assert (await osudo.submit(_PS, **forged)).status_code == 202
    assert (await osudo.submit(_PS)).status_code == 202


async def test_approving_a_matched_command_once_signs_only_the_exact_command(osudo) -> None:
    nonce = secrets.token_hex(16)
    card = await osudo.card(_PS, request_nonce=nonce)
    grant = await osudo.approve(card, duration="once", scope="host")
    assert "template" not in grant
    claims = osudo.verify(grant["signed_token"], _PS, expected_nonce=nonce)
    assert claims["argv"] == _PS
    assert "template_id" not in claims
    assert (await osudo.submit(_PS)).status_code == 202


async def test_a_proof_for_the_exact_command_cannot_mint_the_template(osudo) -> None:
    card = await osudo.card(_PS)
    exact = {"duration": "1h", "scope": "host"}
    done = await reauth(
        osudo.client, approval(card["id"], **exact), password=_PASSWORD, headers=osudo.owner
    )
    resp = await osudo.client.post(
        f"/v1/approvals/requests/{card['id']}/approve",
        json={**exact, "target_pattern": _TEMPLATE, "reauth_proof": done.json()["proof"]},
        headers=osudo.owner,
    )
    assert resp.status_code == 403


async def test_the_confirmation_page_names_the_template(osudo) -> None:
    card = await osudo.card(_PS)
    chosen = osudo.broker.approval_action(
        request_id=card["id"],
        user_id="alice",
        duration="1h",
        scope="host",
        target_pattern=_TEMPLATE,
    )
    assert chosen.summary["template"]["label"] == "docker ps"
    exact = osudo.broker.approval_action(request_id=card["id"], user_id="alice", scope="host")
    assert "template" not in exact.summary


async def test_an_older_lasting_grant_for_an_interpreter_asks_again(osudo, monkeypatch) -> None:
    """The upgraded gate refuses such a grant offline; matching it would block the command."""
    argv = ["/usr/bin/python3", "/usr/local/sbin/report"]
    monkeypatch.setattr("omnigent.server.approval_broker.requires_one_shot", lambda _argv: False)
    await osudo.approve(await osudo.card(argv), duration="until_revoked", scope="host")
    assert (await osudo.submit(argv)).status_code == 202


async def test_an_exact_grant_matches_only_its_own_signed_target(osudo) -> None:
    argv = ["/usr/bin/systemctl", "restart", "web"]
    await osudo.approve(await osudo.card(argv), duration="1h", scope="host")
    (grant,) = osudo.broker.list_live_grants("alice")
    request: dict[str, Any] = {
        "user_id": "alice",
        "action_kind": "sudo",
        "session_id": None,
        "host_id": osudo.host_id,
        "now": grant.created_at,
        "exec_constraints": grant.exec_constraints,
    }
    assert grant_matches_request(grant, target="/usr/bin/systemctl restart web", **request)
    assert not grant_matches_request(grant, target="/usr/bin/systemctl stop web", **request)


async def test_a_grant_for_a_retired_template_asks_again(osudo, monkeypatch) -> None:
    card = await osudo.card(_PS)
    await osudo.approve(card, duration="until_revoked", scope="host", target_pattern=_TEMPLATE)
    monkeypatch.delitem(COMMAND_TEMPLATES, "docker-ps@1")
    assert (await osudo.submit(_PS)).status_code == 202


async def test_a_stored_template_grant_that_differs_from_its_token_never_matches(osudo) -> None:
    card = await osudo.card(_PS)
    await osudo.approve(card, duration="1h", scope="host", target_pattern=_TEMPLATE)
    (grant,) = osudo.broker.list_live_grants("alice")
    assert osudo.broker.signer.verify_grant(grant)
    for key, value in (("template_id", "docker-images@1"), ("argv0_sha256", "c" * 64)):
        assert grant.exec_constraints is not None
        tampered = {**grant.exec_constraints, key: value}
        changed = type(grant)(**{**grant.__dict__, "exec_constraints": tampered})
        assert not osudo.broker.signer.verify_grant(changed)
