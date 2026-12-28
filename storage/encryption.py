"""
Credential encryption utilities for StorageInstance.
Encrypts all cloud provider API keys, secrets, tokens, and service account JSONs
at rest using Fernet symmetric authenticated encryption (AES-128-CBC + HMAC-SHA256).
"""

import base64
import hashlib
import json
import os
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings


ENCRYPTION_PREFIX = "enc_v1:"

SECRET_CREDENTIAL_FIELDS = frozenset(
    {
        "api_key",
        "api_secret",
        "access_key",
        "secret_key",
        "service_role_key",
        "access_token",
        "client_secret",
        "refresh_token",
        "service_account_json",
    }
)


def _derive_fernet_key(raw_key: str) -> bytes:
    """
    Returns a valid 32-byte URL-safe base64 Fernet key.
    If raw_key is already a valid Fernet key, uses it directly; otherwise derives one via SHA-256.
    """
    raw_bytes = raw_key.strip().encode("utf-8")
    try:
        Fernet(raw_bytes)
        return raw_bytes
    except Exception:
        digest = hashlib.sha256(raw_bytes).digest()
        return base64.urlsafe_b64encode(digest)


def _get_fernet() -> Fernet:
    """
    Resolves the active Fernet cipher from STORAGE_ENCRYPTION_KEY or settings.SECRET_KEY.
    """
    configured_key = (
        getattr(settings, "STORAGE_ENCRYPTION_KEY", None)
        or os.environ.get("STORAGE_ENCRYPTION_KEY")
    )
    if configured_key:
        return Fernet(_derive_fernet_key(configured_key))

    fallback_seed = f"{settings.SECRET_KEY}::life_hub_storage_credentials_v1"
    return Fernet(_derive_fernet_key(fallback_seed))


def encrypt_credentials(credentials: dict[str, Any]) -> str:
    """
    Serializes and encrypts a dictionary of provider credentials.
    Always returns an encrypted string prefixed with `enc_v1:`.
    """
    if not isinstance(credentials, dict):
        raise ValueError("Credentials must be a dictionary.")

    payload = json.dumps(credentials, sort_keys=True, separators=(",", ":")).encode("utf-8")
    token = _get_fernet().encrypt(payload).decode("utf-8")
    return f"{ENCRYPTION_PREFIX}{token}"


def decrypt_credentials(encrypted_value: str) -> dict[str, Any]:
    """
    Decrypts an encrypted credentials payload back into a Python dictionary.
    """
    if not encrypted_value:
        return {}

    token_str = encrypted_value
    if token_str.startswith(ENCRYPTION_PREFIX):
        token_str = token_str[len(ENCRYPTION_PREFIX):]
    else:
        raise ValueError("Stored credentials are not in encrypted format.")

    try:
        decrypted_bytes = _get_fernet().decrypt(token_str.encode("utf-8"))
        data = json.loads(decrypted_bytes.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Decrypted credentials payload is invalid.")
        return data
    except InvalidToken as exc:
        raise ValueError("Failed to decrypt storage credentials: invalid encryption key or corrupted data.") from exc


def is_masked_value(value: Any) -> bool:
    """Returns True if a credential value is a frontend masked placeholder."""
    return isinstance(value, str) and value.startswith("••••")


def mask_credentials(credentials: dict[str, Any]) -> dict[str, Any]:
    """
    Returns a safe view of credentials with secret values masked for API responses.
    Non-secret routing fields (cloud_name, bucket_name, endpoint_url, etc.) remain visible.
    """
    if not isinstance(credentials, dict):
        return {}

    masked: dict[str, Any] = {}
    for key, value in credentials.items():
        if key in SECRET_CREDENTIAL_FIELDS:
            str_val = str(value or "")
            if not str_val:
                masked[key] = ""
            elif key == "service_account_json" or len(str_val) <= 6:
                masked[key] = "••••••••"
            else:
                masked[key] = f"••••{str_val[-4:]}"
        else:
            masked[key] = value
    return masked
