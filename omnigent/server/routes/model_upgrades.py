"""The owner's answer to a model-upgrade card in their Inbox."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict

from omnigent.server.auth import AuthProvider
from omnigent.server.model_upgrade import ModelUpgrades
from omnigent.server.routes._auth_helpers import require_human_caller, require_user


class ModelUpgradeAnswer(BaseModel):
    """Body for ``POST /v1/model-upgrades/{item_id}``.

    :param decision: ``"upgrade"`` moves the caller's default and open sessions to the newer
        version; ``"keep"`` changes nothing, and this version is not offered again.
    """

    model_config = ConfigDict(extra="forbid")

    decision: Literal["upgrade", "keep"]


class ModelUpgradeAnswerResponse(BaseModel):
    """What the answer changed.

    :param defaults_updated: Whether the caller's new-session default moved.
    :param sessions_updated: How many open sessions moved; a busy one switches when its turn ends.
    """

    decision: Literal["upgrade", "keep"]
    defaults_updated: bool
    sessions_updated: int


def create_model_upgrades_router(
    upgrades: ModelUpgrades, auth_provider: AuthProvider | None = None
) -> APIRouter:
    """Build the router.

    :param upgrades: Applies the answers.
    :param auth_provider: Identifies the caller; ``None`` is single-user mode.
    """
    router = APIRouter()

    @router.post("/model-upgrades/{item_id}", response_model=ModelUpgradeAnswerResponse)
    async def answer_model_upgrade(
        request: Request, item_id: str, body: ModelUpgradeAnswer
    ) -> ModelUpgradeAnswerResponse:
        """Upgrade the caller's default and open sessions, or keep the current version."""
        user = require_user(request, auth_provider)
        require_human_caller(request, auth_provider, action="Answering a model upgrade")
        result = await upgrades.answer(user, item_id, body.decision)
        return ModelUpgradeAnswerResponse(
            decision=result.decision,
            defaults_updated=result.defaults_updated,
            sessions_updated=result.sessions_updated,
        )

    return router
