"""The ``push_devices`` table migration and the model it must match."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.dialects import mysql, postgresql
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.schema import CreateTable

from omnigent.db.db_models import PUSH_TOKEN_MAX_STORED_BYTES, SqlPushDevice
from omnigent.db.enum_codecs import PUSH_DEVICE_PLATFORM, PUSH_NOTIFY_FILTER
from omnigent.db.envelope import seal_text
from omnigent.db.utils import _build_alembic_config, get_or_create_engine

_REVISION = "b7d2e4f6a801"  # pragma: allowlist secret
_PREVIOUS = "ab3860c1d2e3"  # pragma: allowlist secret
_DEVICES = SqlPushDevice.__table__
_PHONE = "11111111111111111111111111111111"
_OTHER_PHONE = "22222222222222222222222222222222"


def _row(token: str = "phone-address", **overrides: object) -> dict[str, object]:
    return {
        "workspace_id": 0,
        "installation_id": _PHONE,
        "user_id": "alice",
        "platform": PUSH_DEVICE_PLATFORM["android"],
        "token": token,
        "token_sha256": hashlib.sha256(token.encode()).digest(),
        "notify_filter": PUSH_NOTIFY_FILTER["all"],
        "hold_for_background_work": False,
        "created_at": 1,
        "updated_at": 1,
        **overrides,
    }


def _migrate(engine: sa.Engine, revision: str, *, down: bool = False) -> None:
    config = _build_alembic_config(str(engine.url))
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        (command.downgrade if down else command.upgrade)(config, revision)


def _shape(engine: sa.Engine) -> dict[str, object]:
    inspector = sa.inspect(engine)
    return {
        "columns": [
            (column["name"], str(column["type"]), column["nullable"], column["default"])
            for column in inspector.get_columns("push_devices")
        ],
        "primary_key": inspector.get_pk_constraint("push_devices")["constrained_columns"],
        "indexes": sorted(
            (str(index["name"]), index["column_names"], bool(index["unique"]))
            for index in inspector.get_indexes("push_devices")
        ),
        "checks": sorted(
            (str(check["name"]), " ".join(check["sqltext"].split()))
            for check in inspector.get_check_constraints("push_devices")
        ),
    }


def test_upgrade_creates_the_table_and_downgrade_drops_it(tmp_path: Path) -> None:
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'push.db'}")
    try:
        _migrate(engine, _PREVIOUS)
        assert not sa.inspect(engine).has_table("push_devices")

        _migrate(engine, _REVISION)

        shape = _shape(engine)
        assert shape["primary_key"] == ["workspace_id", "installation_id"]
        assert shape["indexes"] == [
            ("ix_push_devices_user", ["workspace_id", "user_id", "installation_id"], False),
            ("uq_push_devices_token_sha256", ["workspace_id", "token_sha256"], True),
        ]
        with engine.begin() as connection:
            connection.execute(_DEVICES.insert().values(**_row()))
            assert connection.execute(sa.select(_DEVICES.c.token)).scalar_one() == "phone-address"
            stored = connection.execute(sa.text("SELECT token FROM push_devices")).scalar_one()
            assert stored == seal_text("phone-address")

        _migrate(engine, _PREVIOUS, down=True)
        assert not sa.inspect(engine).has_table("push_devices")
    finally:
        engine.dispose()


def test_a_table_created_from_the_model_matches_the_migration(tmp_path: Path) -> None:
    """Fresh CockroachDB databases are created from the models, then stamped at head."""
    migrated = sa.create_engine(f"sqlite:///{tmp_path / 'migrated.db'}")
    bootstrapped = sa.create_engine(f"sqlite:///{tmp_path / 'bootstrapped.db'}")
    try:
        _migrate(migrated, _REVISION)
        _DEVICES.create(bootstrapped)

        assert _shape(bootstrapped) == _shape(migrated)
    finally:
        migrated.dispose()
        bootstrapped.dispose()


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("workspace_id", "text"),
        ("installation_id", b"short"),
        ("user_id", "u" * 513),
        ("token", b"x" * (PUSH_TOKEN_MAX_STORED_BYTES + 1)),
        ("token_sha256", b"x" * 33),
        ("hold_for_background_work", "text"),
        ("created_at", "text"),
        ("updated_at", "text"),
    ],
)
def test_sqlite_rejects_an_out_of_bound_value(tmp_path: Path, column: str, value: object) -> None:
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'bounds.db'}")
    raw = {**_row(), "installation_id": bytes.fromhex(_PHONE), "token": seal_text("phone-address")}
    names = ", ".join(raw)
    insert = sa.text(
        f"INSERT INTO push_devices ({names}) VALUES ({', '.join(':' + name for name in raw)})"
    )
    try:
        _migrate(engine, _REVISION)
        with pytest.raises(IntegrityError, match=f"ck_push_devices_{column}"):
            with engine.begin() as connection:
                connection.execute(insert, {**raw, column: value})
        with engine.begin() as connection:
            connection.execute(insert, raw)
    finally:
        engine.dispose()


def test_columns_declare_their_bounds_per_engine() -> None:
    mysql_ddl = str(CreateTable(_DEVICES).compile(dialect=mysql.dialect()))
    postgresql_ddl = str(CreateTable(_DEVICES).compile(dialect=postgresql.dialect()))

    exact = "CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NOT NULL"
    assert "installation_id BINARY(16) NOT NULL" in mysql_ddl
    assert f"user_id VARCHAR(128) {exact}" in mysql_ddl
    assert f"token VARBINARY({PUSH_TOKEN_MAX_STORED_BYTES}) NOT NULL" in mysql_ddl
    assert "token_sha256 BINARY(32) NOT NULL" in mysql_ddl
    platforms = ", ".join(str(code) for code in sorted(PUSH_DEVICE_PLATFORM.values()))
    filters = ", ".join(str(code) for code in sorted(PUSH_NOTIFY_FILTER.values()))
    for ddl in (mysql_ddl, postgresql_ddl):
        assert "DEFAULT" not in ddl
        assert f"CHECK (platform IN ({platforms}))" in ddl
        assert f"CHECK (notify_filter IN ({filters}))" in ddl


def test_one_token_has_one_row_on_this_engine(db_uri: str) -> None:
    engine = get_or_create_engine(db_uri)
    with engine.begin() as connection:
        connection.execute(_DEVICES.insert().values(**_row()))
    with pytest.raises((IntegrityError, OperationalError)):
        with engine.begin() as connection:
            connection.execute(
                _DEVICES.insert().values(**_row(installation_id=_OTHER_PHONE, user_id="bob"))
            )


@pytest.mark.parametrize("column", ["platform", "notify_filter"])
def test_an_unknown_code_is_rejected_on_this_engine(db_uri: str, column: str) -> None:
    engine = get_or_create_engine(db_uri)
    # CockroachDB names the expression instead of the constraint.
    violation = rf"ck_push_devices_{column}|CHECK constraint \({column} IN"
    with pytest.raises((IntegrityError, OperationalError), match=violation):
        with engine.begin() as connection:
            connection.execute(_DEVICES.insert().values(**_row(**{column: 9})))
