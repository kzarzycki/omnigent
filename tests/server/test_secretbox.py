"""Tests for the AWS KMS-backed at-rest secret cipher.

These use an in-memory fake KMS client (no AWS, no moto) to exercise
:class:`KmsSecretCipher`'s wrapping, encryption-context binding, and soft-fail
behaviour. Real KMS semantics are covered by the demo end-to-end verification.
"""

from __future__ import annotations

from typing import Any

import pytest
from botocore.exceptions import ClientError

from omnigent.stores.credential_store.secret_cipher import (
    CREDENTIAL_KMS_KEY_ENV_VAR,
    KmsSecretCipher,
    build_secret_cipher,
)

CTX_ALICE = {"workspace_id": "0", "user_id": "alice", "provider": "github", "account_id": ""}
CTX_BOB = {"workspace_id": "0", "user_id": "bob", "provider": "github", "account_id": ""}


class _FakeKmsClient:
    """In-memory stand-in for boto3's KMS client.

    ``encrypt`` records ``(key_id, encryption_context, plaintext)`` under an
    opaque blob; ``decrypt`` returns the plaintext only when the *same*
    encryption context is presented, otherwise raises the ``ClientError`` KMS
    raises for a context/key mismatch.
    """

    def __init__(self) -> None:
        self.store: dict[bytes, tuple[str, dict[str, str], bytes]] = {}
        self._n = 0

    def encrypt(self, *, KeyId: str, Plaintext: bytes, EncryptionContext: dict[str, str]) -> Any:
        self._n += 1
        blob = f"ct-{self._n}".encode()
        self.store[blob] = (KeyId, dict(EncryptionContext), Plaintext)
        return {"CiphertextBlob": blob, "KeyId": KeyId}

    def generate_data_key(
        self, *, KeyId: str, KeySpec: str, EncryptionContext: dict[str, str]
    ) -> Any:
        assert KeySpec == "AES_256"
        import os

        dek = os.urandom(32)
        self._n += 1
        blob = f"dek-{self._n}".encode()
        self.store[blob] = (KeyId, dict(EncryptionContext), dek)
        return {"Plaintext": dek, "CiphertextBlob": blob, "KeyId": KeyId}

    def decrypt(
        self, *, CiphertextBlob: bytes, EncryptionContext: dict[str, str], KeyId: str | None = None
    ) -> Any:
        entry = self.store.get(CiphertextBlob)
        if entry is None or entry[1] != dict(EncryptionContext):
            raise ClientError(
                {"Error": {"Code": "InvalidCiphertextException", "Message": "mismatch"}},
                "Decrypt",
            )
        return {"Plaintext": entry[2], "KeyId": entry[0]}


def _cipher() -> KmsSecretCipher:
    return KmsSecretCipher("alias/omnigent-credentials", client=_FakeKmsClient())


def test_encrypt_decrypt_roundtrip() -> None:
    box = _cipher()
    ct = box.encrypt("ghu_secret_token", context=CTX_ALICE)
    assert ct != "ghu_secret_token"
    assert not ct.startswith("oskmsv2:")
    assert box.decrypt(ct, context=CTX_ALICE) == "ghu_secret_token"


def test_kms_envelope_roundtrip_for_large_payload() -> None:
    """Payloads > 4096 UTF-8 bytes transparently use KMS GenerateDataKey + AES-GCM."""
    client = _FakeKmsClient()
    box = KmsSecretCipher("alias/omnigent-credentials", client=client)
    large_codex_blob = '{"tokens":{"access_token":"' + ("x" * 4400) + '"}}'
    assert len(large_codex_blob.encode("utf-8")) > 4096

    ct = box.encrypt(large_codex_blob, context=CTX_ALICE)
    assert ct.startswith("oskmsv2:")
    assert large_codex_blob not in ct
    assert box.decrypt(ct, context=CTX_ALICE) == large_codex_blob
    # Context binding enforced both in KMS EncryptionContext and AES-GCM AAD.
    assert box.decrypt(ct, context=CTX_BOB) is None


def test_kms_envelope_handles_tampered_and_malformed_ciphertexts() -> None:
    client = _FakeKmsClient()
    decrypt_calls = 0
    real_decrypt = client.decrypt

    def _counting_decrypt(**kwargs: Any) -> Any:
        nonlocal decrypt_calls
        decrypt_calls += 1
        return real_decrypt(**kwargs)

    client.decrypt = _counting_decrypt  # type: ignore[method-assign]
    box = KmsSecretCipher("alias/omnigent-credentials", client=client)
    large = "k" * 5000
    ct = box.encrypt(large, context=CTX_ALICE)
    parts = ct.split(":")
    assert len(parts) == 4

    # Tampered AES-GCM payload fails tag check → None.
    tampered = ":".join([parts[0], parts[1], parts[2], parts[3][:-4] + "AAAA"])
    assert box.decrypt(tampered, context=CTX_ALICE) is None

    # Truncated/malformed envelope → None without invoking KMS Decrypt.
    calls_before = decrypt_calls
    assert box.decrypt("oskmsv2:only-two", context=CTX_ALICE) is None
    assert box.decrypt("oskmsv2:!!!:!!!:!!!", context=CTX_ALICE) is None
    assert box.decrypt(f"oskmsv2:!!!:{parts[2]}:{parts[3]}", context=CTX_ALICE) is None
    assert box.decrypt(f"oskmsv2:ab+c:{parts[2]}:{parts[3]}", context=CTX_ALICE) is None
    assert box.decrypt("", context=CTX_ALICE) is None
    assert decrypt_calls == calls_before


def test_kms_envelope_operational_error_propagates() -> None:
    class _DenyingClient(_FakeKmsClient):
        def decrypt(self, **kwargs: Any) -> Any:
            raise ClientError(
                {"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "Decrypt"
            )

    box = KmsSecretCipher("k", client=_DenyingClient())
    ct = box.encrypt("x" * 4500, context=CTX_ALICE)
    assert ct.startswith("oskmsv2:")
    with pytest.raises(ClientError):
        box.decrypt(ct, context=CTX_ALICE)


def test_wrong_context_returns_none() -> None:
    """A secret encrypted for one identity can't be read under another's."""
    box = _cipher()
    ct = box.encrypt("ghu_alice", context=CTX_ALICE)
    assert box.decrypt(ct, context=CTX_BOB) is None


def test_context_is_required() -> None:
    # There is no unbound/global-key path: the identity is mandatory.
    box = _cipher()
    with pytest.raises(TypeError):
        box.encrypt("x")  # type: ignore[call-arg]


def test_empty_context_values_dropped() -> None:
    # KMS rejects empty encryption-context values; account_id="" is dropped
    # consistently, and a named account still produces a distinct context.
    client = _FakeKmsClient()
    box = KmsSecretCipher("k", client=client)
    ct = box.encrypt("x", context=CTX_ALICE)
    (_key, stored_ctx, _pt) = client.store[next(iter(client.store))]
    assert "account_id" not in stored_ctx
    assert stored_ctx == {"workspace_id": "0", "user_id": "alice", "provider": "github"}
    # A named account yields a different, still-decryptable context.
    named = {**CTX_ALICE, "account_id": "org1"}
    assert box.decrypt(box.encrypt("y", context=named), context=named) == "y"
    assert box.decrypt(ct, context=named) is None


def test_corrupt_ciphertext_returns_none() -> None:
    box = _cipher()
    assert box.decrypt("not-valid-base64!!", context=CTX_ALICE) is None


def test_unknown_blob_returns_none() -> None:
    # Valid base64 but not a real KMS blob (InvalidCiphertextException) → reconnect.
    box = _cipher()
    assert box.decrypt("aGVsbG8=", context=CTX_ALICE) is None


def test_operational_error_propagates() -> None:
    # AccessDenied / disabled key are operational, not per-row: they must NOT be
    # masked as "reconnect" (which wouldn't help); they propagate.
    class _DenyingClient(_FakeKmsClient):
        def decrypt(self, **kwargs: Any) -> Any:
            raise ClientError(
                {"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "Decrypt"
            )

    box = KmsSecretCipher("k", client=_DenyingClient())
    ct = box.encrypt("x", context=CTX_ALICE)
    with pytest.raises(ClientError):
        box.decrypt(ct, context=CTX_ALICE)


def test_build_secret_cipher_disabled_without_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CREDENTIAL_KMS_KEY_ENV_VAR, raising=False)
    monkeypatch.delenv("OMNIGENT_CREDENTIAL_KEY_FILE", raising=False)
    monkeypatch.delenv("OMNIGENT_CREDENTIAL_VAULT_KEY", raising=False)
    monkeypatch.delenv("OMNIGENT_CREDENTIAL_CIPHER", raising=False)
    assert build_secret_cipher() is None


def test_build_secret_cipher_disabled_with_whitespace_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OMNIGENT_CREDENTIAL_KEY_FILE", raising=False)
    monkeypatch.delenv("OMNIGENT_CREDENTIAL_VAULT_KEY", raising=False)
    monkeypatch.delenv("OMNIGENT_CREDENTIAL_CIPHER", raising=False)
    monkeypatch.setenv(CREDENTIAL_KMS_KEY_ENV_VAR, "   \t\n")
    assert build_secret_cipher() is None


def test_build_secret_cipher_from_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OMNIGENT_CREDENTIAL_KEY_FILE", raising=False)
    monkeypatch.delenv("OMNIGENT_CREDENTIAL_VAULT_KEY", raising=False)
    monkeypatch.delenv("OMNIGENT_CREDENTIAL_CIPHER", raising=False)
    monkeypatch.setenv(CREDENTIAL_KMS_KEY_ENV_VAR, "arn:aws:kms:us-east-1:1:key/abc")
    cipher = build_secret_cipher()
    assert isinstance(cipher, KmsSecretCipher)


def test_local_key_cipher_rotation_formats_and_isolation(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64
    import json
    import os

    from omnigent.stores.credential_store.local_key_cipher import (
        CREDENTIAL_KEY_FILE_ENV_VAR,
        LocalKeySecretCipher,
        load_local_keyring,
    )
    from omnigent.stores.credential_store.secret_cipher import CREDENTIAL_CIPHER_ENV_VAR

    k1 = os.urandom(32)
    k2 = os.urandom(32)

    # Raw 32-byte, hex, base64, and JSON keyring files all load cleanly.
    raw_file = tmp_path / "raw.key"
    raw_file.write_bytes(k1)
    assert load_local_keyring(raw_file) == ("default", {"default": k1})

    hex_file = tmp_path / "hex.key"
    hex_file.write_text(k1.hex() + "\n", encoding="utf-8")
    assert load_local_keyring(hex_file) == ("default", {"default": k1})

    ring_file = tmp_path / "keyring.json"
    ring_file.write_text(
        json.dumps(
            {
                "primary": "v2",
                "keys": {
                    "v1": base64.urlsafe_b64encode(k1).decode("ascii"),
                    "v2": base64.urlsafe_b64encode(k2).decode("ascii"),
                },
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.delenv(CREDENTIAL_KMS_KEY_ENV_VAR, raising=False)
    monkeypatch.delenv("OMNIGENT_CREDENTIAL_VAULT_KEY", raising=False)
    monkeypatch.delenv(CREDENTIAL_CIPHER_ENV_VAR, raising=False)
    monkeypatch.setenv(CREDENTIAL_KEY_FILE_ENV_VAR, str(ring_file))
    cipher_v2 = build_secret_cipher()
    assert isinstance(cipher_v2, LocalKeySecretCipher)

    # Encrypt under v1, rotate to v2: both decrypt, new rows use v2, >4 KB supported.
    cipher_v1 = LocalKeySecretCipher({"v1": k1}, primary_key_id="v1")
    large = "codex-payload-" + ("z" * 4500)
    ct_v1 = cipher_v1.encrypt(large, context=CTX_ALICE)
    assert ct_v1.startswith("oslocalv1:")
    assert cipher_v2.decrypt(ct_v1, context=CTX_ALICE) == large
    assert cipher_v2.decrypt(ct_v1, context=CTX_BOB) is None

    ct_v2 = cipher_v2.encrypt(large, context=CTX_ALICE)
    assert cipher_v2.decrypt(ct_v2, context=CTX_ALICE) == large

    # Dropping v1 from keyring raises ValueError (store-wide error, never silent disconnect).
    v2_only = LocalKeySecretCipher({"v2": k2}, primary_key_id="v2")
    with pytest.raises(ValueError, match="unknown key_id 'v1'"):
        v2_only.decrypt(ct_v1, context=CTX_ALICE)

    # Corrupt envelopes (including invalid base64url in key_id) return None, never ValueError.
    assert cipher_v2.decrypt("not-an-envelope", context=CTX_ALICE) is None
    ct_parts = ct_v2.split(":")
    assert (
        cipher_v2.decrypt(f"oslocalv1:!!!:{ct_parts[2]}:{ct_parts[3]}", context=CTX_ALICE) is None
    )
    assert (
        cipher_v2.decrypt(f"oslocalv1:ab+c:{ct_parts[2]}:{ct_parts[3]}", context=CTX_ALICE) is None
    )


def test_local_key_and_b64u_strict_validation() -> None:
    import base64
    import os

    from omnigent.stores.credential_store.local_key_cipher import _decode_key_material
    from omnigent.stores.credential_store.secret_cipher import b64u_decode

    key = os.urandom(32)
    assert _decode_key_material(base64.b64encode(key).decode("ascii")) == key
    assert _decode_key_material(base64.urlsafe_b64encode(key).decode("ascii")) == key
    assert _decode_key_material(base64.urlsafe_b64encode(key).decode("ascii").rstrip("=")) == key
    assert _decode_key_material(key.hex()) == key

    # English placeholder with spaces/commas, invalid chars, and mixed alphabets are rejected.
    for bad in (
        "not a real key, please replace me with 32 bytes right n",
        "!" * 44,
        "aa " * 32,
        "ab+c" + ("-" * 40),
    ):
        with pytest.raises(ValueError):
            _decode_key_material(bad)

    for bad_seg in ("", "!!!", "YW Jj", "ab+c", "ab/c", "===="):
        with pytest.raises(ValueError):
            b64u_decode(bad_seg)
