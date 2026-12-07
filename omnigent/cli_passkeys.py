"""CLI helpers for passkey enrolment on servers without passwords (header / OIDC / single-user)."""

from __future__ import annotations

import click

from omnigent.server.auth import RESERVED_USER_LOCAL


@click.group(name="passkeys", help="Manage WebAuthn passkey enrolment for the approval broker.")
def passkeys_group() -> None:
    """Passkey enrolment commands run on the server machine."""


@passkeys_group.command(
    name="enroll-code",
    help="Mint a one-time enrolment code for enrolling the first passkey without a password.",
)
@click.option(
    "--user",
    "user_id",
    default=RESERVED_USER_LOCAL,
    show_default=True,
    help="User ID enrolling their first passkey (e.g. email in OIDC/header mode, or 'local').",
)
@click.option(
    "--ttl",
    "ttl_seconds",
    type=int,
    default=600,
    show_default=True,
    help="Lifetime of the one-time enrolment code in seconds.",
)
@click.option(
    "--database-uri",
    default=None,
    help="Server database URI (defaults to OMNIGENT_DATABASE_URI or ~/.omnigent/chat.db).",
)
def enroll_code_cmd(user_id: str, ttl_seconds: int, database_uri: str | None) -> None:
    """Mint and print a short-lived single-use enrolment code stored hashed in the server DB."""
    import os
    from pathlib import Path

    from omnigent.server.step_up import PASSKEYS_OFF_MESSAGE, passkeys_allowed
    from omnigent.stores.approval_store import SqlAlchemyApprovalStore

    try:
        allowed = passkeys_allowed()
    except RuntimeError as exc:
        raise click.ClickException(str(exc)) from exc
    if not allowed:
        raise click.ClickException(PASSKEYS_OFF_MESSAGE)

    db_uri = (
        database_uri
        or os.environ.get("OMNIGENT_DATABASE_URI")
        or f"sqlite:///{Path.home() / '.omnigent' / 'chat.db'}"
    )
    store = SqlAlchemyApprovalStore(db_uri)
    code, expires_at = store.create_enrolment_code(user_id, ttl_seconds=ttl_seconds)
    click.echo(f"User:       {user_id}")
    click.echo(f"Code:       {code}")
    click.echo(f"Expires at: {expires_at} (single-use; paste into Settings -> Passkeys)")
