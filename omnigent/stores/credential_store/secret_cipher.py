"""At-rest encryption for integration and harness credentials.

Credentials are encrypted before they touch the database behind the
:class:`SecretCipher` port. Each secret is bound to its row's identity —
``(workspace_id, user_id, provider, account_id)`` — so a ciphertext can only
be decrypted by presenting the same identity (per-user cryptographic binding,
with no global-key path).

Supported backends (selected via ``OMNIGENT_CREDENTIAL_CIPHER`` or auto-detected
when exactly one backend's key env var is set):

- ``kms`` (``OMNIGENT_CREDENTIAL_KMS_KEY_ID``): AWS KMS. Payloads up to
  4,096 UTF-8 bytes use direct ``kms:Encrypt``; larger payloads (such as Codex
  ``auth.json`` at ~4.35 KB) transparently use envelope encryption
  (``kms:GenerateDataKey`` + AES-256-GCM under the row context).
- ``vault`` (``OMNIGENT_CREDENTIAL_VAULT_KEY``): HashiCorp Vault Transit
  derived key.
- ``local_key`` (``OMNIGENT_CREDENTIAL_KEY_FILE``): Self-hosted HKDF-SHA256 +
  AES-256-GCM keyring loaded from a local file or mounted secret.

Unset ⇒ the credential store is disabled (no silent plaintext fallback).
See ``designs/CREDENTIAL_STORE.md`` and ``designs/PER_USER_HARNESS_CREDENTIALS.md``.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from collections.abc import Callable, Mapping
from typing import Any, Protocol, runtime_checkable

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_logger = logging.getLogger(__name__)

#: A row's identity, passed as the encryption ``context`` so each
#: ``(workspace, user, provider, account)`` is bound to its own ciphertext.
SecretContext = Mapping[str, str]

#: Names the AWS KMS key (id, ARN, or ``alias/…``) used to encrypt integration
#: secrets. Owned by the credential store, not any one provider, so every
#: "Connect …" integration shares it. Unset ⇒ the store is disabled.
CREDENTIAL_KMS_KEY_ENV_VAR = "OMNIGENT_CREDENTIAL_KMS_KEY_ID"

#: Optional explicit backend selector for the credential store's cipher
#: (``kms`` | ``vault`` | ``local_key``). Set it to pick a backend per server;
#: its key env var is then required. Unset ⇒ the single configured backend is
#: auto-detected, and configuring more than one without this selector is an error.
CREDENTIAL_CIPHER_ENV_VAR = "OMNIGENT_CREDENTIAL_CIPHER"

#: KMS error codes that mean "this ciphertext can't be read under this identity"
#: — a wrong/rotated key, a mismatched encryption context, or a corrupt blob.
#: These degrade to "reconnect" (``decrypt`` → ``None``); anything else
#: (AccessDenied, disabled key, throttling) is operational and propagates.
_SOFT_FAIL_KMS_CODES = frozenset({"InvalidCiphertextException", "IncorrectKeyException"})

#: Maximum plaintext size accepted by direct ``kms:Encrypt``; larger payloads
#: transparently use envelope encryption (``oskmsv2:``).
_KMS_DIRECT_LIMIT_BYTES = 4096
_KMS_ENVELOPE_PREFIX = "oskmsv2"
_ENVELOPE_NONCE_BYTES = 12
_ENVELOPE_DEK_BYTES = 32


class SecretTooLargeError(ValueError):
    """The serialized secret exceeds the configured encryption backend limit."""


def canonical_context_bytes(context: SecretContext) -> bytes:
    """Serialize *context* canonically as sorted-key JSON, dropping empty values.

    Used as AES-GCM AAD and HKDF info so every backend binds the exact same
    normalized ``(workspace_id, user_id, provider, account_id)`` identity as
    AWS KMS and Vault Transit.
    """
    items = {k: v for k, v in context.items() if v != ""}
    return json.dumps(items, sort_keys=True, separators=(",", ":")).encode("utf-8")


def b64u_encode(raw: bytes) -> str:
    """Encode *raw* bytes as ASCII base64url."""
    return base64.urlsafe_b64encode(raw).decode("ascii")


def b64u_decode(encoded: str) -> bytes:
    """Strictly decode ASCII base64url *encoded* to raw bytes."""
    if not encoded:
        raise ValueError("empty base64url segment")
    if "+" in encoded or "/" in encoded:
        raise ValueError("invalid base64url characters")
    return base64.b64decode(encoded.encode("ascii"), altchars=b"-_", validate=True)


@runtime_checkable
class SecretCipher(Protocol):
    """Port for encrypting integration secrets at rest.

    The credential store depends on this, not on a concrete backend, so the KMS
    implementation can be swapped (e.g. for Vault Transit or local key files)
    without a schema change. See ``designs/CREDENTIAL_STORE.md``.

    ``context`` is the row's identity (``workspace``/``user``/``provider``/
    ``account``) and is **required** — every secret is bound to a user, there is
    no unbound/global-key path. Decryption must be given the *same* context; a
    mismatch yields ``None`` (⇒ reconnect), never a wrong plaintext.
    """

    def encrypt(self, plaintext: str, *, context: SecretContext) -> str:
        """Return the ciphertext for *plaintext*, bound to *context*."""
        ...

    def decrypt(self, ciphertext: str, *, context: SecretContext) -> str | None:
        """Return the plaintext, or ``None`` when the ciphertext/context is unusable."""
        ...


def build_kms_secret_cipher() -> KmsSecretCipher | None:
    """Build the AWS KMS cipher from ``OMNIGENT_CREDENTIAL_KMS_KEY_ID``, or ``None``.

    ``None`` when the key is unset — the KMS backend is simply not configured.
    boto3 stays lazy: this only reads env and constructs (no SDK import and no AWS
    call until the first encrypt/decrypt).
    """
    key_id = os.environ.get(CREDENTIAL_KMS_KEY_ENV_VAR, "").strip()
    return KmsSecretCipher(key_id) if key_id else None


def cipher_missing_hint() -> str:
    """Tell an operator which env vars enable the credential store's cipher.

    Shared by every "configured but disabled" message so they name the same keys.
    """
    from omnigent.stores.credential_store.local_key_cipher import CREDENTIAL_KEY_FILE_ENV_VAR
    from omnigent.stores.credential_store.vault_cipher import CREDENTIAL_VAULT_KEY_ENV_VAR

    return (
        f"set {CREDENTIAL_KMS_KEY_ENV_VAR} (AWS KMS), {CREDENTIAL_VAULT_KEY_ENV_VAR} "
        f"(Vault Transit), or {CREDENTIAL_KEY_FILE_ENV_VAR} (local key file) to enable "
        "the credential store's encryption"
    )


def build_secret_cipher() -> SecretCipher | None:
    """Construct the credential store's cipher from deployment config, or ``None``.

    The backend is configurable per server. Set ``OMNIGENT_CREDENTIAL_CIPHER`` to
    choose one explicitly (``kms``, ``vault``, or ``local_key``); its key env var
    (``OMNIGENT_CREDENTIAL_KMS_KEY_ID`` / ``OMNIGENT_CREDENTIAL_VAULT_KEY`` /
    ``OMNIGENT_CREDENTIAL_KEY_FILE``) is then required, and a mismatch raises
    rather than silently disabling the store. When the selector is unset, the
    single configured backend is auto-detected as a zero-config convenience;
    configuring more than one without a selector is an error (no silent
    precedence), and configuring none disables the store (``None`` — the caller
    decides how to surface that). Adding a backend is a new registry entry, not
    a new branch. See ``designs/CREDENTIAL_STORE.md``.
    """
    # hvac / boto3 stay optional: each builder only reads env and constructs, so
    # importing and calling them here pulls no SDK and makes no network call.
    from omnigent.stores.credential_store.local_key_cipher import build_local_key_secret_cipher
    from omnigent.stores.credential_store.vault_cipher import build_vault_secret_cipher

    builders: dict[str, Callable[[], SecretCipher | None]] = {
        "kms": build_kms_secret_cipher,
        "vault": build_vault_secret_cipher,
        "local_key": build_local_key_secret_cipher,
    }

    selected = os.environ.get(CREDENTIAL_CIPHER_ENV_VAR, "").strip().lower()
    if selected:
        builder = builders.get(selected)
        if builder is None:
            raise ValueError(
                f"{CREDENTIAL_CIPHER_ENV_VAR}={selected!r} is not a known credential "
                f"backend; expected one of {sorted(builders)}."
            )
        cipher = builder()
        if cipher is None:
            raise ValueError(
                f"{CREDENTIAL_CIPHER_ENV_VAR}={selected!r} but its key is unset — "
                "set the backend's key env var."
            )
        return cipher

    # No explicit selector: use the single configured backend, or None if none.
    configured = {name: c for name, build in builders.items() if (c := build()) is not None}
    if len(configured) > 1:
        raise ValueError(
            f"multiple credential backends are configured ({sorted(configured)}); "
            f"set {CREDENTIAL_CIPHER_ENV_VAR} to choose one."
        )
    return next(iter(configured.values()), None)


def _kms_context(context: SecretContext) -> dict[str, str]:
    """Encryption context for a KMS call.

    KMS rejects empty-string encryption-context values, so drop them — done
    consistently on encrypt and decrypt, the binding is unchanged, and the
    remaining fields (workspace/user/provider, plus ``account_id`` only when a
    named account is used) still uniquely identify the row.
    """
    return {k: v for k, v in context.items() if v != ""}


class KmsSecretCipher:
    """:class:`SecretCipher` backed by AWS KMS with transparent envelope encryption.

    Secrets up to 4,096 UTF-8 bytes use a single direct ``kms:Encrypt`` call
    (stored as standard base64 for backward compatibility). Larger secrets
    (such as Codex ``auth.json`` at ~4.35 KB) transparently switch to envelope
    encryption via ``kms:GenerateDataKey`` (``AES_256``) + local AES-256-GCM::

        oskmsv2:<b64url(wrapped_dek)>:<b64url(nonce_12B)>:<b64url(ct_and_tag)>

    Both formats bind the row identity as KMS ``EncryptionContext`` (and, for
    envelope ciphertexts, additionally as AES-GCM AAD). :meth:`decrypt` reads
    both formats transparently. The KMS client is created lazily so importing
    this module never requires boto3 or AWS credentials.

    :param key_id: KMS key id, ARN, or ``alias/…``.
    :param client: Optional pre-built boto3 KMS client (tests inject a fake).
    """

    def __init__(self, key_id: str, *, client: Any | None = None) -> None:
        self._key_id = key_id
        self._client = client

    @property
    def _kms(self) -> Any:
        if self._client is None:
            try:
                import boto3
            except ImportError as exc:  # pragma: no cover - import guard
                raise ImportError(
                    "The AWS KMS credential backend needs boto3. Install it with "
                    "`pip install 'omnigent[kms]'`."
                ) from exc

            self._client = boto3.client("kms")
        return self._client

    def _encrypt_envelope(self, encoded: bytes, *, context: SecretContext) -> str:
        response = self._kms.generate_data_key(
            KeyId=self._key_id,
            KeySpec="AES_256",
            EncryptionContext=_kms_context(context),
        )
        plaintext_dek = response["Plaintext"]
        wrapped_dek = response["CiphertextBlob"]
        if (
            not isinstance(plaintext_dek, (bytes, bytearray))
            or len(plaintext_dek) != _ENVELOPE_DEK_BYTES
        ):
            raise ValueError("KMS GenerateDataKey did not return a 32-byte AES-256 data key.")
        if not isinstance(wrapped_dek, (bytes, bytearray)) or not wrapped_dek:
            raise ValueError("KMS GenerateDataKey did not return a wrapped data key.")
        nonce = os.urandom(_ENVELOPE_NONCE_BYTES)
        aad = canonical_context_bytes(context)
        ct_bytes = AESGCM(bytes(plaintext_dek)).encrypt(nonce, encoded, aad)
        return ":".join(
            (
                _KMS_ENVELOPE_PREFIX,
                b64u_encode(bytes(wrapped_dek)),
                b64u_encode(nonce),
                b64u_encode(ct_bytes),
            )
        )

    def _decrypt_envelope(self, ciphertext: str, *, context: SecretContext) -> str | None:
        from botocore.exceptions import ClientError

        parts = ciphertext.split(":", 3)
        if len(parts) != 4 or parts[0] != _KMS_ENVELOPE_PREFIX:
            _logger.warning("secretbox: malformed KMS envelope ciphertext")
            return None
        try:
            wrapped_dek = b64u_decode(parts[1])
            nonce = b64u_decode(parts[2])
            ct_bytes = b64u_decode(parts[3])
        except ValueError:
            _logger.warning("secretbox: corrupt base64url in KMS envelope ciphertext")
            return None
        if not wrapped_dek or len(nonce) != _ENVELOPE_NONCE_BYTES or not ct_bytes:
            _logger.warning("secretbox: invalid segment length in KMS envelope ciphertext")
            return None
        try:
            response = self._kms.decrypt(
                CiphertextBlob=wrapped_dek,
                EncryptionContext=_kms_context(context),
                KeyId=self._key_id,
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in _SOFT_FAIL_KMS_CODES:
                _logger.warning(
                    "secretbox: KMS could not unwrap envelope key (code=%s: wrong key/context "
                    "or corrupt) — the affected integration will read as disconnected "
                    "until reconnected",
                    code,
                )
                return None
            raise
        plaintext_dek = response["Plaintext"]
        if (
            not isinstance(plaintext_dek, (bytes, bytearray))
            or len(plaintext_dek) != _ENVELOPE_DEK_BYTES
        ):
            _logger.warning("secretbox: unwrapped KMS data key had unexpected length")
            return None
        try:
            plaintext = AESGCM(bytes(plaintext_dek)).decrypt(
                nonce, ct_bytes, canonical_context_bytes(context)
            )
            return plaintext.decode("utf-8")
        except (InvalidTag, UnicodeDecodeError):
            _logger.warning(
                "secretbox: KMS envelope authentication failed (wrong context or corrupt)"
            )
            return None

    def encrypt(self, plaintext: str, *, context: SecretContext) -> str:
        encoded = plaintext.encode("utf-8")
        if len(encoded) > _KMS_DIRECT_LIMIT_BYTES:
            return self._encrypt_envelope(encoded, context=context)
        response = self._kms.encrypt(
            KeyId=self._key_id,
            Plaintext=encoded,
            EncryptionContext=_kms_context(context),
        )
        return base64.b64encode(response["CiphertextBlob"]).decode("ascii")

    def decrypt(self, ciphertext: str, *, context: SecretContext) -> str | None:
        """Return the plaintext for *ciphertext*, or ``None`` if unreadable.

        Transparently handles both ``oskmsv2:`` envelope ciphertexts and legacy
        direct-encrypted base64 blobs. Returns ``None`` (rather than raising)
        when the ciphertext was written under a different key/context or is
        corrupt, so a rotated key degrades to "reconnect" instead of a 500.
        Operational failures (access denied, disabled key, throttling) propagate.
        """
        if ciphertext.startswith(f"{_KMS_ENVELOPE_PREFIX}:"):
            return self._decrypt_envelope(ciphertext, context=context)

        from botocore.exceptions import ClientError

        try:
            blob = base64.b64decode(ciphertext.encode("ascii"), validate=True)
        except ValueError:
            _logger.warning(
                "secretbox: stored ciphertext is not valid base64 (corrupt) — "
                "the affected integration will read as disconnected until reconnected"
            )
            return None
        if not blob:
            return None
        try:
            response = self._kms.decrypt(
                CiphertextBlob=blob,
                EncryptionContext=_kms_context(context),
                KeyId=self._key_id,
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in _SOFT_FAIL_KMS_CODES:
                _logger.warning(
                    "secretbox: KMS could not decrypt (code=%s: wrong key/context or "
                    "corrupt) — the affected integration will read as disconnected "
                    "until reconnected",
                    code,
                )
                return None
            raise
        try:
            return response["Plaintext"].decode("utf-8")
        except UnicodeDecodeError:
            _logger.warning("secretbox: decrypted KMS plaintext is not valid UTF-8")
            return None
