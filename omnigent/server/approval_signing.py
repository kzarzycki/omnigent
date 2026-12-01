"""EdDSA (Ed25519) grant signing and WebAuthn challenge derivation.

Grants produced by the approval broker are signed as EdDSA JWTs using a
server-side Ed25519 private key that never leaves the server. Enforcement
points verify grants against the published public key (JWK or PEM).
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import stat
import time
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from omnigent.stores.approval_store import ApprovalGrant

_logger = logging.getLogger(__name__)

SIGNING_KEY_ENV_VAR = "OMNIGENT_APPROVAL_SIGNING_KEY"
_SIGNING_KEY_FILENAME = "approval-signing-key.pem"
_REQUIRED_GRANT_CLAIMS = ["jti", "sub", "act", "tgt", "scp", "dur", "iat"]


def _b64u_nopad(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_decode(encoded: str) -> bytes:
    padding = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + padding)


def derive_approval_challenge(
    *,
    nonce: bytes,
    request_id: str,
    user_id: str,
    action_kind: str,
    target_pattern: str,
    duration: str,
    scope_type: str,
    scope_value: str | None,
    exec_constraints: dict[str, Any] | None = None,
) -> bytes:
    """Derive a 32-byte WebAuthn challenge cryptographically bound to one approval card.

    Changing any bound field (request id, action, target pattern, duration,
    scope, or structured sudo execution constraints) yields a different
    challenge so an assertion signed for one card or narrower scope can never
    verify for another.
    """
    body: dict[str, Any] = {
        "v": 1,
        "purpose": "approval",
        "nonce": _b64u_nopad(nonce),
        "request_id": request_id,
        "user_id": user_id,
        "action_kind": action_kind,
        "target_pattern": target_pattern,
        "duration": duration,
        "scope_type": scope_type,
        "scope_value": scope_value,
    }
    if exec_constraints is not None:
        body["exec_constraints"] = exec_constraints
    payload = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).digest()


def derive_add_passkey_challenge(*, nonce: bytes, user_id: str) -> bytes:
    """Derive a 32-byte WebAuthn challenge for proving possession of an existing passkey."""
    payload = json.dumps(
        {
            "v": 1,
            "purpose": "add_passkey",
            "nonce": _b64u_nopad(nonce),
            "user_id": user_id,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).digest()


def _parse_private_key(raw: str) -> Ed25519PrivateKey:
    text = raw.strip()
    if text.startswith("-----BEGIN"):
        loaded = serialization.load_pem_private_key(text.encode("utf-8"), password=None)
        if not isinstance(loaded, Ed25519PrivateKey):
            raise ValueError("Approval signing key must be an Ed25519 private key")
        return loaded
    seed = _b64u_decode(text)
    if len(seed) != 32:
        raise ValueError("Raw Ed25519 approval signing key must decode to 32 bytes")
    return Ed25519PrivateKey.from_private_bytes(seed)


def resolve_default_signing_key_dir() -> Path:
    """Return the persistent directory the signing key lives in by default.

    Used when the server is started without an explicit key directory, so a
    restart reloads the same key (and ``kid``) rather than minting a new one
    that every pinned enforcement point would reject. Resolution mirrors the
    server's other persistent state:

    1. The parent of ``OMNIGENT_ADMIN_CREDENTIALS_PATH`` (the Docker volume).
    2. ``OMNIGENT_DATA_DIR`` (the data-isolation override; pytest sets it).
    3. ``~/.omnigent``.

    :returns: The directory; not created here.
    """
    explicit_creds = os.environ.get("OMNIGENT_ADMIN_CREDENTIALS_PATH", "").strip()
    if explicit_creds:
        return Path(explicit_creds).parent
    data_dir = os.environ.get("OMNIGENT_DATA_DIR", "").strip()
    if data_dir:
        return Path(data_dir).expanduser()
    return Path.home() / ".omnigent"


def load_or_generate_grant_signing_key(
    data_dir: str | os.PathLike[str] | None = None,
) -> Ed25519PrivateKey:
    """Load the server's Ed25519 grant signing key or persist a fresh one.

    Order:
    1. ``OMNIGENT_APPROVAL_SIGNING_KEY`` env var (PEM or base64url 32-byte seed).
    2. ``<data_dir>/approval-signing-key.pem`` when *data_dir* is provided.
    3. Freshly generated Ed25519 key, persisted with ``0o600`` when *data_dir* is set.
    """
    env_value = os.environ.get(SIGNING_KEY_ENV_VAR, "").strip()
    if env_value:
        return _parse_private_key(env_value)

    if data_dir is None:
        return Ed25519PrivateKey.generate()

    path = Path(data_dir) / _SIGNING_KEY_FILENAME
    if path.exists():
        return _parse_private_key(path.read_text(encoding="utf-8"))

    private_key = Ed25519PrivateKey.generate()
    pem_bytes = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        os.write(fd, pem_bytes)
    finally:
        os.close(fd)
    _logger.info(
        "approval_broker: minted Ed25519 grant signing key at %s "
        "(set %s to share across instances)",
        path,
        SIGNING_KEY_ENV_VAR,
    )
    return private_key


def public_key_from_jwk(jwk: dict[str, Any]) -> Ed25519PublicKey:
    """Reconstruct an :class:`Ed25519PublicKey` from a published OKP JWK."""
    if jwk.get("kty") != "OKP" or jwk.get("crv") != "Ed25519":
        raise ValueError("Unsupported JWK: expected OKP/Ed25519")
    x = jwk.get("x")
    if not isinstance(x, str) or not x:
        raise ValueError("JWK is missing 'x' public key coordinate")
    raw = _b64u_decode(x)
    return Ed25519PublicKey.from_public_bytes(raw)


def verify_grant_token(
    token: str,
    public_key: Ed25519PublicKey | dict[str, Any] | str,
    *,
    now: int | None = None,
) -> dict[str, Any]:
    """Verify an EdDSA-signed grant JWT and return its decoded claims.

    :param token: Compact JWS string issued by :class:`GrantSigner`.
    :param public_key: Server's Ed25519 public key (key object, JWK dict, or PEM string).
    :param now: Optional Unix epoch override used to check ``exp`` deterministically.
    :returns: Verified JWT payload dictionary.
    :raises jwt.InvalidTokenError: If the signature, algorithm, claims, or expiry fail.
    """
    key: Ed25519PublicKey
    if isinstance(public_key, Ed25519PublicKey):
        key = public_key
    elif isinstance(public_key, dict):
        key = public_key_from_jwk(public_key)
    else:
        loaded = serialization.load_pem_public_key(public_key.encode("utf-8"))
        if not isinstance(loaded, Ed25519PublicKey):
            raise jwt.InvalidKeyError("Expected an Ed25519 public key")
        key = loaded

    claims = jwt.decode(
        token,
        key,
        algorithms=["EdDSA"],
        options={
            "require": _REQUIRED_GRANT_CLAIMS,
            "verify_exp": now is None,
        },
    )
    if now is not None:
        exp = claims.get("exp")
        if exp is not None and int(exp) <= now:
            raise jwt.ExpiredSignatureError("Grant signature has expired")
    return claims


class GrantSigner:
    """Signs approval grants with EdDSA (Ed25519) and publishes the verifying public key."""

    def __init__(self, private_key: Ed25519PrivateKey | None = None) -> None:
        self._private_key = private_key or Ed25519PrivateKey.generate()
        self._public_key = self._private_key.public_key()
        raw_public = self._public_key.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        self._raw_public = raw_public
        self._kid = _b64u_nopad(hashlib.sha256(raw_public).digest()[:12])

    @property
    def kid(self) -> str:
        return self._kid

    @property
    def public_key(self) -> Ed25519PublicKey:
        return self._public_key

    def public_jwk(self) -> dict[str, str]:
        return {
            "kty": "OKP",
            "crv": "Ed25519",
            "use": "sig",
            "alg": "EdDSA",
            "kid": self._kid,
            "x": _b64u_nopad(self._raw_public),
        }

    def public_pem(self) -> str:
        return self._public_key.public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("ascii")

    def sign_grant_claims(
        self,
        *,
        grant_id: str,
        user_id: str,
        action_kind: str,
        target_pattern: str,
        scope_type: str,
        scope_value: str | None,
        duration_kind: str,
        created_at: int,
        expires_at: int | None,
        exec_constraints: dict[str, Any] | None = None,
    ) -> str:
        payload: dict[str, Any] = {
            "jti": grant_id,
            "sub": user_id,
            "act": action_kind,
            "tgt": target_pattern,
            "scp": scope_type,
            "scv": scope_value,
            "dur": duration_kind,
            "iat": created_at,
        }
        if expires_at is not None:
            payload["exp"] = expires_at
        if exec_constraints is not None:
            for key in ("hid", "argv", "cwd", "ruid", "rgid", "cuid"):
                if key in exec_constraints:
                    payload[key] = exec_constraints[key]
            if duration_kind == "once" and exec_constraints.get("nonce"):
                payload["nonce"] = exec_constraints["nonce"]
            if exec_constraints.get("argv0_sha256"):
                payload["argv0_sha256"] = exec_constraints["argv0_sha256"]
        return jwt.encode(
            payload,
            self._private_key,
            algorithm="EdDSA",
            headers={"kid": self._kid},
        )

    def verify_grant(self, grant: ApprovalGrant, *, now: int | None = None) -> bool:
        """Verify that *grant*'s stored token is validly signed and matches its stored fields."""
        check_now = now if now is not None else int(time.time())
        try:
            claims = verify_grant_token(grant.signed_token, self._public_key, now=check_now)
        except jwt.InvalidTokenError:
            return False
        if not (
            claims.get("jti") == grant.id
            and claims.get("sub") == grant.user_id
            and claims.get("act") == grant.action_kind
            and claims.get("tgt") == grant.target_pattern
            and claims.get("scp") == grant.scope_type
            and claims.get("scv") == grant.scope_value
            and claims.get("dur") == grant.duration_kind
            and claims.get("iat") == grant.created_at
            and claims.get("exp") == grant.expires_at
        ):
            return False
        if grant.exec_constraints is not None:
            for key in ("hid", "argv", "cwd", "ruid", "rgid", "cuid"):
                if (
                    key in grant.exec_constraints
                    and claims.get(key) != grant.exec_constraints[key]
                ):
                    return False
        return True
