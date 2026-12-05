"""Per-session-tree burn-rate budgets: inheritance, expiry, caps and the owner-only boundary."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.server.burn_rate_config import ScopeThresholds
from omnigent.server.circuit_breaker import FENCE_LABEL_KEY
from omnigent.server.circuit_breaker_budget import (
    BUDGET_LABEL_KEY,
    BudgetError,
    TreeBudget,
    apply_budget,
    build_budget,
)
from tests.server._breaker_app import ORIGIN, BreakerApp, build_breaker_app

DEFAULTS = ScopeThresholds(usd=5.0, weighted_tokens=1_500_000.0, raw_tokens=15_000_000.0)


@pytest.fixture(autouse=True)
def _allow_test_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_WS_ALLOWED_ORIGINS", ORIGIN)


def _budget_path(session: str) -> str:
    return f"/v1/circuit-breaker/budgets/{session}"


async def _child(app: BreakerApp, parent: str) -> str:
    return app.conversations.create_conversation(parent_conversation_id=parent).id


# -- pure rules ---------------------------------------------------------------


def _make(**kwargs) -> TreeBudget:
    args = {
        "base_usd": 5.0,
        "limit_usd": None,
        "multiplier": None,
        "exempt": False,
        "ttl_seconds": 3600.0,
        "granted_by": "alice",
        "now": 1000.0,
        **kwargs,
    }
    return build_budget("root", **args)


def test_a_budget_is_a_raise_within_the_caps() -> None:
    assert _make(limit_usd=15.0).limit_usd == 15.0
    assert _make(multiplier=3.0).limit_usd == 15.0
    assert _make(exempt=True).exempt
    assert _make(limit_usd=100.0).limit_usd == 100.0  # exactly 20x
    for bad in (
        {"limit_usd": 100.01},  # over 20x the base
        {"limit_usd": 5.0},  # not a raise
        {"limit_usd": 2.0},  # a lowering
        {"multiplier": 21.0},
        {"limit_usd": 10.0, "multiplier": 2.0},  # two choices
        {},  # none
        {"limit_usd": 10.0, "exempt": True},
        {"limit_usd": 10.0, "ttl_seconds": 25 * 3600.0},  # beyond 24h
        {"limit_usd": 10.0, "ttl_seconds": 0.0},
        {"limit_usd": float("inf")},
    ):
        with pytest.raises(BudgetError):
            _make(**bad)
    with pytest.raises(BudgetError):  # the USD limit is off: nothing to raise
        _make(base_usd=None, limit_usd=10.0)


def test_apply_budget_scales_or_exempts_and_expires() -> None:
    budget = _make(limit_usd=15.0)
    raised = apply_budget(DEFAULTS, budget, 1001.0)
    assert (raised.usd, raised.weighted_tokens, raised.raw_tokens) == (
        15.0,
        4_500_000.0,
        45_000_000.0,
    )
    exempt = apply_budget(DEFAULTS, _make(exempt=True), 1001.0)
    assert (exempt.usd, exempt.weighted_tokens, exempt.raw_tokens) == (None, None, None)
    assert apply_budget(DEFAULTS, budget, budget.expires_at) == DEFAULTS  # expired
    assert apply_budget(DEFAULTS, None, 0.0) == DEFAULTS


def test_a_budget_never_lowers_a_base_limit_already_above_it() -> None:
    raised_base = ScopeThresholds(usd=30.0, weighted_tokens=3_000_000.0, raw_tokens=None)
    out = apply_budget(raised_base, _make(limit_usd=15.0), 1001.0)
    assert (out.usd, out.weighted_tokens) == (30.0, 3_000_000.0)


def test_label_round_trip_and_garbage() -> None:
    budget = _make(limit_usd=15.0)
    assert TreeBudget.from_label("root", budget.to_label()) == budget
    exempt = _make(exempt=True)
    assert TreeBudget.from_label("root", exempt.to_label()) == exempt
    assert len(budget.to_label()) < 256
    for junk in (
        None,
        "",
        "nope",
        "{}",
        '{"by":"a","at":1,"until":2,"usd":-3}',
        "[1]",
        '{"by":"a","at":NaN,"until":2}',
        '{"by":"a","at":1,"until":Infinity}',
    ):
        assert TreeBudget.from_label("root", junk) is None


# -- through the server ---------------------------------------------------------


@pytest.mark.asyncio
async def test_a_budget_is_inherited_by_the_tree_and_lifts_the_default_limit(
    tmp_path: Path,
) -> None:
    with build_breaker_app(tmp_path) as app:
        root = await app.new_session(app.alice)
        child = await _child(app, root)
        async with app.client(app.alice) as client:
            put = await client.put(_budget_path(root), json={"limit_usd": 15, "ttl": "2h"})
            assert put.status_code == 200, put.text
            view = put.json()
            assert view["limit_usd"] == 15.0 and view["granted_by"] == "alice"
            assert view["expires_at"] - view["granted_at"] == 7200
            assert BUDGET_LABEL_KEY in app.conversations.get_conversation(root).labels

            # The child is under the root's budget: $6 is over $5 but under $15.
            app.burn(child, 6.0)
            await app.breaker.drain()
            assert app.breaker.fence_for_root(root) is None
            assert app.actions.interrupted == []
            # ... and the whole tree is still fenced past the budget.
            app.burn(child, 10.0)
            await app.breaker.drain()
            assert app.breaker.fence_for_root(root) is not None

            status = (await client.get("/v1/circuit-breaker/status")).json()
            assert [b["trip_id"] for b in status["budgets"]] == [root]
            assert (await client.get(_budget_path(child))).json()["trip_id"] == root


@pytest.mark.asyncio
async def test_an_exempt_tree_is_not_fenced_but_other_trees_still_are(tmp_path: Path) -> None:
    with build_breaker_app(tmp_path) as app:
        exempt = await app.new_session(app.alice, name="exempt")
        other = await app.new_session(app.alice, name="other")
        async with app.client(app.alice) as client:
            put = await client.put(_budget_path(exempt), json={"exempt": True, "ttl": "30m"})
            assert put.status_code == 200, put.text
            assert put.json()["exempt"] is True
        app.burn(exempt, 18.0)  # far over the $5 session limit, under the $25 user limit
        await app.breaker.drain()
        assert app.breaker.fence_for_root(exempt) is None
        # Another tree keeps the default limit.
        app.burn(other, 6.0)
        await app.breaker.drain()
        assert app.breaker.fence_for_root(other) is not None
        # A budget never relaxes the user-wide limit: the owner's fleet total still trips.
        app.burn(exempt, 40.0)
        await app.breaker.drain()
        assert app.breaker.fence_for_root(exempt) is not None


@pytest.mark.asyncio
async def test_a_budget_expires_and_the_default_limit_applies_again(tmp_path: Path) -> None:
    with build_breaker_app(tmp_path) as app:
        root = await app.new_session(app.alice)
        now = [app.breaker._clock()]
        app.breaker._clock = lambda: now[0]
        async with app.client(app.alice) as client:
            assert (
                await client.put(_budget_path(root), json={"limit_usd": 15, "ttl": "30m"})
            ).status_code == 200
        assert app.breaker.budget_for_root(root) is not None
        now[0] += 31 * 60
        assert app.breaker.budget_for_root(root) is None
        async with app.client(app.alice) as client:
            assert (await client.get(_budget_path(root))).json() is None
            assert (await client.get("/v1/circuit-breaker/status")).json()["budgets"] == []


@pytest.mark.asyncio
async def test_a_budget_survives_a_restart_through_its_label(tmp_path: Path) -> None:
    with build_breaker_app(tmp_path) as app:
        root = await app.new_session(app.alice)
        async with app.client(app.alice) as client:
            await client.put(_budget_path(root), json={"multiplier": 2, "ttl": "8h"})
        app.breaker._budgets.clear()
        app.breaker._no_budget.clear()
        budget = app.breaker.budget_for_root(root)
        assert budget is not None and budget.limit_usd == 10.0 and budget.granted_by == "alice"


@pytest.mark.asyncio
async def test_caps_and_bad_requests_are_refused(tmp_path: Path) -> None:
    with build_breaker_app(tmp_path) as app:
        root = await app.new_session(app.alice)
        async with app.client(app.alice) as client:
            for body in (
                {"limit_usd": 101},  # above 20x the $5 default
                {"limit_usd": 4},  # not a raise
                {"multiplier": 1},
                {},
                {"limit_usd": 10, "exempt": True},
                {"limit_usd": 10, "ttl": "7d"},  # not an allowed duration
                {"limit_usd": "lots"},
            ):
                res = await client.put(_budget_path(root), json=body)
                assert res.status_code in (400, 422), (body, res.text)
        assert app.breaker.budget_for_root(root) is None
        assert BUDGET_LABEL_KEY not in app.conversations.get_conversation(root).labels


@pytest.mark.asyncio
async def test_resume_with_a_budget_lifts_the_fence_without_a_snooze(tmp_path: Path) -> None:
    with build_breaker_app(tmp_path) as app:
        root = await app.new_session(app.alice)
        app.burn(root, 6.0)
        await app.breaker.drain()
        assert app.breaker.fence_for_root(root) is not None
        async with app.client(app.alice) as client:
            # A refused raise changes nothing: still fenced.
            refused = await client.post(
                f"/v1/circuit-breaker/trips/{root}/resume", json={"budget": {"limit_usd": 1000}}
            )
            assert refused.status_code == 400
            assert app.breaker.fence_for_root(root) is not None

            ok = await client.post(
                f"/v1/circuit-breaker/trips/{root}/resume",
                json={"budget": {"multiplier": 3, "ttl": "2h"}},
            )
            assert ok.status_code == 200, ok.text
            body = ok.json()
            assert body["lifted"] is True and body["snoozed_until"] is None
            assert body["budget"]["limit_usd"] == 15.0
        assert app.breaker.fence_for_root(root) is None
        assert app.breaker.snoozes_for("alice") == {}
        # The burn is still counted: the budget, not a snooze, now governs.
        app.burn(root, 10.0)
        await app.breaker.drain()
        assert app.breaker.fence_for_root(root) is not None


@pytest.mark.asyncio
async def test_grant_and_revoke_are_audited_on_the_session_stream(tmp_path: Path) -> None:
    with build_breaker_app(tmp_path) as app:
        events: list[dict] = []
        app.breaker._publish = lambda _sid, payload: events.append(payload)
        root = await app.new_session(app.alice)
        async with app.client(app.alice) as client:
            await client.put(_budget_path(root), json={"limit_usd": 12, "ttl": "2h"})
            revoked = await client.delete(_budget_path(root))
            assert revoked.json()["lifted"] is True
            again = await client.delete(_budget_path(root))
            assert again.json()["lifted"] is False
        grant, revoke = events
        assert grant["action"] == "budget_grant" and grant["conversation_id"] == root
        assert "alice" in grant["reason"] and "$12.00" in grant["reason"]
        assert revoke["action"] == "budget_revoke"
        assert BUDGET_LABEL_KEY not in app.conversations.get_conversation(root).labels
        assert app.breaker.budget_for_root(root) is None


# -- the security boundary --------------------------------------------------------


@pytest.mark.asyncio
async def test_an_agent_cannot_raise_exempt_or_resume_with_a_budget(tmp_path: Path) -> None:
    with build_breaker_app(tmp_path) as app:
        root = await app.new_session(app.alice)
        app.burn(root, 6.0)
        await app.breaker.drain()
        agent_calls = {
            "runner bearer": app.runner,
            "runner headers": {
                **app.alice,
                RUNNER_TUNNEL_TOKEN_HEADER: "tunnel-token",
                ORCHESTRATION_SOURCE_HEADER: root,
            },
            "runner bearer with headers": {**app.runner, ORCHESTRATION_SOURCE_HEADER: root},
        }
        for label, headers in agent_calls.items():
            async with app.client(headers) as client:
                for body in ({"limit_usd": 15}, {"exempt": True}):
                    put = await client.put(_budget_path(root), json=body)
                    assert put.status_code == 403, (label, put.text)
                delete = await client.delete(_budget_path(root))
                assert delete.status_code == 403, (label, delete.text)
                resume = await client.post(
                    f"/v1/circuit-breaker/trips/{root}/resume",
                    json={"budget": {"limit_usd": 15}},
                )
                assert resume.status_code == 403, (label, resume.text)
        assert app.breaker.budget_for_root(root) is None
        assert app.breaker.fence_for_root(root) is not None


@pytest.mark.asyncio
async def test_a_client_cannot_write_the_budget_label_directly(tmp_path: Path) -> None:
    from omnigent.errors import OmnigentError
    from omnigent.server.routes._sessions.helpers import _reject_server_reserved_label_seed

    forged = '{"by":"alice","at":1,"until":99999999999,"usd":99}'
    for at_creation in (True, False):
        with pytest.raises(OmnigentError, match="server-internal"):
            _reject_server_reserved_label_seed({BUDGET_LABEL_KEY: forged}, at_creation=at_creation)
    with build_breaker_app(tmp_path) as app:
        root = await app.new_session(app.alice)
        assert app.breaker.budget_for_root(root) is None
        assert FENCE_LABEL_KEY not in app.conversations.get_conversation(root).labels


@pytest.mark.asyncio
async def test_only_the_owner_can_manage_a_budget(tmp_path: Path) -> None:
    with build_breaker_app(tmp_path) as app:
        root = await app.new_session(app.alice)
        async with app.client(app.bob) as client:
            assert (await client.put(_budget_path(root), json={"exempt": True})).status_code in (
                403,
                404,
            )
            assert (await client.get(_budget_path(root))).status_code in (403, 404)
        assert app.breaker.budget_for_root(root) is None


@pytest.mark.asyncio
async def test_budgets_are_listed_only_to_their_owner_even_when_the_session_is_unknown(
    tmp_path: Path,
) -> None:
    with build_breaker_app(tmp_path) as app:
        root = await app.new_session(app.alice)
        async with app.client(app.alice) as client:
            await client.put(_budget_path(root), json={"limit_usd": 15})
        # The breaker no longer knows the session (excluded, deleted): still not Bob's to see.
        app.breaker._infos.clear()
        assert [b.root_conversation_id for b in app.breaker.budgets_for("alice")] == [root]
        assert app.breaker.budgets_for("bob") == []
        # With no known owner at all (the session is excluded or deleted), nobody sees it.
        app.breaker._info_for_id = lambda _root: None
        app.breaker._budget_owners.clear()
        assert app.breaker.budgets_for("alice") == []
        assert app.breaker.budgets_for("bob") == []
        async with app.client(app.bob) as client:
            assert (await client.get("/v1/circuit-breaker/status")).json()["budgets"] == []


@pytest.mark.asyncio
async def test_a_persisted_budget_is_listed_after_a_restart(tmp_path: Path) -> None:
    with build_breaker_app(tmp_path) as app:
        root = await app.new_session(app.alice)
        async with app.client(app.alice) as client:
            await client.put(_budget_path(root), json={"limit_usd": 15, "ttl": "8h"})
        # A restart: the breaker's memory is empty, only the session's label remains.
        b = app.breaker
        b._budgets.clear()
        b._no_budget.clear()
        b._budget_owners.clear()
        b._budgets_scanned.clear()
        b._infos.clear()
        async with app.client(app.alice) as client:
            status = (await client.get("/v1/circuit-breaker/status")).json()
            assert [x["trip_id"] for x in status["budgets"]] == [root]
            assert status["budgets"][0]["granted_by"] == "alice"
        async with app.client(app.bob) as client:
            assert (await client.get("/v1/circuit-breaker/status")).json()["budgets"] == []
