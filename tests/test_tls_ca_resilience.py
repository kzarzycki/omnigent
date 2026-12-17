"""A vanished CA bundle file must not break TLS setup in a long-lived process.

A runner kept alive across an in-place package/venv upgrade loses the file
``certifi.where()`` / ``SSL_CERT_FILE`` pointed at; every later ``httpx`` client
construction then raised ``FileNotFoundError`` from ``load_verify_locations``.
"""

from __future__ import annotations

import shutil
import ssl
from collections.abc import Iterator
from pathlib import Path

import certifi
import httpx
import pytest

import omnigent.util.tls as tls_module


@pytest.fixture
def vanishing_bundle(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """Point trust at a temp copy of the roots, with all module patches undone afterwards."""
    real = certifi.where()
    bundle = tmp_path / "venv" / "certifi" / "cacert.pem"
    bundle.parent.mkdir(parents=True)
    shutil.copy(real, bundle)
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setattr(certifi, "where", lambda: str(bundle))
    monkeypatch.setattr(
        ssl,
        "get_default_verify_paths",
        lambda: ssl.DefaultVerifyPaths(None, None, "SSL_CERT_FILE", None, "SSL_CERT_DIR", None),
    )
    # An earlier test in the process may already have installed the wrapper; restore
    # the real original first so the fixture never captures the wrapper itself.
    if tls_module._original_load_verify_locations is not None:
        monkeypatch.setattr(
            ssl.SSLContext,
            "load_verify_locations",
            tls_module._original_load_verify_locations,
        )
    else:
        monkeypatch.setattr(
            ssl.SSLContext, "load_verify_locations", ssl.SSLContext.load_verify_locations
        )
    monkeypatch.setattr(tls_module, "_installed", False)
    monkeypatch.setattr(tls_module, "_original_certifi_where", None)
    monkeypatch.setattr(tls_module, "_original_load_verify_locations", None)
    monkeypatch.setattr(tls_module, "_cached_ca_pem", None)
    monkeypatch.setattr(tls_module, "_fallback_file", None)
    monkeypatch.setattr(tls_module, "_client_ssl_context", None)
    yield bundle


def test_httpx_client_fails_without_fix_when_certifi_bundle_vanishes(
    vanishing_bundle: Path,
) -> None:
    """Baseline: with no resilience installed, the vanished bundle breaks httpx."""
    vanishing_bundle.unlink()
    with pytest.raises(FileNotFoundError):
        httpx.Client()


def test_httpx_client_survives_vanished_certifi_bundle(vanishing_bundle: Path) -> None:
    """After install, a deleted ``certifi.where()`` file no longer breaks httpx."""
    tls_module.install_ca_bundle_resilience()
    vanishing_bundle.unlink()
    with httpx.Client() as client:
        assert client is not None
    with httpx.Client(trust_env=True):
        pass


async def test_async_httpx_client_survives_vanished_certifi_bundle(
    vanishing_bundle: Path,
) -> None:
    """The async client (transcript forwarder, token refresh) survives too."""
    tls_module.install_ca_bundle_resilience()
    vanishing_bundle.unlink()
    async with httpx.AsyncClient() as client:
        assert client is not None


def test_httpx_client_survives_vanished_ssl_cert_file(
    vanishing_bundle: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A missing ``SSL_CERT_FILE`` is substituted rather than crashing client creation."""
    tls_module.install_ca_bundle_resilience()
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "gone" / "ca.pem"))
    with httpx.Client(trust_env=True):
        pass


def test_substituted_context_still_verifies_against_real_roots(vanishing_bundle: Path) -> None:
    """The fallback never weakens verification: roots loaded, cert + hostname required."""
    tls_module.install_ca_bundle_resilience()
    vanishing_bundle.unlink()
    ctx = ssl.create_default_context(cafile=str(vanishing_bundle))
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
    assert ctx.cert_store_stats()["x509_ca"] > 0


def test_certifi_where_returns_existing_path_after_vanish(vanishing_bundle: Path) -> None:
    """Path-only callers of ``certifi.where()`` get a readable bundle."""
    tls_module.install_ca_bundle_resilience()
    vanishing_bundle.unlink()
    path = Path(certifi.where())
    assert path.is_file()
    assert "BEGIN CERTIFICATE" in path.read_text()


def test_client_ssl_context_survives_vanished_bundle_without_install(
    vanishing_bundle: Path,
) -> None:
    """``client_ssl_context()`` itself degrades to the in-memory roots."""
    assert tls_module._capture_ca_pem() is not None
    vanishing_bundle.unlink()
    ctx = tls_module.client_ssl_context()
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.cert_store_stats()["x509_ca"] > 0


def test_install_is_idempotent(vanishing_bundle: Path) -> None:
    """A second install does not stack wrappers."""
    tls_module.install_ca_bundle_resilience()
    wrapped = ssl.SSLContext.load_verify_locations
    tls_module.install_ca_bundle_resilience()
    assert ssl.SSLContext.load_verify_locations is wrapped


def test_install_never_captures_its_own_wrapper(vanishing_bundle: Path) -> None:
    """Re-installing after state reset must not record the wrapper as the original."""
    tls_module.install_ca_bundle_resilience()
    assert tls_module._original_load_verify_locations is not (
        tls_module._resilient_load_verify_locations
    )
    # Simulate a reset that leaves the wrapper installed but forgets the original.
    real = tls_module._original_load_verify_locations
    tls_module._installed = False
    tls_module.install_ca_bundle_resilience()
    assert tls_module._original_load_verify_locations is not (
        tls_module._resilient_load_verify_locations
    )
    tls_module._original_load_verify_locations = real
    vanishing_bundle.unlink()
    ctx = ssl.create_default_context(cafile=str(vanishing_bundle))
    assert ctx.cert_store_stats()["x509_ca"] > 0


@pytest.fixture
def prior_install() -> Iterator[None]:
    """Mimic an earlier test in the process that really installed the wrapper."""
    saved = (
        ssl.SSLContext.load_verify_locations,
        certifi.where,
        tls_module._installed,
        tls_module._original_load_verify_locations,
        tls_module._original_certifi_where,
    )
    tls_module.install_ca_bundle_resilience()
    try:
        yield
    finally:
        (
            ssl.SSLContext.load_verify_locations,
            certifi.where,
            tls_module._installed,
            tls_module._original_load_verify_locations,
            tls_module._original_certifi_where,
        ) = saved  # type: ignore[assignment,method-assign]


def test_fixture_after_prior_install_does_not_recurse(
    prior_install: None, vanishing_bundle: Path
) -> None:
    """Full-suite ordering: a prior real install, then the vanishing_bundle tests."""
    assert ssl.SSLContext.load_verify_locations is not tls_module._resilient_load_verify_locations
    tls_module.install_ca_bundle_resilience()
    vanishing_bundle.unlink()
    with httpx.Client():
        pass
    ctx = ssl.create_default_context(cafile=str(vanishing_bundle))
    assert ctx.cert_store_stats()["x509_ca"] > 0
