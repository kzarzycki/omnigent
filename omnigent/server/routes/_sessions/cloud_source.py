"""Checks on the cloud repo and environment a session create names."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from omnigent.acp_cloud_environment import (
    validate_cloud_environment_id,
    validate_cloud_ref,
    validate_cloud_remote_url,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harness_aliases import canonicalize_harness
from omnigent.server.schemas import SessionCreateInput


def _checked_cloud_source(
    body: SessionCreateInput,
    selected_harness: str | None,
    *,
    project_config: Mapping[str, Any] | None = None,
    caller_fields_set: frozenset[str] = frozenset(),
) -> tuple[str | None, str | None, str | None]:
    """Return validated ``(cloud_environment_id, remote_url, cloud_ref)`` for an ACP session.

    Explicit request fields are validated first (and rejected for non-ACP agents).
    For ACP agents, omitted fields inherit defaults from *project_config*
    (``cloud_environment_id``, ``remote_url`` or ``repository.url``, ``cloud_ref``
    or ``repository.branch``). An explicit JSON ``null`` in *caller_fields_set*
    suppresses inheritance.

    :raises OmnigentError: 400 when a field is malformed or set on a non-ACP agent.
    """

    is_acp = selected_harness is not None and canonicalize_harness(selected_harness) == "acp"

    def _validate_field(
        field_name: str,
        value: object,
        validator: Callable[[str], str],
    ) -> str:
        if not isinstance(value, str):
            raise OmnigentError(
                f"Invalid project config field {field_name!r}: Input should be a valid string",
                code=ErrorCode.INVALID_INPUT,
            )
        try:
            return validator(value)
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc

    env_id: str | None = None
    if body.cloud_environment_id is not None:
        if not is_acp:
            raise OmnigentError(
                "cloud_environment_id applies only to ACP agents such as acp:claude-cloud",
                code=ErrorCode.INVALID_INPUT,
            )
        env_id = _validate_field(
            "cloud_environment_id", body.cloud_environment_id, validate_cloud_environment_id
        )

    remote_url: str | None = None
    if body.remote_url is not None:
        if not is_acp:
            raise OmnigentError(
                "remote_url applies only to ACP agents such as acp:claude-cloud",
                code=ErrorCode.INVALID_INPUT,
            )
        remote_url = _validate_field("remote_url", body.remote_url, validate_cloud_remote_url)

    cloud_ref: str | None = None
    if body.cloud_ref is not None:
        if not is_acp:
            raise OmnigentError(
                "cloud_ref applies only to ACP agents such as acp:claude-cloud",
                code=ErrorCode.INVALID_INPUT,
            )
        cloud_ref = _validate_field("cloud_ref", body.cloud_ref, validate_cloud_ref)

    if not is_acp or not project_config:
        return env_id, remote_url, cloud_ref

    if (
        env_id is None
        and "cloud_environment_id" not in caller_fields_set
        and project_config.get("cloud_environment_id") is not None
    ):
        env_id = _validate_field(
            "cloud_environment_id",
            project_config["cloud_environment_id"],
            validate_cloud_environment_id,
        )

    parsed_repo = None
    if "repository" in project_config:
        from omnigent.server.managed_hosts import parse_project_repository

        try:
            parsed_repo = parse_project_repository(project_config["repository"])
        except ValueError:
            parsed_repo = None

    if remote_url is None and "remote_url" not in caller_fields_set:
        if project_config.get("remote_url") is not None:
            remote_url = _validate_field(
                "remote_url", project_config["remote_url"], validate_cloud_remote_url
            )
        elif parsed_repo is not None:
            remote_url = _validate_field("remote_url", parsed_repo.url, validate_cloud_remote_url)

    if cloud_ref is None and "cloud_ref" not in caller_fields_set:
        if project_config.get("cloud_ref") is not None:
            cloud_ref = _validate_field(
                "cloud_ref", project_config["cloud_ref"], validate_cloud_ref
            )
        elif (
            parsed_repo is not None
            and parsed_repo.branch
            and "remote_url" not in caller_fields_set
            and project_config.get("remote_url") is None
        ):
            cloud_ref = _validate_field("cloud_ref", parsed_repo.branch, validate_cloud_ref)

    return env_id, remote_url, cloud_ref
