from django.contrib import admin
from storage.models import (
    GlobalStorageConfig,
    StorageAsset,
    StorageBackup,
    StorageInstance,
    StorageMode,
    StorageProvider,
)


@admin.register(StorageProvider)
class StorageProviderAdmin(admin.ModelAdmin):
    list_display = ("storageprovider_id", "name", "slug", "adapter_code", "is_active")
    search_fields = ("name", "slug", "adapter_code")
    list_filter = ("is_active", "adapter_code")


@admin.register(StorageMode)
class StorageModeAdmin(admin.ModelAdmin):
    list_display = ("storagemode_id", "name", "slug", "allow_uploads", "allow_reads", "is_active")
    list_filter = ("allow_uploads", "allow_reads", "is_active")


@admin.register(StorageInstance)
class StorageInstanceAdmin(admin.ModelAdmin):
    list_display = (
        "storageinstance_id",
        "name",
        "prefix",
        "provider",
        "mode",
        "priority",
        "files_count",
        "used_storage_bytes",
        "is_active",
    )
    list_filter = ("provider", "mode", "is_active", "last_health_status")
    search_fields = ("name", "prefix", "storageinstance_id")
    readonly_fields = ("storageinstance_id", "credentials_encrypted", "used_storage_bytes", "files_count")


@admin.register(StorageAsset)
class StorageAssetAdmin(admin.ModelAdmin):
    list_display = (
        "storageasset_id",
        "file_name",
        "instance_prefix",
        "entity_type",
        "entity_id",
        "file_size_bytes",
        "status",
        "created_at",
    )
    list_filter = ("status", "entity_type", "instance")
    search_fields = ("storageasset_id", "file_name", "remote_file_key", "entity_id", "sha256_hash")
    readonly_fields = ("storageasset_id", "sha256_hash")


@admin.register(GlobalStorageConfig)
class GlobalStorageConfigAdmin(admin.ModelAdmin):
    list_display = (
        "globalconfig_id",
        "enforce_magic_bytes",
        "reject_double_extensions",
        "max_global_file_size_mb",
        "updated_at",
    )


@admin.register(StorageBackup)
class StorageBackupAdmin(admin.ModelAdmin):
    list_display = (
        "storagebackup_id",
        "instance",
        "backup_type",
        "backup_file_name",
        "total_files",
        "status",
        "created_at",
    )
    list_filter = ("backup_type", "status")
    search_fields = ("storagebackup_id", "backup_file_name")
