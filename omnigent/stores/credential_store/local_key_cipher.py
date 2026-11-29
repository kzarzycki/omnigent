"""Local-key AEAD :class:`SecretCipher` for self-hosted deployments.

Provides per-user, per-row authenticated encryption at rest using HKDF-SHA256
key derivation and AES-256-GCM without requiring AWS KMS or HashiCorp Vault.
Designed to be provider-agnostic across any self-hosted server deployment (e.g.
bare metal, Docker/Compose secrets, VMs, or Kubernetes ``Secret`` mounts) where
the server process reads a 256-bit key encryption key (KEK) or JSON keyring
from a private file isolated from dynamic execution hosts.

Each encryption derives a unique 256-bit data key from
``(master_key, salt=nonce, info=canonical_context)`` and authenticates the
canonical row identity ``(workspace_id, user_id, provider, account_id)`` as
AES-GCM AAD. Ciphertexts carry the key identifier so key rotation can add a
new primary key while retaining older keys for decryption::

    oslocalv1:<b64url(key_id)>:<b64url(nonce_12B)>:<b64url(ciphertext_and_tag)>

Per-row failures (wrong context, tampered/corrupt blob) return ``None``
(degrading to reconnect); store-wide misconfigurations (unknown key ID after a
key file repoint) raise :class:`ValueError` so recoverable rows are never
silently treated as disconnected.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from collections.abc import Mapping
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from omnigent.stores.credential_store.secret_cipher import (
    SecretContext,
    b64u_decode,
    b64u_encode,
    canonical_context_bytes,
)

_logger = logging.getLogger(__name__)

#: Path to a KEK file (either a raw/base64/hex 32-byte key or a JSON keyring
#: ``{"primary": "<kid>", "keys": {"<kid>": "<b64-or-hex-32-bytes>"}}``).
CREDENTIAL_KEY_FILE_ENV_VAR = "OMNIGENT_CREDENTIAL_KEY_FILE"

_ENVELOPE_PREFIX = "oslocalv1"
_HKDF_INFO_PREFIX = b"omnigent:credential:v1:"
_NONCE_BYTES = 12
_KEY_BYTES = 32
_DEFAULT_KEY_ID = "default"


def _derive_row_key(master_key: bytes, *, nonce: bytes, context_bytes: bytes) -> bytes:
    """Derive a per-row, per-encryption 256-bit key bound to *context_bytes*."""
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=_KEY_BYTES,
        salt=nonce,
        info=_HKDF_INFO_PREFIX + context_bytes,
    )
    return hkdf.derive(master_key)


def _decode_key_material(raw: str) -> bytes:
    """Decode a base64/base64url or hex 32-byte key."""
    stripped = raw.strip()
    has_std = "+" in stripped or "/" in stripped
    has_url = "-" in stripped or "_" in stripped
    if stripped and not (has_std and has_url) and len(stripped) % 4 != 1:
        padded = stripped + "=" * (-len(stripped) % 4)
        try:
            raw_ascii = padded.encode("ascii")
            decoded = (
                base64.b64decode(raw_ascii, altchars=b"-_", validate=True)
                if has_url
                else base64.b64decode(raw_ascii, validate=True)
            )
            if len(decoded) == _KEY_BYTES:
                return decoded
        except ValueError:
            pass
    if len(stripped) == _KEY_BYTES * 2 and stripped.isascii():
        try:
            decoded = bytes.fromhex(stripped)
            if len(decoded) == _KEY_BYTES:
                return decoded
        except ValueError:
            pass
    raise ValueError(
        f"Credential key must decode to exactly {_KEY_BYTES} bytes "
        "(base64/base64url or 64-char hex)."
    )


def load_local_keyring(key_file: Path) -> tuple[str, dict[str, bytes]]:
    """Load ``(primary_key_id, {key_id: key_bytes})`` from *key_file*.

    Accepts:
    - a JSON keyring ``{"primary": "v2", "keys": {"v1": "<b64>", "v2": "<b64>"}}``;
    - a single base64/base64url/hex 32-byte key (assigned key ID ``"default"``); or
    - raw 32 binary bytes (assigned key ID ``"default"``).
    """
    raw_bytes = key_file.read_bytes()
    if len(raw_bytes) == _KEY_BYTES:
        return _DEFAULT_KEY_ID, {_DEFAULT_KEY_ID: raw_bytes}
    text = raw_bytes.decode("utf-8").strip()
    if text.startswith("{"):
        parsed = json.loads(text)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("keys"), dict):
            raise ValueError("JSON credential keyring must be an object with a 'keys' mapping.")
        raw_keys = parsed["keys"]
        if not raw_keys:
            raise ValueError("JSON credential keyring 'keys' mapping must not be empty.")
        keys: dict[str, bytes] = {}
        for kid, val in raw_keys.items():
            if not isinstance(kid, str) or not kid:
                raise ValueError("JSON credential keyring key IDs must be non-empty strings.")
            if not isinstance(val, str):
                raise ValueError(f"JSON credential keyring key {kid!r} must be a string.")
            keys[kid] = _decode_key_material(val)
        primary = parsed.get("primary")
        if not isinstance(primary, str) or not primary or primary not in keys:
            raise ValueError("JSON credential keyring 'primary' must name a key in 'keys'.")
        return primary, keys
    return _DEFAULT_KEY_ID, {_DEFAULT_KEY_ID: _decode_key_material(text)}


def build_local_key_secret_cipher() -> LocalKeySecretCipher | None:
    """Build :class:`LocalKeySecretCipher` from ``OMNIGENT_CREDENTIAL_KEY_FILE``, or ``None``."""
    raw_path = os.environ.get(CREDENTIAL_KEY_FILE_ENV_VAR, "").strip()
    if not raw_path:
        return None
    primary, keys = load_local_keyring(Path(raw_path).expanduser())
    return LocalKeySecretCipher(keys, primary_key_id=primary)


class LocalKeySecretCipher:
    """:class:`SecretCipher` backed by HKDF-SHA256 + AES-256-GCM with key-ID rotation.

    :param keys: Mapping of ``key_id -> 32-byte key``.
    :param primary_key_id: Key ID used for new encryptions (must exist in *keys*).
    """

    def __init__(
        self,
        keys: Mapping[str, bytes],
        *,
        primary_key_id: str = _DEFAULT_KEY_ID,
    ) -> None:
        if primary_key_id not in keys:
            raise ValueError(f"primary_key_id {primary_key_id!r} is not present in keys")
        for kid, material in keys.items():
            if (
                not kid
                or not isinstance(material, (bytes, bytearray))
                or len(material) != _KEY_BYTES
            ):
                raise ValueError(f"Key {kid!r} must be a non-empty id with {_KEY_BYTES} bytes")
        self._keys = {kid: bytes(material) for kid, material in keys.items()}
        self._primary_key_id = primary_key_id

    @classmethod
    def from_raw_key(cls, key: bytes, *, key_id: str = _DEFAULT_KEY_ID) -> LocalKeySecretCipher:
        """Convenience constructor for a single 32-byte key."""
        return cls({key_id: key}, primary_key_id=key_id)

    def encrypt(self, plaintext: str, *, context: SecretContext) -> str:
        context_bytes = canonical_context_bytes(context)
        nonce = os.urandom(_NONCE_BYTES)
        row_key = _derive_row_key(
            self._keys[self._primary_key_id], nonce=nonce, context_bytes=context_bytes
        )
        ciphertext = AESGCM(row_key).encrypt(nonce, plaintext.encode("utf-8"), context_bytes)
        return ":".join(
            (
                _ENVELOPE_PREFIX,
                b64u_encode(self._primary_key_id.encode("utf-8")),
                b64u_encode(nonce),
                b64u_encode(ciphertext),
            )
        )

    def decrypt(self, ciphertext: str, *, context: SecretContext) -> str | None:
        parts = ciphertext.split(":", 3)
        if len(parts) != 4 or parts[0] != _ENVELOPE_PREFIX:
            _logger.warning("local_key cipher: unrecognized ciphertext envelope")
            return None
        try:
            key_id = b64u_decode(parts[1]).decode("utf-8")
            nonce = b64u_decode(parts[2])
            ct_bytes = b64u_decode(parts[3])
        except (ValueError, UnicodeDecodeError):
            _logger.warning("local_key cipher: corrupt base64 in ciphertext envelope")
            return None
        if not key_id or len(nonce) != _NONCE_BYTES or not ct_bytes:
            return None
        master_key = self._keys.get(key_id)
        if master_key is None:
            raise ValueError(
                f"local_key cipher: ciphertext was encrypted under unknown key_id {key_id!r} "
                "(OMNIGENT_CREDENTIAL_KEY_FILE repointed or old key dropped before re-encryption?)"
            )
        context_bytes = canonical_context_bytes(context)
        row_key = _derive_row_key(master_key, nonce=nonce, context_bytes=context_bytes)
        try:
            plaintext = AESGCM(row_key).decrypt(nonce, ct_bytes, context_bytes)
            return plaintext.decode("utf-8")
        except (InvalidTag, UnicodeDecodeError):
            _logger.warning(
                "local_key cipher: authentication tag mismatch (wrong context/corrupt)"
            )
            return None
