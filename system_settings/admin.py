from django.contrib import admin

from system_settings.models import DatabaseBackupLog, GlobalSystemSetting, SystemSettingItem


@admin.register(GlobalSystemSetting)
class GlobalSystemSettingAdmin(admin.ModelAdmin):
    list_display = ("systemsetting_id", "site_name", "common_bucket_path", "maintenance_mode", "backup_filename_prefix", "updated_at")
    readonly_fields = ("systemsetting_id", "created_at", "updated_at")


@admin.register(SystemSettingItem)
class SystemSettingItemAdmin(admin.ModelAdmin):
    list_display = ("settingitem_id", "key", "group", "value_type", "is_secret", "is_active", "updated_at")
    list_filter = ("group", "value_type", "is_secret", "is_active")
    search_fields = ("key", "label", "description")
    readonly_fields = ("settingitem_id", "created_at", "updated_at")


@admin.register(DatabaseBackupLog)
class DatabaseBackupLogAdmin(admin.ModelAdmin):
    list_display = ("dbbackup_id", "operation_type", "file_name", "total_tables", "total_rows", "status", "created_at")
    list_filter = ("operation_type", "backup_format", "status")
    search_fields = ("dbbackup_id", "file_name", "source_db_display", "target_db_display")
    readonly_fields = ("dbbackup_id", "created_at", "updated_at")
