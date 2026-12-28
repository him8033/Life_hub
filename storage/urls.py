from django.urls import path

from storage.views import (
    GlobalStorageConfigView,
    StorageAssetDeleteView,
    StorageAssetDetailView,
    StorageAssetDownloadView,
    StorageAssetListView,
    StorageAssetUploadView,
    StorageBackupListView,
    StorageInstanceBackupDownloadView,
    StorageInstanceCreateView,
    StorageInstanceDeleteView,
    StorageInstanceDetailView,
    StorageInstanceEditView,
    StorageInstanceImpactView,
    StorageInstanceListView,
    StorageInstanceMigrateView,
    StorageInstanceReassignAssetsView,
    StorageInstanceRestoreView,
    StorageInstanceSyncView,
    StorageInstanceTestView,
    StorageModeCreateView,
    StorageModeListView,
    StorageProviderCreateView,
    StorageProviderEditView,
    StorageProviderListView,
)

urlpatterns = [
    # Providers & Modes (dynamic tables)
    path("providers/", StorageProviderListView.as_view(), name="storage-provider-list"),
    path("providers/create/", StorageProviderCreateView.as_view(), name="storage-provider-create"),
    path("providers/<str:storageprovider_id>/edit/", StorageProviderEditView.as_view(), name="storage-provider-edit"),
    path("modes/", StorageModeListView.as_view(), name="storage-mode-list"),
    path("modes/create/", StorageModeCreateView.as_view(), name="storage-mode-create"),

    # Storage Instances CRUD & Operations
    path("instances/", StorageInstanceListView.as_view(), name="storage-instance-list"),
    path("instances/create/", StorageInstanceCreateView.as_view(), name="storage-instance-create"),
    path("instances/<str:storageinstance_id>/", StorageInstanceDetailView.as_view(), name="storage-instance-detail"),
    path("instances/<str:storageinstance_id>/edit/", StorageInstanceEditView.as_view(), name="storage-instance-edit"),
    path("instances/<str:storageinstance_id>/impact/", StorageInstanceImpactView.as_view(), name="storage-instance-impact"),
    path("instances/<str:storageinstance_id>/delete/", StorageInstanceDeleteView.as_view(), name="storage-instance-delete"),
    path("instances/<str:storageinstance_id>/test/", StorageInstanceTestView.as_view(), name="storage-instance-test"),
    path("instances/<str:storageinstance_id>/backup/", StorageInstanceBackupDownloadView.as_view(), name="storage-instance-backup"),
    path("instances/<str:storageinstance_id>/restore/", StorageInstanceRestoreView.as_view(), name="storage-instance-restore"),
    path("instances/<str:storageinstance_id>/migrate/", StorageInstanceMigrateView.as_view(), name="storage-instance-migrate"),
    path("instances/<str:storageinstance_id>/reassign-assets/", StorageInstanceReassignAssetsView.as_view(), name="storage-instance-reassign-assets"),
    path("instances/<str:storageinstance_id>/sync/", StorageInstanceSyncView.as_view(), name="storage-instance-sync"),

    # Storage Assets Registry & Operations
    path("assets/", StorageAssetListView.as_view(), name="storage-asset-list"),
    path("assets/upload/", StorageAssetUploadView.as_view(), name="storage-asset-upload"),
    path("assets/<str:storageasset_id>/", StorageAssetDetailView.as_view(), name="storage-asset-detail"),
    path("assets/<str:storageasset_id>/download/", StorageAssetDownloadView.as_view(), name="storage-asset-download"),
    path("assets/<str:storageasset_id>/delete/", StorageAssetDeleteView.as_view(), name="storage-asset-delete"),

    # Global Security Config & Backup History
    path("config/", GlobalStorageConfigView.as_view(), name="storage-global-config"),
    path("backups/", StorageBackupListView.as_view(), name="storage-backup-list"),
]
