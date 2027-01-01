from django.urls import path

from system_settings.views import (
    DatabaseBackupDownloadView,
    DatabaseBackupLogListView,
    DatabaseBackupStatusView,
    DatabaseCloneTargetView,
    DatabaseOverviewView,
    DatabaseRestoreTargetView,
    DatabaseTestTargetView,
    GlobalSystemSettingView,
    ProjectVariablesView,
    PublicCacheRefreshView,
    SettingsAssetUploadView,
    SystemSettingItemCreateView,
    SystemSettingItemDeleteView,
    SystemSettingItemEditView,
    SystemSettingItemListView,
)

urlpatterns = [
    # Platform Settings (Singleton & Dynamic Items)
    path("config/", GlobalSystemSettingView.as_view(), name="system-settings-config"),
    path("project-variables/", ProjectVariablesView.as_view(), name="system-settings-project-variables"),
    path("assets/upload/", SettingsAssetUploadView.as_view(), name="system-settings-asset-upload"),
    path("public-cache/refresh/", PublicCacheRefreshView.as_view(), name="system-settings-public-cache-refresh"),
    path("items/", SystemSettingItemListView.as_view(), name="system-settings-item-list"),
    path("items/create/", SystemSettingItemCreateView.as_view(), name="system-settings-item-create"),
    path("items/<str:settingitem_id>/edit/", SystemSettingItemEditView.as_view(), name="system-settings-item-edit"),
    path("items/<str:settingitem_id>/delete/", SystemSettingItemDeleteView.as_view(), name="system-settings-item-delete"),

    # Database Overview, Export, Test & Async Target Restore/Clone
    path("database/overview/", DatabaseOverviewView.as_view(), name="system-settings-db-overview"),
    path("database/backup/download/", DatabaseBackupDownloadView.as_view(), name="system-settings-db-download"),
    path("database/test-target/", DatabaseTestTargetView.as_view(), name="system-settings-db-test-target"),
    path("database/backup/restore-target/", DatabaseRestoreTargetView.as_view(), name="system-settings-db-restore-target"),
    path("database/clone-target/", DatabaseCloneTargetView.as_view(), name="system-settings-db-clone-target"),
    path("database/backups/", DatabaseBackupLogListView.as_view(), name="system-settings-db-logs"),
    path("database/backups/<str:dbbackup_id>/status/", DatabaseBackupStatusView.as_view(), name="system-settings-db-job-status"),
]
