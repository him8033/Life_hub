"""
Shared URL normalization, derivation, and path-composition helpers for Multi-Cloud Storage Hub.
Placed at `storage/url_helper.py` (alongside `storage/encryption.py`) so models, adapters,
services, and serializers share a single URL resolver without circular imports.
"""

from typing import Any
from urllib.parse import quote, urlparse

PATH_BASED_ADAPTERS = frozenset({"supabase", "s3", "local", "cloudinary"})
BUCKET_PREFIX_ADAPTERS = frozenset({"supabase", "s3", "local"})


def is_path_based_adapter(adapter_code: str | None) -> bool:
    """Returns True for providers whose files live at stable relative folder paths."""
    return (adapter_code or "").strip().lower() in PATH_BASED_ADAPTERS


def is_bucket_prefix_adapter(adapter_code: str | None) -> bool:
    """Returns True for providers whose public URLs are `<public_base_url>/<relative_key>`."""
    return (adapter_code or "").strip().lower() in BUCKET_PREFIX_ADAPTERS


def normalize_supabase_url(raw_url: str) -> str:
    """Normalizes Supabase Project or S3-compat URLs to the base REST origin."""
    cleaned = (raw_url or "").strip().rstrip("/")
    if not cleaned:
        return ""
    if "://" not in cleaned:
        cleaned = f"https://{cleaned}"
    parsed = urlparse(cleaned)
    if not parsed.scheme or not parsed.netloc:
        return cleaned

    host = parsed.netloc
    if host.endswith(".storage.supabase.co"):
        host = host[: -len(".storage.supabase.co")] + ".supabase.co"

    path = parsed.path or ""
    storage_idx = path.find("/storage/v1")
    if storage_idx != -1:
        path = path[:storage_idx]

    return f"{parsed.scheme}://{host}{path.rstrip('/')}"


def validate_public_base_url(value: str | None) -> str:
    """
    Validates and normalizes `public_base_url`.
    Allows empty string, `https://...` / `http://...`, or single-leading-slash `/media/...` paths.
    Rejects unsafe schemes (`javascript:`, `data:`), traversal (`..`), queries, or fragments.
    """
    cleaned = (value or "").strip().rstrip("/")
    if not cleaned:
        return ""

    if any(ch in cleaned for ch in ("?", "#", "\n", "\r", "\t")):
        raise ValueError("public_base_url cannot contain query parameters, fragments, or control characters.")

    if ".." in cleaned.replace("\\", "/").split("/"):
        raise ValueError("public_base_url cannot contain parent directory traversal ('..').")

    if cleaned.startswith("/"):
        if cleaned.startswith("//"):
            raise ValueError("Protocol-relative URLs ('//...') are not allowed for public_base_url.")
        return cleaned

    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ("https", "http") or not parsed.netloc:
        raise ValueError("public_base_url must be a valid https:// (or http://) URL or /relative path.")

    return f"{parsed.scheme.lower()}://{parsed.netloc}{parsed.path.rstrip('/')}"


def sanitize_relative_storage_key(remote_key: str) -> str:
    """
    Validates and normalizes a relative storage object key.
    Rejects parent-directory traversal (`..`) and embedded URL schemes.
    """
    cleaned = (remote_key or "").strip().replace("\\", "/").lstrip("/")
    if not cleaned:
        return ""

    if any(ch in cleaned for ch in ("?", "#", "\n", "\r")):
        raise ValueError("Storage key cannot contain query, fragment, or newline characters.")

    if cleaned.lower().startswith(("http://", "https://", "javascript:", "data:")):
        raise ValueError("Storage key must be a relative path, not a full URL.")

    segments = [seg for seg in cleaned.split("/") if seg and seg != "."]
    if any(seg == ".." for seg in segments):
        raise ValueError("Unsafe parent directory traversal ('..') is not allowed in storage keys.")

    return "/".join(segments)


def join_public_base_url(base_url: str, remote_file_key: str) -> str:
    """Safely composes `<public_base_url>/<quoted_relative_key>` without mutating folder slashes."""
    clean_base = (base_url or "").strip().rstrip("/")
    clean_key = sanitize_relative_storage_key(remote_file_key)
    if not clean_base or not clean_key:
        return ""
    encoded_key = quote(clean_key, safe="/")
    return f"{clean_base}/{encoded_key}"


def derive_public_base_url(adapter_code: str | None, credentials: dict[str, Any] | None) -> str:
    """
    Computes the non-secret runtime read URL prefix for path-based cloud adapters.
    ID-based providers (`gdrive`, `vimeo`) return "" because their URLs use generated IDs.
    """
    code = (adapter_code or "").strip().lower()
    creds = credentials or {}

    if code == "supabase":
        public_domain = (creds.get("public_domain") or "").strip().rstrip("/")
        if public_domain:
            return validate_public_base_url(public_domain)
        supabase_url = normalize_supabase_url(creds.get("supabase_url") or "")
        bucket_name = (creds.get("bucket_name") or "").strip()
        if supabase_url and bucket_name:
            return validate_public_base_url(f"{supabase_url}/storage/v1/object/public/{bucket_name}")
        return ""

    if code == "s3":
        public_domain = (creds.get("public_domain") or "").strip().rstrip("/")
        if public_domain:
            return validate_public_base_url(public_domain)
        bucket = (creds.get("bucket_name") or "").strip()
        if not bucket:
            return ""
        endpoint_url = (creds.get("endpoint_url") or "").strip().rstrip("/")
        if endpoint_url:
            return validate_public_base_url(f"{endpoint_url}/{bucket}")
        region = (creds.get("region") or "us-east-1").strip()
        return validate_public_base_url(f"https://{bucket}.s3.{region}.amazonaws.com")

    if code == "local":
        raw_base = (creds.get("public_base_url") or "/media/storage_local").strip().rstrip("/")
        resolved = f"http://localhost{raw_base}" if raw_base.startswith("/") else raw_base
        return validate_public_base_url(resolved)

    if code == "cloudinary":
        public_domain = (creds.get("public_domain") or "").strip().rstrip("/")
        if public_domain:
            return validate_public_base_url(public_domain)
        cloud_name = (creds.get("cloud_name") or "").strip()
        if cloud_name:
            return validate_public_base_url(f"https://res.cloudinary.com/{cloud_name}")
        return ""

    return ""


def resolve_cloudinary_public_url(instance: Any, asset: Any) -> str:
    """
    Dynamically constructs Cloudinary delivery URLs from `public_base_url` or `cloud_name`
    combined with `asset.remote_file_key` (`public_id`).
    """
    from cloudinary.utils import cloudinary_url

    base_url = (getattr(instance, "public_base_url", "") or "").strip().rstrip("/")
    clean_key = sanitize_relative_storage_key(getattr(asset, "remote_file_key", "") or "")
    if not clean_key:
        return getattr(asset, "public_url", "") or ""

    cloud_name = ""
    if base_url:
        parsed = urlparse(base_url)
        if parsed.netloc.lower() == "res.cloudinary.com":
            parts = [p for p in parsed.path.split("/") if p]
            if parts:
                cloud_name = parts[0]
        else:
            return join_public_base_url(base_url, clean_key)

    if not cloud_name:
        creds = instance.get_credentials() or {}
        cloud_name = (creds.get("cloud_name") or "").strip()

    if not cloud_name:
        return getattr(asset, "public_url", "") or ""

    meta = getattr(asset, "metadata", None) or {}
    url, _ = cloudinary_url(
        clean_key,
        cloud_name=cloud_name,
        resource_type=meta.get("resource_type", "image"),
        type=meta.get("delivery_type", "upload"),
        sign_url=False,
        secure=True,
    )
    return url
