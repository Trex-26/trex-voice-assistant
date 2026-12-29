"""OS keystore abstraction (Windows Credential Manager via keyring) for DB & API keys."""

from __future__ import annotations

import re
import secrets
from typing import Protocol

DEFAULT_SERVICE_NAME = "personal-computer-assistant"
DB_KEY_ACCOUNT = "sqlite-db-key"
_HEX_KEY_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class SecretStore(Protocol):
    def get_secret(self, service: str, account: str) -> str | None: ...
    def set_secret(self, service: str, account: str, secret: str) -> None: ...
    def delete_secret(self, service: str, account: str) -> None: ...


class OSKeyringStore:
    """Stores secrets in the OS keystore (Windows Credential Manager on Windows)."""

    def get_secret(self, service: str, account: str) -> str | None:
        import keyring

        return keyring.get_password(service, account)

    def set_secret(self, service: str, account: str, secret: str) -> None:
        import keyring

        keyring.set_password(service, account, secret)

    def delete_secret(self, service: str, account: str) -> None:
        import keyring
        from keyring.errors import PasswordDeleteError

        try:
            keyring.delete_password(service, account)
        except PasswordDeleteError:
            pass


class InMemorySecretStore:
    """Isolated in-memory keystore for tests (never touches OS Credential Manager)."""

    def __init__(self) -> None:
        self._data: dict[tuple[str, str], str] = {}

    def get_secret(self, service: str, account: str) -> str | None:
        return self._data.get((service, account))

    def set_secret(self, service: str, account: str, secret: str) -> None:
        self._data[(service, account)] = secret

    def delete_secret(self, service: str, account: str) -> None:
        self._data.pop((service, account), None)


def get_or_create_db_key(
    secret_store: SecretStore | None = None,
    *,
    service: str = DEFAULT_SERVICE_NAME,
    account: str = DB_KEY_ACCOUNT,
) -> str:
    """Fetch the 256-bit hex SQLCipher DB key from the keystore, creating it if absent."""
    store = secret_store if secret_store is not None else OSKeyringStore()
    existing = store.get_secret(service, account)
    if existing is not None:
        if not _HEX_KEY_RE.fullmatch(existing):
            raise ValueError("Stored database key is not a valid 64-character hex string.")
        return existing.lower()
    new_key = secrets.token_hex(32)
    store.set_secret(service, account, new_key)
    return new_key


def _api_key_account(provider: str) -> str:
    cleaned = provider.strip().lower()
    if not cleaned:
        raise ValueError("Provider name cannot be empty.")
    return f"api-key:{cleaned}"


def set_api_key(
    provider: str,
    api_key: str,
    secret_store: SecretStore | None = None,
    *,
    service: str = DEFAULT_SERVICE_NAME,
) -> None:
    if not api_key or not api_key.strip():
        raise ValueError("API key cannot be empty.")
    store = secret_store if secret_store is not None else OSKeyringStore()
    store.set_secret(service, _api_key_account(provider), api_key.strip())


def get_api_key(
    provider: str,
    secret_store: SecretStore | None = None,
    *,
    service: str = DEFAULT_SERVICE_NAME,
) -> str | None:
    store = secret_store if secret_store is not None else OSKeyringStore()
    return store.get_secret(service, _api_key_account(provider))


def delete_api_key(
    provider: str,
    secret_store: SecretStore | None = None,
    *,
    service: str = DEFAULT_SERVICE_NAME,
) -> None:
    store = secret_store if secret_store is not None else OSKeyringStore()
    store.delete_secret(service, _api_key_account(provider))
