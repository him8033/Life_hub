"""
Backup, local ZIP restore/manual upload, and cross-instance migration engine.
"""

import hashlib
import io
import json
import os
import zipfile
from typing import Any

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from life_hub.utils import generate_ulid_with_prefix
from storage.models import StorageAsset, StorageBackup, StorageInstance
from storage.services.security_validator import validate_file_safety
from storage.services.storage_router import get_adapter_for_instance, instance_supports_file
from storage.services.storage_service import StorageService


class StorageBackupService:
    """Handles full instance ZIP exports, restores, and instance-to-instance migrations."""

    @staticmethod
    def create_backup_zip_bytes(
        instance: StorageInstance,
        created_by: Any = None,
    ) -> tuple[bytes, str, StorageBackup]:
        """
        Downloads all ACTIVE assets in the given instance, packages them with manifest.json
        into a ZIP archive in memory, records a StorageBackup audit entry, and returns
        (zip_bytes, file_name, backup_record).
        """
        assets = list(instance.assets.filter(status="ACTIVE").order_by("created_at"))
        adapter = get_adapter_for_instance(instance)

        timestamp = timezone.now().strftime("%Y%m%d_%H%M%S")
        backup_filename = f"backup_{instance.prefix}_{timestamp}.zip"

        buffer = io.BytesIO()
        manifest_assets: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        total_bytes = 0

        with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for asset in assets:
                archive_rel = f"files/{asset.storageasset_id}_{asset.file_name}"
                try:
                    raw_bytes = adapter.download_bytes(asset)
                    zf.writestr(archive_rel, raw_bytes)
                    total_bytes += len(raw_bytes)
                    manifest_assets.append(
                        {
                            "storageasset_id": asset.storageasset_id,
                            "file_name": asset.file_name,
                            "file_extension": asset.file_extension,
                            "mime_type": asset.mime_type,
                            "file_size_bytes": len(raw_bytes),
                            "sha256_hash": asset.sha256_hash or hashlib.sha256(raw_bytes).hexdigest(),
                            "remote_file_key": asset.remote_file_key,
                            "entity_type": asset.entity_type,
                            "entity_id": asset.entity_id,
                            "archive_path": archive_rel,
                            "metadata": asset.metadata or {},
                        }
                    )
                except Exception as exc:
                    errors.append(
                        {
                            "storageasset_id": asset.storageasset_id,
                            "file_name": asset.file_name,
                            "error": str(exc),
                        }
                    )

            manifest = {
                "schema_version": "1.0",
                "instance_id": instance.storageinstance_id,
                "instance_name": instance.name,
                "instance_prefix": instance.prefix,
                "provider_slug": instance.provider.slug,
                "created_at": timezone.now().isoformat(),
                "total_files": len(manifest_assets),
                "total_size_bytes": total_bytes,
                "errors": errors,
                "assets": manifest_assets,
            }
            zf.writestr("manifest.json", json.dumps(manifest, indent=2))

        zip_bytes = buffer.getvalue()
        zip_checksum = hashlib.sha256(zip_bytes).hexdigest()

        backup_record = StorageBackup.objects.create(
            instance=instance,
            backup_type="EXPORT",
            backup_file_name=backup_filename,
            total_files=len(manifest_assets),
            total_size_bytes=len(zip_bytes),
            checksum_sha256=zip_checksum,
            status="COMPLETED" if not errors or manifest_assets else "FAILED",
            details={"errors": errors, "uncompressed_bytes": total_bytes},
            error_message="; ".join(e["error"] for e in errors) if errors else None,
            created_by=created_by,
        )

        return zip_bytes, backup_filename, backup_record

    @staticmethod
    def restore_from_zip(
        zip_file_obj: Any,
        target_instance: StorageInstance,
        uploaded_by: Any = None,
        default_entity_type: str = "restored",
        default_entity_id: str = "manual",
    ) -> dict[str, Any]:
        """
        Restores files from a downloaded backup ZIP (with manifest.json) OR ingests
        a manual ZIP bundle of files directly onto `target_instance`.
        Every file passes security validation before upload.
        """
        if not target_instance.is_active or not target_instance.mode.allow_uploads:
            raise ValidationError(
                {
                    "target_instance_id": [
                        f"Target instance '{target_instance.name}' does not allow uploads "
                        f"({target_instance.mode.name})."
                    ]
                }
            )

        if hasattr(zip_file_obj, "seek"):
            zip_file_obj.seek(0)
        zip_raw = zip_file_obj.read()
        zip_checksum = hashlib.sha256(zip_raw).hexdigest()

        try:
            zf = zipfile.ZipFile(io.BytesIO(zip_raw), "r")
        except zipfile.BadZipFile as exc:
            raise ValidationError({"file": ["Invalid ZIP archive uploaded for restore."]}) from exc

        restored_assets: list[dict[str, str]] = []
        failed_entries: list[dict[str, str]] = []
        total_restored_bytes = 0

        with zf:
            names = zf.namelist()
            manifest_map: dict[str, dict[str, Any]] = {}
            if "manifest.json" in names:
                try:
                    manifest_data = json.loads(zf.read("manifest.json").decode("utf-8"))
                    for item in manifest_data.get("assets", []):
                        arch_path = item.get("archive_path")
                        if arch_path:
                            manifest_map[arch_path] = item
                except Exception:
                    manifest_map = {}

            file_entries = [
                n for n in names
                if not n.endswith("/") and n != "manifest.json" and not os.path.basename(n).startswith(".")
            ]
            if not file_entries:
                raise ValidationError({"file": ["The uploaded ZIP archive contains no files to restore."]})

            for entry in file_entries:
                meta = manifest_map.get(entry, {})
                file_name = meta.get("file_name") or os.path.basename(entry)
                entity_type = meta.get("entity_type") or default_entity_type
                entity_id = meta.get("entity_id") or default_entity_id
                expected_sha = meta.get("sha256_hash")
                mime_hint = meta.get("mime_type") or "application/octet-stream"

                try:
                    content = zf.read(entry)
                    actual_sha = hashlib.sha256(content).hexdigest()
                    if expected_sha and actual_sha != expected_sha:
                        raise ValueError("Checksum mismatch against manifest.json (file may be corrupted).")

                    uploaded = SimpleUploadedFile(file_name, content, content_type=mime_hint)
                    asset = StorageService.upload_file(
                        uploaded,
                        entity_type=entity_type,
                        entity_id=entity_id,
                        uploaded_by=uploaded_by,
                        instance_id=target_instance.storageinstance_id,
                    )
                    total_restored_bytes += asset.file_size_bytes
                    restored_assets.append(
                        {
                            "storageasset_id": asset.storageasset_id,
                            "file_name": asset.file_name,
                            "public_url": StorageService.resolve_asset_public_url(asset),
                        }
                    )
                except Exception as exc:
                    failed_entries.append({"file_name": file_name, "error": str(exc)})

        backup_record = StorageBackup.objects.create(
            instance=target_instance,
            backup_type="RESTORE",
            backup_file_name=getattr(zip_file_obj, "name", "manual_restore.zip"),
            total_files=len(restored_assets),
            total_size_bytes=total_restored_bytes,
            checksum_sha256=zip_checksum,
            status="COMPLETED" if restored_assets else "FAILED",
            details={"restored": restored_assets, "failed": failed_entries},
            error_message="; ".join(f["error"] for f in failed_entries) if failed_entries else None,
            created_by=uploaded_by,
        )

        return {
            "backup_id": backup_record.storagebackup_id,
            "restored_count": len(restored_assets),
            "failed_count": len(failed_entries),
            "restored_assets": restored_assets,
            "failed": failed_entries,
        }

    @staticmethod
    def migrate_instance_assets(
        source_instance: StorageInstance,
        target_instance: StorageInstance,
        asset_ids: list[str] | None = None,
        delete_source: bool = True,
        executed_by: Any = None,
    ) -> dict[str, Any]:
        """
        Migrates active assets from `source_instance` to `target_instance`.
        Updates StorageAsset pointers, prefixes, URLs, and instance byte counters atomically per asset.
        """
        if source_instance.pk == target_instance.pk:
            raise ValidationError({"target_instance_id": ["Source and target instances must be different."]})

        if not target_instance.is_active or not target_instance.mode.allow_uploads:
            raise ValidationError(
                {
                    "target_instance_id": [
                        f"Target instance '{target_instance.name}' is not writable ({target_instance.mode.name})."
                    ]
                }
            )

        qs = source_instance.assets.filter(status="ACTIVE")
        if asset_ids:
            qs = qs.filter(storageasset_id__in=asset_ids)

        assets = list(qs.order_by("created_at"))
        if not assets:
            raise ValidationError({"assets": ["No active assets found on the source instance to migrate."]})

        src_adapter = get_adapter_for_instance(source_instance)
        dst_adapter = get_adapter_for_instance(target_instance)

        migrated: list[dict[str, str]] = []
        failed: list[dict[str, str]] = []
        migrated_bytes = 0

        for asset in assets:
            try:
                asset.status = "MIGRATING"
                asset.save(update_fields=["status", "updated_at"])

                raw_bytes = src_adapter.download_bytes(asset)
                uploaded = SimpleUploadedFile(
                    asset.file_name,
                    raw_bytes,
                    content_type=asset.mime_type,
                )
                file_info = validate_file_safety(uploaded, instance=target_instance)
                ok, reason = instance_supports_file(
                    target_instance, file_info, entity_type=asset.entity_type
                )
                if not ok:
                    raise ValueError(reason)

                old_prefix = f"{source_instance.prefix}/"
                if asset.remote_file_key.startswith(old_prefix):
                    new_remote_path = f"{target_instance.prefix}/{asset.remote_file_key[len(old_prefix):]}"
                else:
                    new_remote_path = asset.remote_file_key
                uploaded.seek(0)
                upload_result = dst_adapter.upload(
                    uploaded,
                    target_instance,
                    new_remote_path,
                    content_type=file_info.mime_type,
                )

                old_asset_snapshot = StorageAsset(
                    storageasset_id=asset.storageasset_id,
                    instance=source_instance,
                    remote_file_key=asset.remote_file_key,
                    public_url=asset.public_url,
                    metadata=asset.metadata,
                )

                with transaction.atomic():
                    old_size = asset.file_size_bytes
                    new_size = upload_result.file_size_bytes or old_size

                    asset.instance = target_instance
                    asset.instance_prefix = target_instance.prefix
                    asset.remote_file_key = upload_result.remote_key
                    asset.public_url = "" if target_instance.is_path_based else upload_result.public_url
                    asset.file_size_bytes = new_size
                    asset.sha256_hash = file_info.sha256_hash
                    asset.metadata = upload_result.metadata or asset.metadata
                    asset.status = "ACTIVE"
                    asset.save()

                    StorageInstance.objects.filter(pk=source_instance.pk).update(
                        used_storage_bytes=max(0, source_instance.used_storage_bytes - old_size),
                        files_count=max(0, source_instance.files_count - 1),
                    )
                    source_instance.refresh_from_db(fields=["used_storage_bytes", "files_count"])

                    StorageInstance.objects.filter(pk=target_instance.pk).update(
                        used_storage_bytes=F("used_storage_bytes") + new_size,
                        files_count=F("files_count") + 1,
                    )
                    target_instance.refresh_from_db(fields=["used_storage_bytes", "files_count"])

                if delete_source:
                    try:
                        src_adapter.delete(old_asset_snapshot)
                    except Exception:
                        pass

                migrated_bytes += new_size
                migrated.append(
                    {
                        "storageasset_id": asset.storageasset_id,
                        "file_name": asset.file_name,
                        "new_url": StorageService.resolve_asset_public_url(asset) or upload_result.public_url,
                    }
                )
            except Exception as exc:
                asset.status = "ACTIVE"
                asset.save(update_fields=["status", "updated_at"])
                failed.append(
                    {
                        "storageasset_id": asset.storageasset_id,
                        "file_name": asset.file_name,
                        "error": str(exc),
                    }
                )

        backup_record = StorageBackup.objects.create(
            instance=source_instance,
            backup_type="MIGRATION",
            backup_file_name=f"migrate_{source_instance.prefix}_to_{target_instance.prefix}",
            total_files=len(migrated),
            total_size_bytes=migrated_bytes,
            status="COMPLETED" if migrated else "FAILED",
            details={
                "target_instance_id": target_instance.storageinstance_id,
                "migrated": migrated,
                "failed": failed,
            },
            error_message="; ".join(f["error"] for f in failed) if failed else None,
            created_by=executed_by,
        )

        return {
            "backup_id": backup_record.storagebackup_id,
            "migrated_count": len(migrated),
            "failed_count": len(failed),
            "migrated": migrated,
            "failed": failed,
        }

    @staticmethod
    def reassign_instance_assets(
        source_instance: StorageInstance,
        target_instance: StorageInstance,
        asset_ids: list[str] | None = None,
        executed_by: Any = None,
    ) -> dict[str, Any]:
        """
        Re-points active StorageAsset records from `source_instance` to `target_instance` in DB
        with ZERO remote file downloads/uploads or re-syncing.
        Intended when the exact same folder hierarchy has been placed on a new bucket/account.
        """
        if source_instance.pk == target_instance.pk:
            raise ValidationError({"target_instance_id": ["Source and target instances must be different."]})

        if not source_instance.is_path_based or not target_instance.is_path_based:
            raise ValidationError(
                {
                    "target_instance_id": [
                        "Zero-sync reassignment requires both instances to use folder-path storage "
                        "(Supabase, S3, R2, B2, Local, or Cloudinary). Use 'Migrate Files' for Google Drive or Vimeo."
                    ]
                }
            )

        if not target_instance.is_active or not target_instance.mode.is_active or not target_instance.mode.allow_reads:
            raise ValidationError(
                {
                    "target_instance_id": [
                        f"Target instance '{target_instance.name}' must be active and allow reads."
                    ]
                }
            )

        with transaction.atomic():
            qs = StorageAsset.objects.select_for_update().filter(
                instance=source_instance,
                status="ACTIVE",
            )
            if asset_ids:
                qs = qs.filter(storageasset_id__in=asset_ids)

            assets = list(qs)
            if not assets:
                raise ValidationError({"assets": ["No active assets found on the source instance to reassign."]})

            existing_target_keys = set(
                StorageAsset.objects.filter(
                    instance=target_instance,
                    remote_file_key__in=[a.remote_file_key for a in assets],
                ).values_list("remote_file_key", flat=True)
            )

            movable = [a for a in assets if a.remote_file_key not in existing_target_keys]
            skipped_count = len(assets) - len(movable)
            if not movable:
                raise ValidationError(
                    {
                        "assets": [
                            f"All {skipped_count} selected asset path(s) already exist on '{target_instance.name}'."
                        ]
                    }
                )

            movable_pks = [a.pk for a in movable]
            reassigned_bytes = sum(int(a.file_size_bytes or 0) for a in movable)
            reassigned_count = len(movable)

            StorageAsset.objects.filter(pk__in=movable_pks).update(
                instance=target_instance,
                instance_prefix=target_instance.prefix,
                public_url="",
            )

            src_locked = StorageInstance.objects.select_for_update().get(pk=source_instance.pk)
            dst_locked = StorageInstance.objects.select_for_update().get(pk=target_instance.pk)

            src_locked.used_storage_bytes = max(0, src_locked.used_storage_bytes - reassigned_bytes)
            src_locked.files_count = max(0, src_locked.files_count - reassigned_count)
            src_locked.save(update_fields=["used_storage_bytes", "files_count", "updated_at"])

            dst_locked.used_storage_bytes += reassigned_bytes
            dst_locked.files_count += reassigned_count
            dst_locked.save(update_fields=["used_storage_bytes", "files_count", "updated_at"])

            backup_record = StorageBackup.objects.create(
                instance=source_instance,
                backup_type="MIGRATION",
                backup_file_name=f"reassign_{source_instance.prefix}_to_{target_instance.prefix}",
                total_files=reassigned_count,
                total_size_bytes=reassigned_bytes,
                status="COMPLETED",
                details={
                    "operation": "zero_sync_reassign",
                    "target_instance_id": target_instance.storageinstance_id,
                    "target_prefix": target_instance.prefix,
                    "reassigned_count": reassigned_count,
                    "skipped_conflicts": skipped_count,
                },
                created_by=executed_by,
            )

        return {
            "backup_id": backup_record.storagebackup_id,
            "reassigned_count": reassigned_count,
            "skipped_conflicts": skipped_count,
            "reassigned_bytes": reassigned_bytes,
            "target_instance_id": target_instance.storageinstance_id,
            "target_prefix": target_instance.prefix,
        }
