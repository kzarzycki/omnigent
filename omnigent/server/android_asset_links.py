"""Digital Asset Links statement for the Omnigent Android app.

Android's WebView only hands WebAuthn / passkey ceremonies to Credential
Manager when the page's origin vouches for the app through
``/.well-known/assetlinks.json`` (relation
``delegate_permission/common.get_login_creds``). The package name and the
signing-cert SHA-256 fingerprints are deployment facts (debug, release and
Play-signed builds all differ), so they come from the environment:

* ``OMNIGENT_ANDROID_ASSET_LINKS_SHA256`` - comma/whitespace separated
  ``AA:BB:...`` fingerprints. Unset or empty disables the route (404).
* ``OMNIGENT_ANDROID_ASSET_LINKS_PACKAGE`` - Android package name,
  default ``ai.omnigent.android``.

The same fingerprints name the app as a WebAuthn caller: a ceremony the app
starts itself (rather than a page) reports the origin
``android:apk-key-hash:<base64url(sha256)>`` instead of an ``https://`` one.
"""

from __future__ import annotations

import base64
import logging
import os
import re
from collections.abc import Mapping

logger = logging.getLogger(__name__)

ASSET_LINKS_PACKAGE_ENV = "OMNIGENT_ANDROID_ASSET_LINKS_PACKAGE"
ASSET_LINKS_SHA256_ENV = "OMNIGENT_ANDROID_ASSET_LINKS_SHA256"
DEFAULT_ANDROID_PACKAGE = "ai.omnigent.android"

_FINGERPRINT_RE = re.compile(r"^(?:[0-9A-F]{2}:){31}[0-9A-F]{2}$")
_PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+$")


def normalize_fingerprint(raw: str) -> str | None:
    """Return a fingerprint as upper-case colon-separated hex, or None if invalid.

    Accepts the colon form keytool prints and bare 64-char hex.

    :param raw: Candidate SHA-256 fingerprint.
    :returns: Normalized ``AA:BB:...`` string, or None.
    """
    value = raw.strip().upper()
    if re.fullmatch(r"[0-9A-F]{64}", value):
        value = ":".join(value[i : i + 2] for i in range(0, 64, 2))
    return value if _FINGERPRINT_RE.match(value) else None


def configured_fingerprints(env: Mapping[str, str] | None = None) -> list[str]:
    """Return the valid, distinct fingerprints in :data:`ASSET_LINKS_SHA256_ENV`.

    :param env: Environment mapping; defaults to ``os.environ``.
    :returns: Normalized ``AA:BB:...`` fingerprints; invalid tokens are logged and skipped.
    """
    source = os.environ if env is None else env
    fingerprints: list[str] = []
    for token in re.split(r"[,\s]+", source.get(ASSET_LINKS_SHA256_ENV, "")):
        if not token:
            continue
        normalized = normalize_fingerprint(token)
        if normalized is None:
            logger.warning("Ignoring invalid fingerprint in %s", ASSET_LINKS_SHA256_ENV)
        elif normalized not in fingerprints:
            fingerprints.append(normalized)
    return fingerprints


def android_apk_key_hash_origins(env: Mapping[str, str] | None = None) -> list[str]:
    """Return the WebAuthn origins of the Android apps this server vouches for.

    :param env: Environment mapping; defaults to ``os.environ``.
    :returns: One ``android:apk-key-hash:<base64url(sha256)>`` per configured
        signing certificate, unpadded as Android reports it; empty when none is.
    """
    return [
        "android:apk-key-hash:"
        + base64.urlsafe_b64encode(bytes.fromhex(fingerprint.replace(":", "")))
        .rstrip(b"=")
        .decode("ascii")
        for fingerprint in configured_fingerprints(env)
    ]


def build_asset_links(env: Mapping[str, str] | None = None) -> list[dict[str, object]] | None:
    """Build the assetlinks.json document from the environment.

    :param env: Environment mapping; defaults to ``os.environ``.
    :returns: The statement list, or None when no valid fingerprint is configured
        (the route should then 404 rather than serve an empty statement).
    """
    source = os.environ if env is None else env
    package = (source.get(ASSET_LINKS_PACKAGE_ENV) or "").strip() or DEFAULT_ANDROID_PACKAGE
    if not _PACKAGE_RE.match(package):
        logger.warning("Ignoring invalid %s=%r", ASSET_LINKS_PACKAGE_ENV, package)
        return None
    fingerprints = configured_fingerprints(source)
    if not fingerprints:
        return None
    return [
        {
            "relation": [
                "delegate_permission/common.get_login_creds",
                "delegate_permission/common.handle_all_urls",
            ],
            "target": {
                "namespace": "android_app",
                "package_name": package,
                "sha256_cert_fingerprints": fingerprints,
            },
        }
    ]
