"""Provider-agnostic per-user credential store.

The SQLAlchemy backend (:class:`CredentialStore`) behind the
:class:`SecretCipher` port (AWS KMS, Vault Transit, or local key file).
Provider façades live in :mod:`omnigent.connections`.
See ``designs/CREDENTIAL_STORE.md``.
"""

from omnigent.stores.credential_store.local_key_cipher import (
    CREDENTIAL_KEY_FILE_ENV_VAR,
    LocalKeySecretCipher,
    build_local_key_secret_cipher,
)
from omnigent.stores.credential_store.secret_cipher import (
    CREDENTIAL_KMS_KEY_ENV_VAR,
    KmsSecretCipher,
    SecretCipher,
    SecretContext,
    build_secret_cipher,
    cipher_missing_hint,
)
from omnigent.stores.credential_store.sqlalchemy_store import CredentialStore

__all__ = [
    "CREDENTIAL_KEY_FILE_ENV_VAR",
    "CREDENTIAL_KMS_KEY_ENV_VAR",
    "CredentialStore",
    "KmsSecretCipher",
    "LocalKeySecretCipher",
    "SecretCipher",
    "SecretContext",
    "build_local_key_secret_cipher",
    "build_secret_cipher",
    "cipher_missing_hint",
]
