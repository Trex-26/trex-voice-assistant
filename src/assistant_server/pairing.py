"""Pairing token management and Tailscale/loopback bind-host validation."""

from __future__ import annotations

import hmac
import ipaddress
import secrets

from assistant_core.keystore import DEFAULT_SERVICE_NAME, OSKeyringStore, SecretStore

PAIRING_TOKEN_ACCOUNT = "phone-pairing-token"
TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")


def is_safe_bind_host(host: str) -> bool:
    """Allow binding strictly to loopback or a Tailscale CGNAT IPv4/ULA IPv6 address."""
    cleaned = (host or "").strip()
    if cleaned.lower() == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    if isinstance(addr, ipaddress.IPv4Address) and addr in TAILSCALE_CGNAT:
        return True
    if isinstance(addr, ipaddress.IPv6Address):
        # Tailscale IPv6 addresses live in fd7a:115c:a1e0::/48.
        ts_v6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
        return addr in ts_v6
    return False


def assert_safe_bind_host(host: str) -> str:
    if not is_safe_bind_host(host):
        raise ValueError(
            f"Refused to bind pairing server to {host!r}. "
            "Bind strictly to loopback (127.0.0.1 / ::1) or your Tailscale IP (100.64.0.0/10)."
        )
    return host


def get_or_create_pairing_token(
    secret_store: SecretStore | None = None,
    *,
    service: str = DEFAULT_SERVICE_NAME,
) -> str:
    store = secret_store if secret_store is not None else OSKeyringStore()
    existing = store.get_secret(service, PAIRING_TOKEN_ACCOUNT)
    if existing and len(existing) >= 32:
        return existing
    token = secrets.token_urlsafe(32)
    store.set_secret(service, PAIRING_TOKEN_ACCOUNT, token)
    return token


def rotate_pairing_token(
    secret_store: SecretStore | None = None,
    *,
    service: str = DEFAULT_SERVICE_NAME,
) -> str:
    store = secret_store if secret_store is not None else OSKeyringStore()
    token = secrets.token_urlsafe(32)
    store.set_secret(service, PAIRING_TOKEN_ACCOUNT, token)
    return token


def verify_token_constant_time(provided: str | None, expected: str) -> bool:
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))
