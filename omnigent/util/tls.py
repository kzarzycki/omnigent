"""TLS trust for omnigent's own outbound client connections.

omnigent's uv / python-build-standalone interpreter ships OpenSSL with no
default certificate path (``ssl.get_default_verify_paths()`` returns
``cafile=None`` / ``capath=None``), so a bare ``ssl.create_default_context()``
loads zero roots and every ``wss://`` verification fails with
``CERTIFICATE_VERIFY_FAILED: self-signed certificate in certificate chain``.

This module resolves a usable CA bundle — the OS trust store first, so CAs added
by corporate MDM / IT policy and an operator-supplied ``SSL_CERT_FILE`` are
honored, falling back to the bundled certifi (Mozilla) roots — and builds a
verifying client SSL context from it. Use :func:`client_ssl_context` for omnigent's
own outbound websocket/HTTP clients.

This is distinct from :mod:`omnigent.inner.egress.ca`, which *manufactures* a
self-signed CA for the sandbox MITM proxy; here we only consume existing trust
for our own client connections. Both share the CA-file resolution below.
"""

from __future__ import annotations

import logging
import os
import ssl
import tempfile
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_client_ssl_context: ssl.SSLContext | None = None

# In-memory copy of the trusted root PEM text, captured while the bundle file still
# exists. A long-lived process (a runner kept alive across an in-place package/venv
# upgrade) can outlive the file `certifi.where()` or `SSL_CERT_FILE` pointed at; with
# the PEM text held here, TLS contexts keep verifying against real roots.
_cached_ca_pem: str | None = None
_fallback_file: str | None = None
_install_lock = threading.Lock()
_installed = False
_original_load_verify_locations: Any = None
_original_certifi_where: Any = None


def resolve_ca_file() -> str:
    """Return a path to a non-empty CA bundle for client verification.

    Prefers the OS trust store (``ssl.get_default_verify_paths``) so CAs added by
    corporate MDM, IT policy, or an operator-set ``SSL_CERT_FILE`` are included;
    falls back to the bundled certifi (Mozilla) roots when the OS path is missing
    or empty (the uv / python-build-standalone case).

    :returns: Absolute path to a CA bundle file containing at least one cert.
    """
    paths = ssl.get_default_verify_paths()
    for candidate in (paths.cafile, paths.openssl_cafile):
        if candidate:
            p = Path(candidate)
            if p.is_file() and p.stat().st_size > 0:
                logger.debug("Using system CA bundle: %s", p)
                return str(p)

    import certifi

    logger.debug("System CA bundle not found, falling back to certifi")
    return certifi.where()


def _read_pem(path: str | None) -> str | None:
    """Read PEM text from ``path``, or ``None`` if it is missing, empty or unreadable."""
    if not path:
        return None
    try:
        text = Path(path).read_text(encoding="ascii", errors="ignore")
    except OSError:
        return None
    return text if "BEGIN CERTIFICATE" in text else None


def _capture_ca_pem() -> str | None:
    """Return (and cache) the trusted root PEM text while a bundle file still exists.

    Tries the OS / ``SSL_CERT_FILE`` bundle first, then certifi's, mirroring
    :func:`resolve_ca_file`. Never raises; returns ``None`` when no bundle is readable.
    """
    global _cached_ca_pem
    if _cached_ca_pem is not None:
        return _cached_ca_pem
    candidates: list[str | None] = []
    paths = ssl.get_default_verify_paths()
    candidates += [paths.cafile, paths.openssl_cafile]
    try:
        import certifi

        where = _original_certifi_where or certifi.where
        candidates.append(where())
    except (ImportError, OSError):
        pass
    for candidate in candidates:
        pem = _read_pem(candidate)
        if pem:
            _cached_ca_pem = pem
            return pem
    return None


def _build_context() -> ssl.SSLContext:
    """Build a verifying context, surviving a bundle file that vanished from disk."""
    try:
        return ssl.create_default_context(cafile=resolve_ca_file())
    except (FileNotFoundError, OSError):
        pem = _capture_ca_pem()
        if pem is None:
            raise
        logger.warning("CA bundle file vanished from disk; using in-memory copy of the roots")
        return ssl.create_default_context(cadata=pem)


def _fallback_ca_file() -> str | None:
    """Materialize the cached PEM to a private temp file for path-only callers."""
    global _fallback_file
    if _fallback_file and os.path.isfile(_fallback_file):
        return _fallback_file
    pem = _capture_ca_pem()
    if pem is None:
        return None
    directory = tempfile.mkdtemp(prefix="omnigent-ca-")
    path = os.path.join(directory, "ca-bundle.pem")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(pem)
    _fallback_file = path
    return path


def _resilient_load_verify_locations(
    self: ssl.SSLContext,
    cafile: Any = None,
    capath: Any = None,
    cadata: Any = None,
) -> None:
    """``SSLContext.load_verify_locations`` that swaps a vanished bundle for the cached roots.

    Verification stays strict: the substitute is the same trusted root PEM captured at
    startup, never an empty or permissive trust set.
    """
    assert _original_load_verify_locations is not None
    cafile_gone = cafile is not None and not os.path.isfile(os.fspath(cafile))
    capath_gone = capath is not None and not os.path.isdir(os.fspath(capath))
    if not (cafile_gone or capath_gone):
        return _original_load_verify_locations(self, cafile, capath, cadata)
    pem = _capture_ca_pem()
    if pem is None:
        return _original_load_verify_locations(self, cafile, capath, cadata)
    logger.warning("CA bundle path vanished from disk; verifying against the in-memory roots")
    return _original_load_verify_locations(
        self,
        None if cafile_gone else cafile,
        None if capath_gone else capath,
        pem if cadata is None else cadata,
    )


def _resilient_certifi_where() -> str:
    """``certifi.where()`` that returns a surviving bundle path if the real one vanished."""
    assert _original_certifi_where is not None
    try:
        path = _original_certifi_where()
        if os.path.isfile(path):
            return path
    except OSError:
        pass
    return _fallback_ca_file() or _original_certifi_where()


def install_ca_bundle_resilience() -> None:
    """Make this process's TLS setup survive its CA bundle file vanishing.

    Call once at startup of a long-lived process (the runner). It captures the trusted
    roots in memory, then wraps ``ssl.SSLContext.load_verify_locations`` and
    ``certifi.where`` so that, after an in-place package/venv upgrade deletes the
    bundle the process started with, ``httpx`` clients (which call ``certifi.where()``
    on every construction), ``SSL_CERT_FILE`` users and third-party libraries still get a
    context that verifies against the same real roots. TLS verification is never
    disabled. Idempotent and safe to call from multiple threads.
    """
    global _installed, _original_load_verify_locations, _original_certifi_where
    with _install_lock:
        if _installed:
            return
        try:
            import certifi

            _original_certifi_where = certifi.where
        except ImportError:
            certifi = None  # type: ignore[assignment]
        _capture_ca_pem()
        current = ssl.SSLContext.load_verify_locations
        if current is not _resilient_load_verify_locations:
            _original_load_verify_locations = current
            ssl.SSLContext.load_verify_locations = _resilient_load_verify_locations  # type: ignore[method-assign,assignment]
        elif _original_load_verify_locations is None:
            # Already wrapped but the real original is unknown: wrapping again (or
            # capturing the wrapper as the original) would recurse forever, so leave
            # the existing wrapper in place.
            logger.debug("load_verify_locations already wrapped; original unknown")
        if certifi is not None:
            certifi.where = _resilient_certifi_where
        _installed = True


def client_ssl_context() -> ssl.SSLContext:
    """Return a cached verifying client SSL context.

    Built once (lazily) so a reconnect loop doesn't re-read the bundle on every
    attempt. Keeps the secure defaults of :func:`ssl.create_default_context`
    (hostname checking enabled, ``verify_mode == CERT_REQUIRED``).

    :returns: A shared :class:`ssl.SSLContext` trusting the resolved CA bundle.
    """
    global _client_ssl_context
    if _client_ssl_context is None:
        _client_ssl_context = _build_context()
    return _client_ssl_context
