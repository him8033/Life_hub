from django.db import transaction
from django.db.models import Count, Q, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from account.pagination import UserAdminPagination
from life_hub.renderers import UserRenderer
from storage.models import (
    GlobalStorageConfig,
    StorageAsset,
    StorageBackup,
    StorageInstance,
    StorageMode,
    StorageProvider,
)
from storage.serializers import (
    GlobalStorageConfigSerializer,
    StorageAssetSerializer,
    StorageBackupSerializer,
    StorageInstanceCreateSerializer,
    StorageInstanceDetailSerializer,
    StorageInstanceEditSerializer,
    StorageInstanceListSerializer,
    StorageModeSerializer,
    StorageProviderSerializer,
)
from storage.services import StorageBackupService, StorageService


def check_permission(user, permission_slug: str):
    """
    Verify user permission using RBAC PermissionService.
    Superusers and users with explicit permission or admin role bypass/pass cleanly.
    """
    if getattr(user, "is_superuser", False):
        return None

    from account.services.permission_service import PermissionService

    if PermissionService.user_has_permission(user, permission_slug):
        return None

    try:
        module, action = permission_slug.split(".", 1)
        if PermissionService.check_module_permission(user, module, action):
            return None
    except Exception:
        pass

    return Response(
        {"non_field_errors": ["You do not have permission to perform this action."]},
        status=status.HTTP_403_FORBIDDEN,
    )


def _instance_impact_data(instance: StorageInstance) -> dict:
    active_qs = instance.assets.filter(status="ACTIVE")
    breakdown = list(
        active_qs.values("entity_type")
        .annotate(count=Count("id"), total_bytes=Sum("file_size_bytes"))
        .order_by("-count")
    )
    active_count = sum(item["count"] for item in breakdown)
    total_count = instance.assets.count()
    return {
        "storageinstance_id": instance.storageinstance_id,
        "name": instance.name,
        "prefix": instance.prefix,
        "active_assets_count": active_count,
        "total_assets_count": total_count,
        "used_storage_bytes": instance.used_storage_bytes,
        "affected_by_entity": breakdown,
    }


# ============================================================
# STORAGE PROVIDERS & MODES (DYNAMIC LOOKUP TABLES)
# ============================================================


class StorageProviderListView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        perm_error = check_permission(request.user, "storageprovider.list")
        if perm_error:
            return perm_error

        providers = StorageProvider.objects.all()
        is_active = request.query_params.get("is_active")
        if is_active is not None and str(is_active).strip():
            val = str(is_active).strip().lower()
            if val in ("true", "1"):
                providers = providers.filter(is_active=True)
            elif val in ("false", "0"):
                providers = providers.filter(is_active=False)

        search = request.query_params.get("search", "").strip()
        if search:
            providers = providers.filter(
                Q(name__icontains=search) | Q(slug__icontains=search) | Q(adapter_code__icontains=search)
            )

        serializer = StorageProviderSerializer(providers, many=True)
        return Response(
            {"message": "Storage providers retrieved successfully.", "data": serializer.data},
            status=status.HTTP_200_OK,
        )


class StorageProviderCreateView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def post(self, request):
        perm_error = check_permission(request.user, "storageprovider.create")
        if perm_error:
            return perm_error

        serializer = StorageProviderSerializer(data=request.data)
        if not serializer.is_valid():
            return Response({"errors": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)

        provider = serializer.save()
        return Response(
            {"message": "Storage provider created successfully.", "data": StorageProviderSerializer(provider).data},
            status=status.HTTP_201_CREATED,
        )


class StorageProviderEditView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def put(self, request, storageprovider_id):
        perm_error = check_permission(request.user, "storageprovider.edit")
        if perm_error:
            return perm_error

        provider = get_object_or_404(StorageProvider, storageprovider_id=storageprovider_id)
        serializer = StorageProviderSerializer(provider, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response({"errors": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)

        updated = serializer.save()
        return Response(
            {"message": "Storage provider updated successfully.", "data": StorageProviderSerializer(updated).data},
            status=status.HTTP_200_OK,
        )


class StorageModeListView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        perm_error = check_permission(request.user, "storagemode.list")
        if perm_error:
            return perm_error

        modes = StorageMode.objects.all()
        is_active = request.query_params.get("is_active")
        if is_active is not None and str(is_active).strip():
            val = str(is_active).strip().lower()
            if val in ("true", "1"):
                modes = modes.filter(is_active=True)
            elif val in ("false", "0"):
                modes = modes.filter(is_active=False)

        serializer = StorageModeSerializer(modes, many=True)
        return Response(
            {"message": "Storage modes retrieved successfully.", "data": serializer.data},
            status=status.HTTP_200_OK,
        )


class StorageModeCreateView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def post(self, request):
        perm_error = check_permission(request.user, "storagemode.create")
        if perm_error:
            return perm_error

        serializer = StorageModeSerializer(data=request.data)
        if not serializer.is_valid():
            return Response({"errors": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)

        mode = serializer.save()
        return Response(
            {"message": "Storage mode created successfully.", "data": StorageModeSerializer(mode).data},
            status=status.HTTP_201_CREATED,
        )


# ============================================================
# STORAGE INSTANCES CRUD + HEALTH + IMPACT
# ============================================================


class StorageInstanceListView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]
    pagination_class = UserAdminPagination

    def get(self, request):
        perm_error = check_permission(request.user, "storageinstance.list")
        if perm_error:
            return perm_error

        instances = StorageInstance.objects.select_related("provider", "mode").all()

        search = request.query_params.get("search", "").strip()
        if search:
            instances = instances.filter(
                Q(name__icontains=search)
                | Q(prefix__icontains=search)
                | Q(storageinstance_id__icontains=search)
                | Q(provider__name__icontains=search)
            )

        provider_param = request.query_params.get("provider", "").strip()
        if provider_param:
            instances = instances.filter(
                Q(provider__storageprovider_id=provider_param) | Q(provider__slug=provider_param)
            )

        mode_param = request.query_params.get("mode", "").strip()
        if mode_param:
            instances = instances.filter(
                Q(mode__storagemode_id=mode_param) | Q(mode__slug=mode_param)
            )

        is_active = request.query_params.get("is_active")
        if is_active is not None and str(is_active).strip():
            val = str(is_active).strip().lower()
            if val in ("true", "1"):
                instances = instances.filter(is_active=True)
            elif val in ("false", "0"):
                instances = instances.filter(is_active=False)

        ordering = request.query_params.get("ordering", "priority")
        allowed_orderings = {
            "priority",
            "-priority",
            "name",
            "-name",
            "used_storage_bytes",
            "-used_storage_bytes",
            "files_count",
            "-files_count",
            "created_at",
            "-created_at",
        }
        if ordering in allowed_orderings:
            instances = instances.order_by(ordering, "name")

        # Global aggregate summary
        agg = StorageInstance.objects.aggregate(
            total_used_bytes=Sum("used_storage_bytes"),
            total_capacity_bytes=Sum("max_storage_bytes"),
            total_files=Sum("files_count"),
        )
        summary = {
            "total_instances": StorageInstance.objects.count(),
            "active_instances": StorageInstance.objects.filter(is_active=True, mode__allow_uploads=True).count(),
            "read_only_instances": StorageInstance.objects.filter(is_active=True, mode__allow_uploads=False, mode__allow_reads=True).count(),
            "total_files": agg["total_files"] or 0,
            "total_used_bytes": agg["total_used_bytes"] or 0,
            "total_capacity_bytes": agg["total_capacity_bytes"] or 0,
        }

        paginator = self.pagination_class()
        page = paginator.paginate_queryset(instances, request)
        if page is not None:
            serializer = StorageInstanceListSerializer(page, many=True)
            resp = paginator.get_paginated_response(serializer.data)
            resp.data["summary"] = summary
            return resp

        serializer = StorageInstanceListSerializer(instances, many=True)
        return Response(
            {
                "message": "Storage instances retrieved successfully.",
                "data": {"results": serializer.data, "summary": summary},
            },
            status=status.HTTP_200_OK,
        )


class StorageInstanceCreateView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def post(self, request):
        perm_error = check_permission(request.user, "storageinstance.create")
        if perm_error:
            return perm_error

        serializer = StorageInstanceCreateSerializer(data=request.data)
        if not serializer.is_valid():
            return Response({"errors": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)

        instance = serializer.save()
        return Response(
            {
                "message": "Storage instance created and credentials encrypted successfully.",
                "data": StorageInstanceDetailSerializer(instance).data,
            },
            status=status.HTTP_201_CREATED,
        )


class StorageInstanceDetailView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def get(self, request, storageinstance_id):
        perm_error = check_permission(request.user, "storageinstance.view")
        if perm_error:
            return perm_error

        instance = get_object_or_404(
            StorageInstance.objects.select_related("provider", "mode"),
            storageinstance_id=storageinstance_id,
        )
        data = StorageInstanceDetailSerializer(instance).data
        data["impact"] = _instance_impact_data(instance)
        return Response(
            {"message": "Storage instance retrieved successfully.", "data": data},
            status=status.HTTP_200_OK,
        )


class StorageInstanceEditView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def put(self, request, storageinstance_id):
        perm_error = check_permission(request.user, "storageinstance.edit")
        if perm_error:
            return perm_error

        instance = get_object_or_404(
            StorageInstance.objects.select_related("provider", "mode"),
            storageinstance_id=storageinstance_id,
        )
        serializer = StorageInstanceEditSerializer(instance, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response({"errors": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)

        updated = serializer.save()
        return Response(
            {
                "message": "Storage instance updated successfully.",
                "data": StorageInstanceDetailSerializer(updated).data,
            },
            status=status.HTTP_200_OK,
        )


class StorageInstanceImpactView(APIView):
    """Returns affected file count and entity breakdown before deleting/disabling an instance."""

    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def get(self, request, storageinstance_id):
        perm_error = check_permission(request.user, "storageinstance.view")
        if perm_error:
            return perm_error

        instance = get_object_or_404(StorageInstance, storageinstance_id=storageinstance_id)
        data = _instance_impact_data(instance)
        return Response(
            {"message": "Instance impact report generated.", "data": data},
            status=status.HTTP_200_OK,
        )


class StorageInstanceDeleteView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def delete(self, request, storageinstance_id):
        perm_error = check_permission(request.user, "storageinstance.delete")
        if perm_error:
            return perm_error

        instance = get_object_or_404(StorageInstance, storageinstance_id=storageinstance_id)
        force = str(request.query_params.get("force", "false")).strip().lower() in ("true", "1", "yes")

        active_count = instance.assets.filter(status="ACTIVE").count()
        if active_count > 0 and not force:
            return Response(
                {
                    "message": (
                        f"Cannot delete '{instance.name}' ({instance.prefix}) because {active_count} active file(s) "
                        f"depend on it. Migrate files to another instance first, switch to Read Only mode, or confirm force delete."
                    ),
                    "non_field_errors": [
                        f"{active_count} active file(s) would become inaccessible. Please migrate files first or force delete."
                    ],
                },
                status=status.HTTP_409_CONFLICT,
            )

        with transaction.atomic():
            if instance.assets.exists():
                instance.assets.all().delete()
            name = instance.name
            instance.delete()

        return Response(
            {"message": f"Storage instance '{name}' deleted successfully."},
            status=status.HTTP_200_OK,
        )


class StorageInstanceTestView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def post(self, request, storageinstance_id):
        perm_error = check_permission(request.user, "storageinstance.edit")
        if perm_error:
            return perm_error

        instance = get_object_or_404(
            StorageInstance.objects.select_related("provider", "mode"),
            storageinstance_id=storageinstance_id,
        )
        ok, message = StorageService.test_instance_connection(instance)
        return Response(
            {
                "message": message,
                "data": {
                    "healthy": ok,
                    "last_health_status": instance.last_health_status,
                    "last_health_check_at": instance.last_health_check_at,
                    "last_health_message": instance.last_health_message,
                },
            },
            status=status.HTTP_200_OK if ok else status.HTTP_400_BAD_REQUEST,
        )


# ============================================================
# BACKUP EXPORT / RESTORE / MIGRATION VIEWS
# ============================================================


class StorageInstanceBackupDownloadView(APIView):
    """
    Exports all active assets on an instance along with manifest.json as a downloadable ZIP.
    Uses raw HttpResponse for binary streaming rather than UserRenderer.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request, storageinstance_id):
        perm_error = check_permission(request.user, "storagebackup.create")
        if perm_error:
            return perm_error

        instance = get_object_or_404(
            StorageInstance.objects.select_related("provider", "mode"),
            storageinstance_id=storageinstance_id,
        )
        zip_bytes, filename, _ = StorageBackupService.create_backup_zip_bytes(
            instance=instance,
            created_by=request.user,
        )
        response = HttpResponse(zip_bytes, content_type="application/zip")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["Content-Length"] = len(zip_bytes)
        response["X-Backup-Filename"] = filename
        return response


class StorageInstanceRestoreView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request, storageinstance_id):
        perm_error = check_permission(request.user, "storagebackup.create")
        if perm_error:
            return perm_error

        instance = get_object_or_404(
            StorageInstance.objects.select_related("provider", "mode"),
            storageinstance_id=storageinstance_id,
        )
        zip_file = request.FILES.get("file")
        if not zip_file:
            return Response(
                {"errors": {"file": ["Please upload a backup .zip file."]}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        entity_type = request.data.get("entity_type", "restored")
        entity_id = request.data.get("entity_id", "manual")
        result = StorageBackupService.restore_from_zip(
            zip_file_obj=zip_file,
            target_instance=instance,
            uploaded_by=request.user,
            default_entity_type=entity_type,
            default_entity_id=entity_id,
        )
        return Response(
            {
                "message": f"Restored {result['restored_count']} file(s) onto '{instance.name}'.",
                "data": result,
            },
            status=status.HTTP_200_OK,
        )


class StorageInstanceMigrateView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def post(self, request, storageinstance_id):
        perm_error = check_permission(request.user, "storagebackup.create")
        if perm_error:
            return perm_error

        source = get_object_or_404(
            StorageInstance.objects.select_related("provider", "mode"),
            storageinstance_id=storageinstance_id,
        )
        target_id = request.data.get("target_instance_id")
        if not target_id:
            return Response(
                {"errors": {"target_instance_id": ["Target storage instance is required."]}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        target = get_object_or_404(
            StorageInstance.objects.select_related("provider", "mode"),
            storageinstance_id=target_id,
        )
        asset_ids = request.data.get("asset_ids")
        delete_source = bool(request.data.get("delete_source", True))

        result = StorageBackupService.migrate_instance_assets(
            source_instance=source,
            target_instance=target,
            asset_ids=asset_ids,
            delete_source=delete_source,
            executed_by=request.user,
        )
        return Response(
            {
                "message": f"Migrated {result['migrated_count']} asset(s) to '{target.name}'.",
                "data": result,
            },
            status=status.HTTP_200_OK,
        )


class StorageInstanceReassignAssetsView(APIView):
    """
    Re-points active StorageAsset records to another path-based StorageInstance in DB
    with ZERO remote file transfer or re-syncing (for identical folder hierarchies).
    """

    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def post(self, request, storageinstance_id):
        perm_error = check_permission(request.user, "storageinstance.edit")
        if perm_error:
            return perm_error

        source = get_object_or_404(
            StorageInstance.objects.select_related("provider", "mode"),
            storageinstance_id=storageinstance_id,
        )
        target_id = (request.data.get("target_instance_id") or "").strip()
        if not target_id:
            return Response(
                {"errors": {"target_instance_id": ["Target storage instance is required."]}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        target = get_object_or_404(
            StorageInstance.objects.select_related("provider", "mode"),
            storageinstance_id=target_id,
        )
        asset_ids = request.data.get("asset_ids")

        result = StorageBackupService.reassign_instance_assets(
            source_instance=source,
            target_instance=target,
            asset_ids=asset_ids,
            executed_by=request.user,
        )
        return Response(
            {
                "message": (
                    f"Reassigned {result['reassigned_count']} asset(s) from '{source.name}' "
                    f"to '{target.name}' without file transfer."
                ),
                "data": result,
            },
            status=status.HTTP_200_OK,
        )


class StorageInstanceSyncView(APIView):
    """
    Scans files/folders manually uploaded directly to a bucket or folder
    (Supabase, S3, R2, Google Drive, Local Disk) and registers missing assets into `StorageAsset`.
    """

    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def post(self, request, storageinstance_id):
        perm_error = check_permission(request.user, "storageinstance.edit")
        if perm_error:
            return perm_error

        instance = get_object_or_404(
            StorageInstance.objects.select_related("provider", "mode"),
            storageinstance_id=storageinstance_id,
        )
        prefix = (request.data.get("prefix") or "").strip()
        entity_type = (request.data.get("entity_type") or "general").strip() or "general"
        entity_id = (request.data.get("entity_id") or "manual").strip() or "manual"
        dry_run = bool(request.data.get("dry_run", False))
        raw_limit = request.data.get("limit")
        limit = int(raw_limit) if raw_limit not in (None, "", 0, "0") else 1000

        result = StorageService.sync_external_files(
            instance_or_id=instance,
            prefix=prefix,
            entity_type=entity_type,
            entity_id=entity_id,
            dry_run=dry_run,
            limit=limit,
            executed_by=request.user,
        )
        label = "Dry-run scan complete" if dry_run else "Bucket sync complete"
        return Response(
            {
                "message": (
                    f"{label}: {result['added_count']} new file(s) registered from '{instance.name}' "
                    f"({result['skipped_count']} already tracked)."
                ),
                "data": result,
            },
            status=status.HTTP_200_OK,
        )


# ============================================================
# STORAGE ASSETS REGISTRY & MANUAL UPLOAD
# ============================================================


class StorageAssetListView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]
    pagination_class = UserAdminPagination

    def get(self, request):
        perm_error = check_permission(request.user, "storageasset.list")
        if perm_error:
            return perm_error

        assets = StorageAsset.objects.select_related(
            "instance", "instance__provider", "instance__mode", "uploaded_by"
        ).all()

        search = request.query_params.get("search", "").strip()
        if search:
            assets = assets.filter(
                Q(file_name__icontains=search)
                | Q(storageasset_id__icontains=search)
                | Q(remote_file_key__icontains=search)
                | Q(entity_id__icontains=search)
                | Q(instance_prefix__icontains=search)
            )

        instance_param = request.query_params.get("instance", "").strip()
        if instance_param:
            assets = assets.filter(
                Q(instance__storageinstance_id=instance_param) | Q(instance_prefix=instance_param)
            )

        entity_type = request.query_params.get("entity_type", "").strip()
        if entity_type:
            assets = assets.filter(entity_type=entity_type)

        ext = request.query_params.get("file_extension", "").strip().lower().lstrip(".")
        if ext:
            assets = assets.filter(file_extension=ext)

        status_param = request.query_params.get("status", "").strip().upper()
        if status_param:
            assets = assets.filter(status=status_param)

        ordering = request.query_params.get("ordering", "-created_at")
        allowed_orderings = {"-created_at", "created_at", "file_name", "-file_name", "-file_size_bytes", "file_size_bytes"}
        if ordering in allowed_orderings:
            assets = assets.order_by(ordering)

        paginator = self.pagination_class()
        page = paginator.paginate_queryset(assets, request)
        if page is not None:
            serializer = StorageAssetSerializer(page, many=True)
            return paginator.get_paginated_response(serializer.data)

        serializer = StorageAssetSerializer(assets, many=True)
        return Response(
            {"message": "Storage assets retrieved successfully.", "data": serializer.data},
            status=status.HTTP_200_OK,
        )


def _flatten_error_detail(detail) -> str:
    """Extracts human-readable strings cleanly from DRF ErrorDetail structures."""
    if isinstance(detail, dict):
        parts = [_flatten_error_detail(v) for v in detail.values()]
        return "; ".join(p for p in parts if p)
    if isinstance(detail, list):
        parts = [_flatten_error_detail(item) for item in detail]
        return "; ".join(p for p in parts if p)
    return str(detail).strip()


class StorageAssetUploadView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        perm_error = check_permission(request.user, "storageasset.create")
        if perm_error:
            return perm_error

        entity_type = (request.data.get("entity_type") or "general").strip() or "general"
        entity_id = (request.data.get("entity_id") or "manual").strip() or "manual"
        instance_id = (request.data.get("instance_id") or "").strip() or None
        target_folder = (request.data.get("target_folder") or "").strip() or None
        preserve_folders = str(request.data.get("preserve_folders", "true")).strip().lower() in (
            "true",
            "1",
            "yes",
        )

        batch_files = request.FILES.getlist("files")
        if batch_files:
            rel_paths = request.data.getlist("relative_paths")
            uploaded_items = []
            failed_items = []

            for idx, file_obj in enumerate(batch_files):
                rel_path = (
                    rel_paths[idx].strip()
                    if idx < len(rel_paths) and rel_paths[idx]
                    else None
                )
                if not preserve_folders:
                    rel_path = None
                try:
                    asset = StorageService.upload_file(
                        file_obj=file_obj,
                        entity_type=entity_type,
                        entity_id=entity_id,
                        uploaded_by=request.user,
                        instance_id=instance_id,
                        target_folder=target_folder,
                        relative_path=rel_path,
                    )
                    uploaded_items.append(StorageAssetSerializer(asset).data)
                except Exception as exc:
                    detail = getattr(exc, "detail", None)
                    err_msg = _flatten_error_detail(detail) if detail is not None else str(exc)
                    failed_items.append({"file_name": getattr(file_obj, "name", f"file_{idx}"), "error": err_msg})

            if not uploaded_items:
                summary_errors = [f"{f['file_name']}: {f['error']}" for f in failed_items[:5]]
                return Response(
                    {
                        "message": summary_errors[0] if len(failed_items) == 1 else f"All {len(failed_items)} file upload(s) failed.",
                        "errors": {"files": summary_errors},
                        "data": {
                            "uploaded_count": 0,
                            "failed_count": len(failed_items),
                            "uploaded": [],
                            "failed": failed_items,
                        },
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            return Response(
                {
                    "message": (
                        f"Uploaded {len(uploaded_items)} file(s)"
                        + (f" ({len(failed_items)} skipped/failed)" if failed_items else "")
                        + "."
                    ),
                    "data": {
                        "uploaded_count": len(uploaded_items),
                        "failed_count": len(failed_items),
                        "uploaded": uploaded_items,
                        "failed": failed_items,
                    },
                },
                status=status.HTTP_201_CREATED,
            )

        file_obj = request.FILES.get("file")
        if not file_obj:
            return Response(
                {"errors": {"file": ["Please select at least one file or folder to upload."]}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        relative_path = (request.data.get("relative_path") or "").strip() or None
        if not preserve_folders:
            relative_path = None

        asset = StorageService.upload_file(
            file_obj=file_obj,
            entity_type=entity_type,
            entity_id=entity_id,
            uploaded_by=request.user,
            instance_id=instance_id,
            target_folder=target_folder,
            relative_path=relative_path,
        )
        return Response(
            {
                "message": f"File uploaded successfully to '{asset.instance.name}' ({asset.instance_prefix}).",
                "data": StorageAssetSerializer(asset).data,
            },
            status=status.HTTP_201_CREATED,
        )


class StorageAssetDetailView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def get(self, request, storageasset_id):
        perm_error = check_permission(request.user, "storageasset.view")
        if perm_error:
            return perm_error

        asset = get_object_or_404(
            StorageAsset.objects.select_related("instance", "instance__provider", "instance__mode", "uploaded_by"),
            storageasset_id=storageasset_id,
        )
        data = StorageAssetSerializer(asset).data
        data["resolved_url"] = StorageService.get_file_url(asset)
        return Response(
            {"message": "Storage asset retrieved successfully.", "data": data},
            status=status.HTTP_200_OK,
        )


class StorageAssetDownloadView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, storageasset_id):
        perm_error = check_permission(request.user, "storageasset.view")
        if perm_error:
            return perm_error

        asset = get_object_or_404(
            StorageAsset.objects.select_related("instance", "instance__provider", "instance__mode"),
            storageasset_id=storageasset_id,
        )
        raw_bytes = StorageService.download_file_bytes(asset)
        response = HttpResponse(raw_bytes, content_type=asset.mime_type or "application/octet-stream")
        response["Content-Disposition"] = f'attachment; filename="{asset.file_name}"'
        response["Content-Length"] = len(raw_bytes)
        return response


class StorageAssetDeleteView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def delete(self, request, storageasset_id):
        perm_error = check_permission(request.user, "storageasset.delete")
        if perm_error:
            return perm_error

        asset = get_object_or_404(
            StorageAsset.objects.select_related("instance", "instance__provider", "instance__mode"),
            storageasset_id=storageasset_id,
        )
        soft = str(request.query_params.get("soft", "false")).strip().lower() in ("true", "1")
        StorageService.delete_file(asset, soft=soft)
        return Response(
            {"message": "Storage asset deleted successfully."},
            status=status.HTTP_200_OK,
        )


# ============================================================
# GLOBAL SECURITY CONFIG & BACKUP LOGS
# ============================================================


class GlobalStorageConfigView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser]

    def get(self, request):
        perm_error = check_permission(request.user, "storageconfig.view")
        if perm_error:
            return perm_error

        config = GlobalStorageConfig.get_settings()
        return Response(
            {
                "message": "Global storage configuration retrieved successfully.",
                "data": GlobalStorageConfigSerializer(config).data,
            },
            status=status.HTTP_200_OK,
        )

    def put(self, request):
        perm_error = check_permission(request.user, "storageconfig.edit")
        if perm_error:
            return perm_error

        config = GlobalStorageConfig.get_settings()
        serializer = GlobalStorageConfigSerializer(config, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response({"errors": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)

        updated = serializer.save(updated_by=request.user)
        return Response(
            {
                "message": "Global storage security configuration updated successfully.",
                "data": GlobalStorageConfigSerializer(updated).data,
            },
            status=status.HTTP_200_OK,
        )


class StorageBackupListView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]
    pagination_class = UserAdminPagination

    def get(self, request):
        perm_error = check_permission(request.user, "storagebackup.list")
        if perm_error:
            return perm_error

        backups = StorageBackup.objects.select_related("instance", "created_by").all()

        instance_param = request.query_params.get("instance", "").strip()
        if instance_param:
            backups = backups.filter(instance__storageinstance_id=instance_param)

        backup_type = request.query_params.get("backup_type", "").strip().upper()
        if backup_type:
            backups = backups.filter(backup_type=backup_type)

        paginator = self.pagination_class()
        page = paginator.paginate_queryset(backups, request)
        if page is not None:
            serializer = StorageBackupSerializer(page, many=True)
            return paginator.get_paginated_response(serializer.data)

        serializer = StorageBackupSerializer(backups, many=True)
        return Response(
            {"message": "Storage backup logs retrieved successfully.", "data": serializer.data},
            status=status.HTTP_200_OK,
        )
