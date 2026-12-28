"""
Universal Storage Hub Helper API for all Life Hub apps (travelhub, account, portfoliohub, etc.).

Calling modules only interact with five prefix-routed operations and never manage
cloud providers, credentials, buckets, or failover mechanics directly:

    - upload_file(file, upload_path="", file_name=None, ...) -> str   (returns "<prefix>/<relative_key>")
    - read_file(file_path, ...)                             -> str | bytes | None
    - delete_file(file_path, ...)                           -> bool
    - copy_file(source_path, dest_upload_path=..., ...)     -> str
    - move_file(source_path, dest_upload_path=..., ...)     -> str
"""

import io
import logging
import mimetypes
import re
import uuid
from typing import Any
from urllib.parse import urlparse

from django.db.models import Q
from rest_framework.exceptions import ValidationError

from storage.adapters.base import StorageAdapterError
from storage.models import GlobalStorageConfig, StorageAsset, StorageInstance
from storage.services.security_validator import ValidatedFileInfo, sanitize_filename, validate_file_safety
from storage.services.storage_router import get_adapter_for_instance, get_eligible_instances
from storage.services.storage_service import StorageService
from storage.url_helper import is_bucket_prefix_adapter


logger = logging.getLogger(__name__)


class _NamedBytesIO(io.BytesIO):
    """Named BytesIO wrapper used when copying/transferring files via upload_file."""

    def __init__(self, data: bytes, name: str, content_type: str | None = None):
        super().__init__(data)
        self.name = name
        self.content_type = content_type
        self.size = len(data)


def format_prefixed_path(prefix: str, remote_key: str, *, deduplicate_prefix: bool = True) -> str:
    """Formats `<prefix>/<remote_key>` cleanly with single forward slashes."""
    clean_prefix = (prefix or "").strip().strip("/")
    clean_key = (remote_key or "").replace("\\", "/").lstrip("/")
    if not clean_prefix:
        return clean_key
    if not clean_key:
        return clean_prefix
    if deduplicate_prefix and clean_key.startswith(f"{clean_prefix}/"):
        return clean_key
    return f"{clean_prefix}/{clean_key}"


def parse_prefixed_path(file_path: str) -> tuple[str, str, str]:
    """
    Parses `<prefix>/<relative_key>` into `(prefix, relative_key, full_clean_path)`.
    Rejects traversal attempts (`..`), schemes (`http://`, `javascript:`), and empty segments.
    """
    raw = (file_path or "").strip()
    if not raw or any(ord(ch) < 32 for ch in raw):
        raise ValidationError({"file_path": ["Storage file path cannot be empty or contain control characters."]})

    parsed = urlparse(raw)
    if parsed.scheme or raw.startswith("//"):
        raise ValidationError({"file_path": ["Expected a prefixed relative storage path, not a URL."]})

    clean = re.sub(r"/{2,}", "/", raw.replace("\\", "/").strip("/"))
    segments = [seg for seg in clean.split("/") if seg]
    if any(seg in (".", "..") for seg in segments):
        raise ValidationError({"file_path": ["Unsafe path segment detected in storage file path."]})

    if len(segments) < 2:
        raise ValidationError(
            {"file_path": ["Storage file path must include routing prefix and key (e.g. '<prefix>/<path>')."]}
        )

    prefix = segments[0]
    rel_key = "/".join(segments[1:])
    return prefix, rel_key, f"{prefix}/{rel_key}"


def _build_target_filename(
    file_obj: Any,
    file_name: str | None,
    unique_filename: bool,
) -> tuple[str, ValidatedFileInfo]:
    """Validates uploaded file bytes and resolves the final safe target filename."""
    file_info = validate_file_safety(
        file_obj,
        preferred_name=str(file_name).strip() if file_name else None,
    )
    validated_ext = (file_info.extension or "").lower().lstrip(".")

    if file_name and str(file_name).strip():
        safe_custom = sanitize_filename(str(file_name).strip())
        parts = [p for p in safe_custom.split(".") if p]
        config = GlobalStorageConfig.get_settings()
        blocked = {str(e).lower().lstrip(".") for e in (config.blocked_extensions or [])}

        if len(parts) >= 2:
            custom_ext = parts[-1].lower()
            if custom_ext in blocked:
                raise ValidationError({"file_name": [f"Extension '.{custom_ext}' is not allowed."]})
            if config.reject_double_extensions and any(p.lower() in blocked for p in parts[1:-1]):
                raise ValidationError({"file_name": ["Suspicious double extension in file_name is not allowed."]})
            stem = ".".join(parts[:-1]) or "file"
            # Preserve jpg/jpeg alias cleanly; otherwise keep verified content extension
            if custom_ext == validated_ext or {custom_ext, validated_ext} == {"jpg", "jpeg"}:
                final_ext = custom_ext
            else:
                final_ext = validated_ext or custom_ext
        else:
            stem = safe_custom
            final_ext = validated_ext
    else:
        stem = (
            file_info.safe_name.rsplit(".", 1)[0]
            if "." in file_info.safe_name
            else file_info.safe_name
        )
        final_ext = validated_ext

    clean_stem = re.sub(r"[^a-zA-Z0-9._-]", "_", stem).strip("._") or "file"
    if unique_filename:
        clean_stem = f"{clean_stem}_{uuid.uuid4().hex[:8]}"

    target_name = f"{clean_stem}.{final_ext}" if final_ext else clean_stem
    return target_name, file_info


def _resolve_instance_and_asset(file_path: str) -> tuple[str, str, str, StorageInstance | None, StorageAsset | None]:
    """Resolves routing prefix -> `(prefix, rel_key, full_key, instance, latest_matching_asset)`."""
    prefix, rel_key, full_key = parse_prefixed_path(file_path)
    instance = (
        StorageInstance.objects.select_related("provider", "mode")
        .filter(prefix=prefix)
        .first()
    )
    if not instance:
        return prefix, rel_key, full_key, None, None

    asset = (
        StorageAsset.objects.select_related("instance", "instance__provider", "instance__mode")
        .filter(instance=instance)
        .filter(Q(remote_file_key=rel_key) | Q(remote_file_key=full_key))
        .order_by("-updated_at", "-id")
        .first()
    )
    return prefix, rel_key, full_key, instance, asset


def upload_file(
    file: Any,
    upload_path: str = "",
    file_name: str | None = None,
    *,
    entity_type: str = "general",
    entity_id: str = "global",
    uploaded_by: Any = None,
    unique_filename: bool = True,
    fallback_if_unavailable: bool = False,
    metadata: dict[str, Any] | None = None,
    instance_id: str | None = None,
) -> str | None:
    """
    Uploads `file` using configured Storage Hub priority routing + automatic failover
    and returns the stored path prefixed with the chosen instance's routing prefix
    (e.g. `"supa-main/travelhub/travelspots/trv_01.../spot_images/hero_1234abcd.jpg"`).

    Returns None ONLY if `fallback_if_unavailable=True`, `instance_id` is omitted,
    and no writable active StorageInstance is configured for `entity_type`.
    """
    target_filename, file_info = _build_target_filename(file, file_name, unique_filename=unique_filename)

    explicit_instance_id = (instance_id or "").strip() or None
    if not explicit_instance_id:
        if not get_eligible_instances(file_info, entity_type=entity_type):
            if fallback_if_unavailable:
                return None
            raise ValidationError(
                {"storage": [f"No active writable storage instance available for '{entity_type}'."]}
            )

    clean_folder = (upload_path or "").strip() or None
    use_custom_path = bool(clean_folder or file_name)
    relative_path = target_filename if use_custom_path else None

    asset = StorageService.upload_file(
        file_obj=file,
        entity_type=entity_type,
        entity_id=entity_id,
        uploaded_by=uploaded_by,
        instance_id=explicit_instance_id,
        metadata=metadata,
        target_folder=clean_folder,
        relative_path=relative_path,
    )
    return format_prefixed_path(
        asset.instance.prefix,
        asset.remote_file_key,
        deduplicate_prefix=not use_custom_path,
    )


def read_file(
    file_path: str | None,
    *,
    expires_in: int = 3600,
    as_bytes: bool = False,
) -> str | bytes | None:
    """
    Reads a stored path (`"<prefix>/<relative_key>"`) by resolving the target StorageInstance
    from its leading routing prefix:
      - Returns a public or pre-signed URL (`str | None`) by default (`as_bytes=False`).
      - Returns raw binary content (`bytes`) when `as_bytes=True`.
    """
    raw = (file_path or "").strip() if file_path else ""
    if not raw:
        return None

    # Allow backwards-compatible plain URLs when resolving URL strings (never fetch URLs for bytes)
    if raw.startswith(("http://", "https://")):
        if as_bytes:
            raise ValidationError({"file_path": ["Cannot download raw bytes from an external HTTP URL."]})
        return raw

    _, rel_key, _, instance, asset = _resolve_instance_and_asset(raw)
    if not instance:
        if as_bytes:
            raise ValidationError({"file_path": ["No storage instance matches the routing prefix in file_path."]})
        return None

    if not instance.is_active or not instance.mode.is_active or not instance.mode.allow_reads:
        if as_bytes:
            raise ValidationError({"storage": [f"Reads are disabled on instance '{instance.name}'."]})
        return None

    if asset is not None and asset.status != "ACTIVE":
        if as_bytes:
            raise ValidationError({"file_path": ["Requested file is no longer active."]})
        return None

    target_asset = asset or StorageAsset(
        instance=instance,
        instance_prefix=instance.prefix,
        remote_file_key=rel_key,
        status="ACTIVE",
    )

    if as_bytes:
        adapter = get_adapter_for_instance(instance)
        try:
            return adapter.download_bytes(target_asset)
        except StorageAdapterError as exc:
            raise ValidationError({"storage": [str(exc)]}) from exc

    adapter_code = instance.provider.adapter_code if instance.provider_id else ""
    if instance.is_public and is_bucket_prefix_adapter(adapter_code):
        resolved = instance.resolve_public_url(target_asset.remote_file_key)
        if resolved:
            return resolved

    adapter = get_adapter_for_instance(instance)
    return adapter.get_url(target_asset, expires_in=expires_in) or target_asset.public_url or None


def delete_file(
    file_path: str | None,
    *,
    soft: bool = False,
    ignore_remote_permission_error: bool = True,
) -> bool:
    """
    Deletes a stored object identified by `<prefix>/<relative_key>`, automatically routing to
    the owning StorageInstance and updating Storage Hub asset/quota tracking cleanly.
    """
    raw = (file_path or "").strip() if file_path else ""
    if not raw or raw.startswith(("http://", "https://")):
        return False

    _, rel_key, _, instance, asset = _resolve_instance_and_asset(raw)
    if not instance:
        return False

    if asset is not None and asset.status == "ACTIVE":
        return StorageService.delete_file(
            asset,
            soft=soft,
            ignore_remote_permission_error=ignore_remote_permission_error,
        )

    if not soft:
        adapter = get_adapter_for_instance(instance)
        ephemeral = StorageAsset(
            instance=instance,
            instance_prefix=instance.prefix,
            remote_file_key=rel_key,
        )
        try:
            adapter.delete(ephemeral)
        except StorageAdapterError as exc:
            if ignore_remote_permission_error or not instance.mode.allow_uploads:
                logger.warning(
                    "Skipping remote delete on restricted instance '%s' for path '%s': %s",
                    instance.prefix,
                    raw,
                    exc,
                )
            else:
                raise
    return True


def copy_file(
    source_path: str,
    dest_upload_path: str | None = None,
    dest_file_name: str | None = None,
    *,
    target_instance_id: str | None = None,
    entity_type: str | None = None,
    entity_id: str | None = None,
    uploaded_by: Any = None,
    unique_filename: bool = False,
    metadata: dict[str, Any] | None = None,
) -> str:
    """
    Copies an object from `source_path` (`"<src_prefix>/<key>"`) to `dest_upload_path` /
    `dest_file_name` (on priority-selected instance or `target_instance_id`) and returns
    the new prefixed path (`"<dest_prefix>/<new_key>"`).
    """
    _, rel_key, _, src_instance, src_asset = _resolve_instance_and_asset(source_path)
    if not src_instance:
        raise ValidationError({"source_path": ["Source storage instance prefix not found."]})

    raw_bytes = read_file(source_path, as_bytes=True)
    if raw_bytes is None:
        raise ValidationError({"source_path": ["Unable to read bytes from source file."]})

    if src_asset and src_asset.file_name:
        default_name = src_asset.file_name
    else:
        default_name = rel_key.rsplit("/", 1)[-1] or "copied_file"
    if "." not in default_name and src_asset and src_asset.file_extension:
        default_name = f"{default_name}.{src_asset.file_extension}"

    default_folder = rel_key.rsplit("/", 1)[0] if "/" in rel_key else ""
    final_folder = default_folder if dest_upload_path is None else dest_upload_path
    final_name = dest_file_name or default_name
    final_entity_type = entity_type or (src_asset.entity_type if src_asset else "general")
    final_entity_id = entity_id or (src_asset.entity_id if src_asset else "global")
    mime = (
        (src_asset.mime_type if src_asset else None)
        or mimetypes.guess_type(final_name)[0]
        or "application/octet-stream"
    )

    # Avoid overwriting the exact same path silently when copying without specifying a new path/name/target
    effective_unique = unique_filename or (
        dest_upload_path is None and dest_file_name is None and target_instance_id is None
    )

    buffer = _NamedBytesIO(raw_bytes, name=final_name, content_type=mime)
    copied_path = upload_file(
        file=buffer,
        upload_path=final_folder,
        file_name=final_name,
        entity_type=final_entity_type,
        entity_id=final_entity_id,
        uploaded_by=uploaded_by or (src_asset.uploaded_by if src_asset else None),
        unique_filename=effective_unique,
        fallback_if_unavailable=False,
        metadata={
            "copied_from": source_path,
            **(metadata or {}),
        },
        instance_id=target_instance_id,
    )
    if not copied_path:
        raise ValidationError({"storage": ["Failed to copy file to any eligible storage instance."]})
    return copied_path


def move_file(
    source_path: str,
    dest_upload_path: str | None = None,
    dest_file_name: str | None = None,
    *,
    target_instance_id: str | None = None,
    entity_type: str | None = None,
    entity_id: str | None = None,
    uploaded_by: Any = None,
    unique_filename: bool = False,
    ignore_delete_error: bool = True,
    metadata: dict[str, Any] | None = None,
) -> str:
    """
    Moves an object from `source_path` to `dest_upload_path` / `dest_file_name` by copying
    to the destination first and deleting the source path once upload succeeds.
    Returns the new prefixed storage path (`"<dest_prefix>/<new_key>"`).
    """
    _, _, norm_source = parse_prefixed_path(source_path)
    new_path = copy_file(
        source_path=source_path,
        dest_upload_path=dest_upload_path,
        dest_file_name=dest_file_name,
        target_instance_id=target_instance_id,
        entity_type=entity_type,
        entity_id=entity_id,
        uploaded_by=uploaded_by,
        unique_filename=unique_filename,
        metadata={
            "moved_from": source_path,
            **(metadata or {}),
        },
    )

    if new_path != norm_source:
        delete_file(
            source_path,
            soft=False,
            ignore_remote_permission_error=ignore_delete_error,
        )

    return new_path
