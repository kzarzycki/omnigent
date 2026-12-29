"""Phones registered to receive push notices."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from omnigent.db.account_authority import require_active_account
from omnigent.db.db_models import SqlPushDevice, current_workspace_id
from omnigent.db.enum_codecs import PUSH_DEVICE_PLATFORM, PUSH_NOTIFY_FILTER
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import RESERVED_USER_LOCAL

#: Phones one user may have; registering another drops the one registered longest ago.
MAX_DEVICES_PER_USER = 20
PUSH_TOKEN_MAX_BYTES = 4096

_PLATFORM_NAMES = {code: name for name, code in PUSH_DEVICE_PLATFORM.items()}
_FILTER_NAMES = {code: name for name, code in PUSH_NOTIFY_FILTER.items()}


@dataclass(frozen=True)
class PushDevice:
    """One phone and what it wants to be told."""

    platform: str
    token: str
    notify_filter: str
    hold_for_background_work: bool

    def __repr__(self) -> str:
        """Leave the token out, so a logged device never carries it."""
        return f"PushDevice(platform={self.platform!r}, notify_filter={self.notify_filter!r})"


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


class PushDeviceStore:
    """Read and write ``push_devices``; ``user_id=None`` is single-user mode."""

    def __init__(self, storage_location: str) -> None:
        """
        :param storage_location: SQLAlchemy URI of the Omnigent database.
        """
        self._engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.push_device_store"
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.push_device_store", immediate=True
        )

    def register(self, user_id: str | None, installation_id: str, device: PushDevice) -> None:
        """
        Add this phone for *user_id*, or replace what it registered before.

        A phone that another user registered moves here when it sends the same token,
        which only that phone knows.

        :raises OmnigentError: ``CONFLICT`` when the installation id is another user's.
        """
        owner = user_id or RESERVED_USER_LOCAL
        digest = _digest(device.token)

        def write(session: Session) -> None:
            require_active_account(session, user_id)
            workspace_id = current_workspace_id()
            row = session.get(SqlPushDevice, (workspace_id, installation_id))
            if row is not None and row.user_id != owner and row.token_sha256 != digest:
                raise OmnigentError(
                    "This installation is registered to another user", code=ErrorCode.CONFLICT
                )
            session.execute(
                delete(SqlPushDevice).where(
                    SqlPushDevice.workspace_id == workspace_id,
                    SqlPushDevice.token_sha256 == digest,
                    SqlPushDevice.installation_id != installation_id,
                )
            )
            now = now_epoch()
            if row is None:
                row = SqlPushDevice(
                    workspace_id=workspace_id, installation_id=installation_id, created_at=now
                )
                session.add(row)
            row.user_id = owner
            row.platform = PUSH_DEVICE_PLATFORM[device.platform]
            row.token = device.token
            row.token_sha256 = digest
            row.notify_filter = PUSH_NOTIFY_FILTER[device.notify_filter]
            row.hold_for_background_work = device.hold_for_background_work
            row.updated_at = now
            session.flush()
            self._drop_oldest_over_limit(session, workspace_id, owner, installation_id)

        run_write_transaction(self._session_immediate, "register_device", write)

    @staticmethod
    def _drop_oldest_over_limit(
        session: Session, workspace_id: int, owner: str, installation_id: str
    ) -> None:
        rows = session.execute(
            select(SqlPushDevice.installation_id, SqlPushDevice.updated_at)
            .where(SqlPushDevice.workspace_id == workspace_id, SqlPushDevice.user_id == owner)
            .order_by(SqlPushDevice.installation_id)
            .limit(MAX_DEVICES_PER_USER + 1)
        ).all()
        if len(rows) <= MAX_DEVICES_PER_USER:
            return
        oldest = min(
            (row for row in rows if row.installation_id != installation_id),
            key=lambda row: row.updated_at,
        )
        session.execute(
            delete(SqlPushDevice).where(
                SqlPushDevice.workspace_id == workspace_id,
                SqlPushDevice.installation_id == oldest.installation_id,
            )
        )

    def unregister(self, user_id: str | None, installation_id: str) -> None:
        """Forget this phone if it is *user_id*'s; otherwise do nothing."""
        with self._session("unregister_device") as session:
            session.execute(
                delete(SqlPushDevice).where(
                    SqlPushDevice.workspace_id == current_workspace_id(),
                    SqlPushDevice.installation_id == installation_id,
                    SqlPushDevice.user_id == (user_id or RESERVED_USER_LOCAL),
                )
            )

    def forget_token(self, token: str) -> None:
        """Forget the phone whose token the push service no longer knows."""
        with self._session("forget_device_token") as session:
            session.execute(
                delete(SqlPushDevice).where(
                    SqlPushDevice.workspace_id == current_workspace_id(),
                    SqlPushDevice.token_sha256 == _digest(token),
                )
            )

    def list_for_user(self, user_id: str | None) -> list[PushDevice]:
        """The user's phones."""
        with self._session("list_user_devices") as session:
            rows = session.scalars(
                select(SqlPushDevice)
                .where(
                    SqlPushDevice.workspace_id == current_workspace_id(),
                    SqlPushDevice.user_id == (user_id or RESERVED_USER_LOCAL),
                )
                .order_by(SqlPushDevice.installation_id)
                .limit(MAX_DEVICES_PER_USER + 1)
            ).all()
            return [
                PushDevice(
                    platform=_PLATFORM_NAMES[row.platform],
                    token=row.token,
                    notify_filter=_FILTER_NAMES[row.notify_filter],
                    hold_for_background_work=row.hold_for_background_work,
                )
                for row in rows
            ]
