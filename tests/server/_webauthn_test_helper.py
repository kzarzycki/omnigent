"""Software ECDSA P-256 WebAuthn authenticator for testing real py_webauthn verification."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import struct
from typing import Any

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec


def b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


class VirtualPasskey:
    """In-memory WebAuthn software authenticator generating real registration/assertion proofs."""

    def __init__(self, *, name: str = "Test Passkey") -> None:
        self.name = name
        self._private_key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = secrets.token_bytes(32)
        self.credential_id_b64 = b64u_encode(self.credential_id)
        self.sign_count = 0
        self.user_handle: str | None = None

    def _cose_public_key(self) -> bytes:
        numbers = self._private_key.public_key().public_numbers()
        x_bytes = numbers.x.to_bytes(32, "big")
        y_bytes = numbers.y.to_bytes(32, "big")
        return cbor2.dumps(
            {
                1: 2,  # kty: EC2
                3: -7,  # alg: ES256
                -1: 1,  # crv: P-256
                -2: x_bytes,
                -3: y_bytes,
            }
        )

    def register(
        self,
        options: dict[str, Any],
        *,
        origin: str,
        user_verified: bool = True,
    ) -> dict[str, Any]:
        """Produce a WebAuthn RegistrationCredential JSON payload for *options*."""
        rp_id = options["rp"]["id"]
        self.user_handle = options["user"]["id"]
        client_data = json.dumps(
            {
                "type": "webauthn.create",
                "challenge": options["challenge"],
                "origin": origin,
                "crossOrigin": False,
            },
            separators=(",", ":"),
        ).encode("utf-8")

        rp_id_hash = hashlib.sha256(rp_id.encode("utf-8")).digest()
        flags = 0x01 | (0x04 if user_verified else 0x00) | 0x40  # UP | UV | AT
        cose_pub = self._cose_public_key()
        attested_cred_data = (
            b"\x00" * 16
            + struct.pack(">H", len(self.credential_id))
            + self.credential_id
            + cose_pub
        )
        auth_data = (
            rp_id_hash + bytes([flags]) + struct.pack(">I", self.sign_count) + attested_cred_data
        )
        attestation_object = cbor2.dumps(
            {
                "fmt": "none",
                "attStmt": {},
                "authData": auth_data,
            }
        )
        return {
            "id": self.credential_id_b64,
            "rawId": self.credential_id_b64,
            "type": "public-key",
            "response": {
                "clientDataJSON": b64u_encode(client_data),
                "attestationObject": b64u_encode(attestation_object),
                "transports": ["internal"],
            },
        }

    def authenticate(
        self,
        options: dict[str, Any],
        *,
        origin: str,
        user_verified: bool = True,
        challenge_override: str | None = None,
        rp_id_override: str | None = None,
    ) -> dict[str, Any]:
        """Produce a WebAuthn AuthenticationCredential JSON payload for *options*."""
        self.sign_count += 1
        rp_id = rp_id_override or options["rpId"]
        client_data = json.dumps(
            {
                "type": "webauthn.get",
                "challenge": challenge_override or options["challenge"],
                "origin": origin,
                "crossOrigin": False,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        client_data_hash = hashlib.sha256(client_data).digest()
        rp_id_hash = hashlib.sha256(rp_id.encode("utf-8")).digest()
        flags = 0x01 | (0x04 if user_verified else 0x00)
        authenticator_data = rp_id_hash + bytes([flags]) + struct.pack(">I", self.sign_count)
        signature = self._private_key.sign(
            authenticator_data + client_data_hash,
            ec.ECDSA(hashes.SHA256()),
        )
        return {
            "id": self.credential_id_b64,
            "rawId": self.credential_id_b64,
            "type": "public-key",
            "response": {
                "clientDataJSON": b64u_encode(client_data),
                "authenticatorData": b64u_encode(authenticator_data),
                "signature": b64u_encode(signature),
                "userHandle": self.user_handle,
            },
        }
