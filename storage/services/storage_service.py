"""
Global Storage Service API.
Provides unified functions to upload, read, update, delete, download, and health-check
files across any configured cloud provider instance.
"""

import io
import logging
import re
import uuid
from typing import Any

from django.db import transaction
from django.db.models import F
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from life_hub.utils import generate_ulid_with_prefix
from storage.adapters.base import StorageAdapterError
from storage.models import StorageAsset, StorageInstance
from storage.services.security_validator import validate_file_safety
from storage.services.storage_router import (
    decide_target_instance,
    get_adapter_for_instance,
    get_eligible_instances,
)
from storage.url_helper import is_bucket_prefix_adapter


logger = logging.getLogger(__name__)

_FAILOVER_BUFFER_MAX_BYTES = 100 * 1024 * 1024


class _RewindableBytesIO(io.BytesIO):
    """Named in-memory stream so priority failover never hits exhausted/closed streams."""

    def __init__(self, data: bytes, name: str, content_type: str | None = None):
        super().__init__(data)
        self.name = name
        self.content_type = content_type
        self.size = len(data)


class StorageService:
    """Universal multi-cloud storage facade for all Life Hub apps."""

    @staticmethod
    def _resolve_asset(asset_or_id: StorageAsset | str) -> StorageAsset:
        asset_id = (
            asset_or_id.storageasset_id
            if isinstance(asset_or_id, StorageAsset)
            else asset_or_id
        )
        asset = (
            StorageAsset.objects.select_related("instance", "instance__provider", "instance__mode")
            .filter(storageasset_id=asset_id)
            .first()
        )
        if not asset:
            raise ValidationError({"asset": [f"Storage asset '{asset_id}' not found."]})
        return asset

    @staticmethod
    def _sanitize_folder_segments(raw_path: str | None) -> list[str]:
        if not raw_path:
            return []
        segments: list[str] = []
        for raw_seg in raw_path.replace("\\", "/").split("/"):
            seg = raw_seg.strip()
            if not seg or seg == ".":
                continue
            if seg == "..":
                raise ValidationError({"path": ["Unsafe parent directory reference ('..') is not allowed."]})
            safe_seg = re.sub(r"[^a-zA-Z0-9._-]", "_", seg).strip("._") or "folder"
            segments.append(safe_seg[:80])
        return segments

    @staticmethod
    def upload_file(
        file_obj: Any,
        entity_type: str = "general",
        entity_id: str = "global",
        uploaded_by: Any = None,
        instance_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        target_folder: str | None = None,
        relative_path: str | None = None,
    ) -> StorageAsset:
        """
        Global upload entrypoint:
        1. Validates file safety (whitelist, blocklist, double extensions, magic bytes, SHA-256).
        2. Selects target instance(s) via router (with automatic failover if instance_id is not pinned).
        3. Calls the isolated provider adapter to upload bytes with the instance prefix (or custom folder/relative path).
        4. Records (or updates on same remote key) StorageAsset and updates instance capacity counters atomically.
        """
        file_info = validate_file_safety(file_obj)

        folder_segments = StorageService._sanitize_folder_segments(target_folder)
        rel_segments = StorageService._sanitize_folder_segments(relative_path)
        has_custom_path = bool(folder_segments or rel_segments)
        custom_dir_segments = folder_segments + (rel_segments[:-1] if len(rel_segments) > 1 else [])
        custom_file_name = rel_segments[-1] if rel_segments else file_info.safe_name

        if instance_id:
            candidates = [decide_target_instance(file_info, entity_type=entity_type, instance_id=instance_id)]
        else:
            candidates = get_eligible_instances(file_info, entity_type=entity_type)
            if not candidates:
                # Calls decide_target_instance to emit the detailed error message
                decide_target_instance(file_info, entity_type=entity_type)

        raw_payload: bytes | None = None
        if len(candidates) > 1 and file_info.file_size_bytes <= _FAILOVER_BUFFER_MAX_BYTES:
            if hasattr(file_obj, "seek") and not getattr(file_obj, "closed", False):
                file_obj.seek(0)
            raw_payload = file_obj.read()
            if hasattr(file_obj, "seek") and not getattr(file_obj, "closed", False):
                file_obj.seek(0)

        last_error: Exception | None = None
        failed_attempts: list[str] = []
        for instance in candidates:
            asset_id = generate_ulid_with_prefix("ast")
            if has_custom_path:
                remote_path = "/".join(custom_dir_segments + [custom_file_name])
            else:
                remote_path = f"{instance.prefix}/{entity_type}/{asset_id}.{file_info.extension}"

            try:
                adapter = get_adapter_for_instance(instance)
                if raw_payload is not None:
                    attempt_file: Any = _RewindableBytesIO(
                        raw_payload,
                        name=getattr(file_obj, "name", None) or file_info.safe_name,
                        content_type=getattr(file_obj, "content_type", None) or file_info.mime_type,
                    )
                else:
                    if hasattr(file_obj, "seek") and not getattr(file_obj, "closed", False):
                        file_obj.seek(0)
                    attempt_file = file_obj

                upload_result = adapter.upload(
                    file_obj=attempt_file,
                    instance=instance,
                    remote_path=remote_path,
                    content_type=file_info.mime_type,
                )
            except Exception as exc:
                logger.warning(
                    "Upload failed on storage instance '%s' (%s, priority=%s, %s): %s",
                    instance.name,
                    instance.prefix,
                    instance.priority,
                    instance.provider.slug if instance.provider_id else "unknown",
                    exc,
                )
                last_error = exc
                failed_attempts.append(f"{instance.name} (priority {instance.priority}): {exc}")
                continue

            new_size = int(upload_result.file_size_bytes or file_info.file_size_bytes or 0)
            merged_meta = {**(upload_result.metadata or {}), **(metadata or {})}
            if relative_path:
                merged_meta["relative_path"] = "/".join(rel_segments)
            if target_folder:
                merged_meta["target_folder"] = "/".join(folder_segments)

            with transaction.atomic():
                existing = (
                    StorageAsset.objects.filter(
                        instance=instance,
                        remote_file_key=upload_result.remote_key,
                    ).first()
                    if has_custom_path
                    else None
                )
                if existing:
                    old_size = existing.file_size_bytes if existing.status == "ACTIVE" else 0
                    was_inactive = existing.status != "ACTIVE"
                    existing.public_url = "" if instance.is_path_based else upload_result.public_url
                    existing.file_name = file_info.safe_name
                    existing.file_extension = file_info.extension
                    existing.file_size_bytes = new_size
                    existing.mime_type = upload_result.mime_type or file_info.mime_type
                    existing.sha256_hash = file_info.sha256_hash
                    existing.metadata = {**(existing.metadata or {}), **merged_meta}
                    existing.entity_type = entity_type
                    existing.entity_id = entity_id
                    existing.uploaded_by = uploaded_by
                    existing.status = "ACTIVE"
                    existing.save()

                    size_delta = new_size - old_size
                    count_delta = 1 if was_inactive else 0
                    if size_delta != 0 or count_delta != 0:
                        StorageInstance.objects.filter(pk=instance.pk).update(
                            used_storage_bytes=F("used_storage_bytes") + size_delta,
                            files_count=F("files_count") + count_delta,
                        )
                    asset = existing
                else:
                    asset = StorageAsset.objects.create(
                        storageasset_id=asset_id,
                        instance=instance,
                        instance_prefix=instance.prefix,
                        remote_file_key=upload_result.remote_key,
                        public_url="" if instance.is_path_based else upload_result.public_url,
                        file_name=file_info.safe_name,
                        file_extension=file_info.extension,
                        file_size_bytes=new_size,
                        mime_type=upload_result.mime_type or file_info.mime_type,
                        sha256_hash=file_info.sha256_hash,
                        metadata=merged_meta,
                        entity_type=entity_type,
                        entity_id=entity_id,
                        uploaded_by=uploaded_by,
                        status="ACTIVE",
                    )
                    StorageInstance.objects.filter(pk=instance.pk).update(
                        used_storage_bytes=F("used_storage_bytes") + asset.file_size_bytes,
                        files_count=F("files_count") + 1,
                    )
                instance.refresh_from_db(fields=["used_storage_bytes", "files_count"])

            return asset

        detail = "; ".join(failed_attempts) if failed_attempts else str(last_error)
        raise ValidationError(
            {"storage": [f"All eligible storage instances failed during upload: {detail}"]}
        )

    @staticmethod
    def resolve_asset_public_url(asset: StorageAsset) -> str:
        """
        Lightweight dynamic read URL resolver used by serializers without running per-row
        credential decryption on bucket-prefix public instances (`supabase`, `s3`, `local`).
        Returns "" for disabled/unreadable/private instances.
        """
        if not asset or asset.status != "ACTIVE" or not asset.instance_id:
            return ""
        inst = asset.instance
        if not inst.is_active or not inst.mode.is_active or not inst.mode.allow_reads:
            return ""
        if not inst.is_public:
            return ""

        adapter_code = inst.provider.adapter_code if inst.provider_id else ""
        if is_bucket_prefix_adapter(adapter_code):
            resolved = inst.resolve_public_url(asset.remote_file_key)
            if resolved:
                return resolved

        return StorageService.get_file_url(asset) or asset.public_url or ""

    @staticmethod
    def get_entity_upload_targets(entity_type: str = "travel_spot") -> list[StorageInstance]:
        """
        Returns active, writable StorageInstances eligible to store files for `entity_type`,
        ordered by priority ascending.
        """
        normalized_entity = (entity_type or "general").strip().lower()
        instances = (
            StorageInstance.objects.select_related("provider", "mode")
            .filter(
                is_active=True,
                provider__is_active=True,
                mode__is_active=True,
                mode__allow_uploads=True,
            )
            .order_by("priority", "used_storage_bytes", "name")
        )
        eligible: list[StorageInstance] = []
        for inst in instances:
            if inst.category_scope:
                scopes = {str(s).strip().lower() for s in inst.category_scope if str(s).strip()}
                if scopes and normalized_entity not in scopes:
                    continue
            eligible.append(inst)
        return eligible

    @staticmethod
    def upload_entity_asset(
        file_obj: Any,
        entity_type: str,
        entity_id: str,
        uploaded_by: Any = None,
        instance_id: str | None = None,
        target_folder: str | None = None,
        unique_filename: bool = True,
        fallback_if_unavailable: bool = True,
        metadata: dict[str, Any] | None = None,
    ) -> StorageAsset | None:
        """
        Reusable Storage Hub upload helper for domain modules (e.g., TravelSpot manual uploads).
        - If `instance_id` is passed explicitly, uploads strictly to that instance.
        - Otherwise routes automatically to the highest-priority eligible writable instance.
        - If `unique_filename=True` and `target_folder` is given, assigns a collision-safe filename
          via `relative_path` so cropped/re-uploaded files inside the same entity folder never overwrite prior ones.
        - Returns None ONLY when no writable instance exists (and `instance_id` was not passed) and
          `fallback_if_unavailable=True`, allowing legacy callers to fall back gracefully.
        """
        file_info = validate_file_safety(file_obj)

        explicit_instance_id = (instance_id or "").strip() or None
        if not explicit_instance_id:
            if not get_eligible_instances(file_info, entity_type=entity_type):
                if fallback_if_unavailable:
                    return None
                raise ValidationError(
                    {"storage": [f"No active writable storage instance available for '{entity_type}'."]}
                )

        relative_path: str | None = None
        if target_folder and unique_filename:
            stem = file_info.safe_name.rsplit(".", 1)[0] if "." in file_info.safe_name else file_info.safe_name
            unique_tag = uuid.uuid4().hex[:8]
            relative_path = (
                f"{stem}_{unique_tag}.{file_info.extension}"
                if file_info.extension
                else f"{stem}_{unique_tag}"
            )

        return StorageService.upload_file(
            file_obj=file_obj,
            entity_type=entity_type,
            entity_id=entity_id,
            uploaded_by=uploaded_by,
            instance_id=explicit_instance_id,
            metadata=metadata,
            target_folder=target_folder,
            relative_path=relative_path,
        )

    @staticmethod
    def get_file_url(asset_or_id: StorageAsset | str, expires_in: int = 3600) -> str | None:
        """
        Global read entrypoint: checks instance & mode read permissions and returns URL.
        Returns None if the instance is disabled or reads are disallowed.
        """
        asset = StorageService._resolve_asset(asset_or_id)
        if asset.status != "ACTIVE":
            return None
        if not asset.instance.is_active or not asset.instance.mode.is_active or not asset.instance.mode.allow_reads:
            return None

        adapter = get_adapter_for_instance(asset.instance)
        return adapter.get_url(asset, expires_in=expires_in)

    @staticmethod
    def update_file(asset_or_id: StorageAsset | str, new_file_obj: Any) -> StorageAsset:
        """
        Global update entrypoint: validates new file, replaces remote content on the owning instance,
        and updates asset size/hash/metadata.
        """
        asset = StorageService._resolve_asset(asset_or_id)
        if not asset.instance.is_active or not asset.instance.mode.allow_uploads:
            raise ValidationError(
                {"storage": [f"Instance '{asset.instance.name}' is not writable ({asset.instance.mode.name})."]}
            )

        file_info = validate_file_safety(new_file_obj, instance=asset.instance)
        adapter = get_adapter_for_instance(asset.instance)

        if hasattr(new_file_obj, "seek"):
            new_file_obj.seek(0)
        result = adapter.update(asset, new_file_obj, content_type=file_info.mime_type)

        size_delta = (result.file_size_bytes or file_info.file_size_bytes) - asset.file_size_bytes
        with transaction.atomic():
            asset.remote_file_key = result.remote_key
            asset.public_url = "" if asset.instance.is_path_based else result.public_url
            asset.file_name = file_info.safe_name
            asset.file_extension = file_info.extension
            asset.file_size_bytes = result.file_size_bytes or file_info.file_size_bytes
            asset.mime_type = result.mime_type or file_info.mime_type
            asset.sha256_hash = file_info.sha256_hash
            asset.metadata = result.metadata or asset.metadata
            asset.save()

            if size_delta != 0:
                StorageInstance.objects.filter(pk=asset.instance_id).update(
                    used_storage_bytes=F("used_storage_bytes") + size_delta
                )

        return asset

    @staticmethod
    def delete_file(
        asset_or_id: StorageAsset | str,
        soft: bool = False,
        ignore_remote_permission_error: bool = False,
    ) -> bool:
        """
        Global delete entrypoint: deletes remote object (unless soft=True) and updates counters.
        If `ignore_remote_permission_error` is True or instance is read-only, remote delete
        permission failures are logged and DB state is cleaned up safely.
        """
        asset = StorageService._resolve_asset(asset_or_id)
        instance = asset.instance

        if not soft:
            adapter = get_adapter_for_instance(instance)
            try:
                adapter.delete(asset)
            except StorageAdapterError as exc:
                if ignore_remote_permission_error or not instance.mode.allow_uploads:
                    logger.warning(
                        "Skipping remote delete on read-only/restricted instance '%s' for asset '%s': %s",
                        instance.prefix,
                        asset.storageasset_id,
                        exc,
                    )
                else:
                    raise

        with transaction.atomic():
            new_used = max(0, instance.used_storage_bytes - asset.file_size_bytes)
            new_count = max(0, instance.files_count - 1)
            StorageInstance.objects.filter(pk=instance.pk).update(
                used_storage_bytes=new_used,
                files_count=new_count,
            )
            if soft:
                asset.status = "DELETED"
                asset.save(update_fields=["status", "updated_at"])
            else:
                asset.delete()
        return True

    @staticmethod
    def register_external_asset(
        instance: StorageInstance,
        remote_file_key: str,
        public_url: str,
        file_name: str,
        file_size_bytes: int = 0,
        mime_type: str = "application/octet-stream",
        entity_type: str = "general",
        entity_id: str = "global",
        uploaded_by: Any = None,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[StorageAsset, bool]:
        """
        Idempotently registers a manually-uploaded cloud file (e.g., personal Google Drive)
        into the StorageAsset registry without re-uploading bytes.
        Returns (asset, created).
        """
        existing = StorageAsset.objects.filter(
            instance=instance,
            remote_file_key=remote_file_key,
        ).first()

        ext = ""
        if "." in (file_name or ""):
            ext = file_name.rsplit(".", 1)[-1].lower()[:20]

        stored_url = "" if instance.is_path_based else public_url

        if existing:
            was_inactive = existing.status != "ACTIVE"
            with transaction.atomic():
                existing.public_url = stored_url
                existing.file_name = file_name[:255]
                existing.file_extension = ext
                existing.file_size_bytes = int(file_size_bytes or existing.file_size_bytes or 0)
                existing.mime_type = (mime_type or existing.mime_type or "application/octet-stream")[:120]
                existing.entity_type = entity_type
                existing.entity_id = entity_id
                if metadata:
                    merged_meta = dict(existing.metadata or {})
                    merged_meta.update(metadata)
                    existing.metadata = merged_meta
                existing.status = "ACTIVE"
                existing.save()

                if was_inactive:
                    StorageInstance.objects.filter(pk=instance.pk).update(
                        used_storage_bytes=F("used_storage_bytes") + existing.file_size_bytes,
                        files_count=F("files_count") + 1,
                    )
            return existing, False

        with transaction.atomic():
            asset = StorageAsset.objects.create(
                instance=instance,
                instance_prefix=instance.prefix,
                remote_file_key=remote_file_key,
                public_url=stored_url,
                file_name=file_name[:255],
                file_extension=ext,
                file_size_bytes=int(file_size_bytes or 0),
                mime_type=(mime_type or "application/octet-stream")[:120],
                metadata=metadata or {},
                entity_type=entity_type,
                entity_id=entity_id,
                uploaded_by=uploaded_by,
                status="ACTIVE",
            )
            StorageInstance.objects.filter(pk=instance.pk).update(
                used_storage_bytes=F("used_storage_bytes") + asset.file_size_bytes,
                files_count=F("files_count") + 1,
            )
        return asset, True

    @staticmethod
    def download_file_bytes(asset_or_id: StorageAsset | str) -> bytes:
        """Global binary read helper used for downloads, backups, and migrations."""
        asset = StorageService._resolve_asset(asset_or_id)
        if not asset.instance.mode.allow_reads:
            raise ValidationError(
                {"storage": [f"Reads are disabled on instance '{asset.instance.name}'."]}
            )
        adapter = get_adapter_for_instance(asset.instance)
        return adapter.download_bytes(asset)

    @staticmethod
    def test_instance_connection(instance: StorageInstance) -> tuple[bool, str]:
        """Tests live connectivity against the cloud provider and persists health status."""
        adapter = get_adapter_for_instance(instance)
        ok, message = adapter.test_connection(instance)
        instance.last_health_check_at = timezone.now()
        instance.last_health_status = "HEALTHY" if ok else "ERROR"
        instance.last_health_message = message
        instance.save(
            update_fields=["last_health_check_at", "last_health_status", "last_health_message", "updated_at"]
        )
        return ok, message

    @staticmethod
    def sync_external_files(
        instance_or_id: StorageInstance | str,
        prefix: str = "",
        entity_type: str = "general",
        entity_id: str = "manual",
        dry_run: bool = False,
        limit: int = 1000,
        executed_by: Any = None,
    ) -> dict[str, Any]:
        """
        Scans files manually uploaded directly inside the provider (Supabase, S3, R2, GDrive, Local)
        and registers any untracked objects idempotently into `StorageAsset`.
        """
        if isinstance(instance_or_id, StorageInstance):
            instance = instance_or_id
        else:
            instance = (
                StorageInstance.objects.select_related("provider", "mode")
                .filter(storageinstance_id=instance_or_id)
                .first()
            )
            if not instance:
                raise ValidationError({"instance": [f"Storage instance '{instance_or_id}' not found."]})

        if not instance.is_active or not instance.mode.is_active or not instance.mode.allow_reads:
            raise ValidationError(
                {"instance": [f"Instance '{instance.name}' is disabled or does not allow reads."]}
            )

        clean_prefix = (prefix or "").strip().lstrip("/")
        if ".." in clean_prefix.replace("\\", "/").split("/"):
            raise ValidationError({"prefix": ["Unsafe parent directory reference ('..') is not allowed."]})

        adapter = get_adapter_for_instance(instance)
        try:
            remote_items = adapter.list_files(instance, prefix=clean_prefix, limit=max(1, min(limit, 5000)))
        except StorageAdapterError as exc:
            raise ValidationError({"storage": [str(exc)]}) from exc

        existing_keys = set(
            StorageAsset.objects.filter(instance=instance, status="ACTIVE").values_list(
                "remote_file_key", flat=True
            )
        )

        added_count = 0
        skipped_count = 0
        registered_assets: list[dict[str, Any]] = []

        for item in remote_items:
            remote_key = item.get("remote_key") or ""
            if not remote_key:
                continue
            if remote_key in existing_keys:
                skipped_count += 1
                continue

            if dry_run:
                added_count += 1
                preview_url = (
                    instance.resolve_public_url(remote_key)
                    if instance.is_path_based
                    else (item.get("public_url") or "")
                )
                registered_assets.append(
                    {
                        "remote_file_key": remote_key,
                        "file_name": item.get("file_name"),
                        "file_size_bytes": item.get("size") or 0,
                        "public_url": preview_url,
                    }
                )
                continue

            asset, created = StorageService.register_external_asset(
                instance=instance,
                remote_file_key=remote_key,
                public_url=item.get("public_url") or "",
                file_name=item.get("file_name") or remote_key.rsplit("/", 1)[-1],
                file_size_bytes=item.get("size") or 0,
                mime_type=item.get("mime_type") or "application/octet-stream",
                entity_type=entity_type,
                entity_id=entity_id,
                uploaded_by=executed_by,
                metadata=item.get("metadata") or {},
            )
            if created:
                added_count += 1
                registered_assets.append(
                    {
                        "storageasset_id": asset.storageasset_id,
                        "remote_file_key": asset.remote_file_key,
                        "file_name": asset.file_name,
                        "file_size_bytes": asset.file_size_bytes,
                        "public_url": StorageService.resolve_asset_public_url(asset),
                    }
                )
            else:
                skipped_count += 1

        instance.refresh_from_db(fields=["used_storage_bytes", "files_count"])
        return {
            "instance_id": instance.storageinstance_id,
            "instance_name": instance.name,
            "instance_prefix": instance.prefix,
            "prefix": clean_prefix,
            "dry_run": dry_run,
            "scanned_count": len(remote_items),
            "added_count": added_count,
            "skipped_count": skipped_count,
            "assets": registered_assets[:200],
        }
