"""
Encryption utilities for secret SystemSettingItem values and safe DB URL masking.
"""

import base64
import hashlib
import os
from urllib.parse import unquote, urlparse

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings


ENCRYPTION_PREFIX = "enc_v1:"


def _derive_fernet_key(raw_key: str) -> bytes:
    raw_bytes = raw_key.strip().encode("utf-8")
    try:
        Fernet(raw_bytes)
        return raw_bytes
    except Exception:
        digest = hashlib.sha256(raw_bytes).digest()
        return base64.urlsafe_b64encode(digest)


def _get_fernet() -> Fernet:
    configured_key = (
        getattr(settings, "SYSTEM_SETTINGS_ENCRYPTION_KEY", None)
        or os.environ.get("SYSTEM_SETTINGS_ENCRYPTION_KEY")
        or getattr(settings, "STORAGE_ENCRYPTION_KEY", None)
        or os.environ.get("STORAGE_ENCRYPTION_KEY")
    )
    if configured_key:
        return Fernet(_derive_fernet_key(configured_key))

    fallback_seed = f"{settings.SECRET_KEY}::life_hub_system_settings_v1"
    return Fernet(_derive_fernet_key(fallback_seed))


def encrypt_secret_value(plaintext: str) -> str:
    """Encrypts a secret string setting with Fernet and returns an `enc_v1:` token."""
    if plaintext is None:
        return ""
    text = str(plaintext)
    if text.startswith(ENCRYPTION_PREFIX):
        return text
    token = _get_fernet().encrypt(text.encode("utf-8")).decode("utf-8")
    return f"{ENCRYPTION_PREFIX}{token}"


def decrypt_secret_value(stored_value: str) -> str:
    """Decrypts an `enc_v1:` secret value back to plaintext."""
    if not stored_value:
        return ""
    if not stored_value.startswith(ENCRYPTION_PREFIX):
        return stored_value
    token_str = stored_value[len(ENCRYPTION_PREFIX):]
    try:
        return _get_fernet().decrypt(token_str.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise ValueError("Unable to decrypt secret setting value.") from exc


def mask_secret_value(value: str) -> str:
    """Returns a masked placeholder for UI display."""
    if not value:
        return ""
    if len(value) <= 6:
        return "••••••••"
    return f"••••{value[-4:]}"


def is_masked_placeholder(value: object) -> bool:
    """Checks whether an incoming payload value is an untouched UI mask."""
    return isinstance(value, str) and value.startswith("••••")


def split_database_url(raw_url: str) -> tuple[str, str, str, str]:
    """
    Safely splits `scheme://user:password@host:port/dbname?query` into
    `(scheme, username, password, host_path_query)` without failing under
    Python 3.15+ `urllib.parse` when passwords contain `[`, `]`, `@`, or `#`.
    """
    cleaned = (raw_url or "").strip()
    scheme, sep, rest = cleaned.partition("://")
    if not sep:
        return "", "", "", cleaned

    scheme_lower = scheme.lower()
    if scheme_lower == "sqlite":
        return scheme_lower, "", "", rest

    if "@" in rest:
        userinfo, host_path_query = rest.rsplit("@", 1)
        username, _, password = userinfo.partition(":")
        return scheme_lower, unquote(username), unquote(password), host_path_query

    return scheme_lower, "", "", rest


def mask_database_url(db_url: str) -> str:
    """
    Strips username/password from a database connection URL so credentials
    are never persisted in audit logs or returned in API payloads.
    """
    if not db_url:
        return ""
    try:
        scheme, _, _, host_path_query = split_database_url(db_url)
        if not scheme:
            return "unknown-db"
        if scheme == "sqlite":
            return f"sqlite://{host_path_query}"
        parsed = urlparse(f"{scheme}://{host_path_query}")
        host = parsed.hostname or "unknown-host"
        port = f":{parsed.port}" if parsed.port else ""
        dbname = parsed.path.lstrip("/") or "postgres"
        return f"{scheme}://{host}{port}/{dbname}"
    except Exception:
        return "unknown-db"
