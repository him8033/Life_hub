import os

from django.db.models import Q
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.negotiation import DefaultContentNegotiation
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from account.pagination import UserAdminPagination
from life_hub.renderers import UserRenderer
from system_settings.models import DatabaseBackupLog, SystemSettingItem
from system_settings.serializers import (
    DatabaseBackupLogSerializer,
    GlobalSystemSettingSerializer,
    SystemSettingItemListSerializer,
    SystemSettingItemWriteSerializer,
    TargetDatabaseActionSerializer,
)
from system_settings.services import (
    CleanupTempFileWrapper,
    DatabaseBackupService,
    SystemSettingsService,
)


def check_permission(user, permission_slug: str):
    """
    Verify user permission using RBAC PermissionService.
    Superusers and users with explicit permission or admin role pass cleanly.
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


# ============================================================
# GLOBAL PLATFORM SETTINGS
# ============================================================


class GlobalSystemSettingView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        perm_error = check_permission(request.user, "systemsetting.view")
        if perm_error:
            return perm_error

        config = SystemSettingsService.get_global_config()
        serializer = GlobalSystemSettingSerializer(config)
        return Response(
            {
                "message": "Global system settings retrieved successfully.",
                "data": serializer.data,
            },
            status=status.HTTP_200_OK,
        )

    def put(self, request):
        perm_error = check_permission(request.user, "systemsetting.edit")
        if perm_error:
            return perm_error

        config = SystemSettingsService.get_global_config()
        serializer = GlobalSystemSettingSerializer(config, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        updated = SystemSettingsService.update_global_config(
            serializer.validated_data,
            user=request.user,
        )
        return Response(
            {
                "message": "Global system settings updated successfully.",
                "data": GlobalSystemSettingSerializer(updated).data,
            },
            status=status.HTTP_200_OK,
        )


# ============================================================
# DYNAMIC SYSTEM SETTING ITEMS CRUD
# ============================================================


class SystemSettingItemListView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        perm_error = check_permission(request.user, "systemsettingitem.list")
        if perm_error:
            return perm_error

        qs = SystemSettingItem.objects.select_related("updated_by").all()

        group = request.query_params.get("group", "").strip()
        if group:
            qs = qs.filter(group=group)

        value_type = request.query_params.get("value_type", "").strip()
        if value_type:
            qs = qs.filter(value_type=value_type)

        is_active = request.query_params.get("is_active")
        if is_active is not None and str(is_active).strip():
            val = str(is_active).strip().lower()
            if val in ("true", "1"):
                qs = qs.filter(is_active=True)
            elif val in ("false", "0"):
                qs = qs.filter(is_active=False)

        search = request.query_params.get("search", "").strip()
        if search:
            qs = qs.filter(
                Q(key__icontains=search)
                | Q(label__icontains=search)
                | Q(description__icontains=search)
            )

        paginator = UserAdminPagination()
        page = paginator.paginate_queryset(qs, request)
        serializer = SystemSettingItemListSerializer(page, many=True)
        return Response(
            {
                "message": "System setting items retrieved successfully.",
                "data": {
                    "count": paginator.page.paginator.count,
                    "next": paginator.get_next_link(),
                    "previous": paginator.get_previous_link(),
                    "results": serializer.data,
                },
            },
            status=status.HTTP_200_OK,
        )


class SystemSettingItemCreateView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def post(self, request):
        perm_error = check_permission(request.user, "systemsettingitem.create")
        if perm_error:
            return perm_error

        serializer = SystemSettingItemWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        item = SystemSettingsService.create_setting_item(
            serializer.validated_data,
            user=request.user,
        )
        return Response(
            {
                "message": f"Setting '{item.key}' created successfully.",
                "data": SystemSettingItemListSerializer(item).data,
            },
            status=status.HTTP_201_CREATED,
        )


class SystemSettingItemEditView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def put(self, request, settingitem_id):
        perm_error = check_permission(request.user, "systemsettingitem.edit")
        if perm_error:
            return perm_error

        item = get_object_or_404(SystemSettingItem, settingitem_id=settingitem_id)
        serializer = SystemSettingItemWriteSerializer(item, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        updated = SystemSettingsService.update_setting_item(
            item,
            serializer.validated_data,
            user=request.user,
        )
        return Response(
            {
                "message": f"Setting '{updated.key}' updated successfully.",
                "data": SystemSettingItemListSerializer(updated).data,
            },
            status=status.HTTP_200_OK,
        )


class SystemSettingItemDeleteView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def delete(self, request, settingitem_id):
        perm_error = check_permission(request.user, "systemsettingitem.delete")
        if perm_error:
            return perm_error

        item = get_object_or_404(SystemSettingItem, settingitem_id=settingitem_id)
        deleted_key = item.key
        item.delete()
        return Response(
            {"message": f"Setting '{deleted_key}' deleted successfully."},
            status=status.HTTP_200_OK,
        )


# ============================================================
# DATABASE OVERVIEW, BACKUP DOWNLOAD & TARGET RESTORE/CLONE
# ============================================================


class DatabaseOverviewView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        perm_error = check_permission(request.user, "databasebackup.view")
        if perm_error:
            return perm_error

        overview = DatabaseBackupService.get_database_overview()
        return Response(
            {
                "message": "Database overview retrieved successfully.",
                "data": overview,
            },
            status=status.HTTP_200_OK,
        )


class _BackupDownloadContentNegotiation(DefaultContentNegotiation):
    """Ignore DRF `?format=` renderer override so `?file_format=` / `?format=` works on downloads."""

    def select_renderer(self, request, renderers, format_suffix=None):
        return (renderers[0], renderers[0].media_type)


class DatabaseBackupDownloadView(APIView):
    """
    Exports all active database tables into either:
    - file_format=csv (default): compressed .zip archive with CSV tables + manifest.json
    - file_format=sql: portable .sql script with schema DDL, batched INSERTs, constraints & sequences
    and streams the file directly to the browser.
    """

    permission_classes = [IsAuthenticated]
    content_negotiation_class = _BackupDownloadContentNegotiation

    def get(self, request):
        perm_error = check_permission(request.user, "databasebackup.create")
        if perm_error:
            return perm_error

        raw_exclude = request.query_params.get("exclude_sessions")
        exclude_sessions = None
        if raw_exclude is not None and str(raw_exclude).strip():
            exclude_sessions = str(raw_exclude).strip().lower() in ("true", "1", "yes")

        raw_format = (
            request.query_params.get("file_format")
            or request.query_params.get("format")
            or "csv"
        ).strip().lower()
        if raw_format in ("csv", "zip", "zip_copy"):
            tmp_path, filename, log_record = DatabaseBackupService.create_backup_zip_file(
                created_by=request.user,
                exclude_sessions=exclude_sessions,
                operation_type="EXPORT",
                record_log=True,
            )
            content_type = "application/zip"
            resolved_format = "csv"
        elif raw_format in ("sql", "sql_dump"):
            tmp_path, filename, log_record = DatabaseBackupService.create_backup_sql_file(
                created_by=request.user,
                exclude_sessions=exclude_sessions,
                operation_type="EXPORT",
                record_log=True,
            )
            content_type = "application/sql; charset=utf-8"
            resolved_format = "sql"
        else:
            return Response(
                {
                    "errors": {
                        "format": [
                            "Unsupported backup format. Choose 'csv' (.zip) or 'sql' (.sql)."
                        ]
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        file_size = os.path.getsize(tmp_path)
        wrapper = CleanupTempFileWrapper(tmp_path)
        response = FileResponse(wrapper, as_attachment=True, filename=filename, content_type=content_type)
        response["Content-Length"] = file_size
        response["X-Backup-Filename"] = filename
        response["X-Backup-Format"] = resolved_format
        if log_record and log_record.checksum_sha256:
            response["X-Backup-Checksum"] = log_record.checksum_sha256
        return response


class DatabaseTestTargetView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser, FormParser]

    def post(self, request):
        perm_error = check_permission(request.user, "databasebackup.restore")
        if perm_error:
            return perm_error

        serializer = TargetDatabaseActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        info = DatabaseBackupService.test_target_connection(
            serializer.validated_data["target_db_url"]
        )
        return Response(
            {
                "message": f"Connected to target {info['engine']} database ({info['database_name']}).",
                "data": info,
            },
            status=status.HTTP_200_OK,
        )


class DatabaseRestoreTargetView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        perm_error = check_permission(request.user, "databasebackup.restore")
        if perm_error:
            return perm_error

        zip_file = request.FILES.get("file")
        if not zip_file:
            return Response(
                {"errors": {"file": ["Please upload a database backup .zip or .sql file."]}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = TargetDatabaseActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        log_record, _ = DatabaseBackupService.start_async_restore_job(
            zip_file_obj=zip_file,
            target_db_url=serializer.validated_data["target_db_url"],
            run_migrations=serializer.validated_data.get("run_migrations", True),
            truncate_existing=serializer.validated_data.get("truncate_existing", True),
            executed_by=request.user,
            operation_type="RESTORE",
            run_in_background=True,
        )
        return Response(
            {
                "message": "Database restore started. Tracking live progress.",
                "data": DatabaseBackupLogSerializer(log_record).data,
            },
            status=status.HTTP_202_ACCEPTED,
        )


class DatabaseCloneTargetView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser, FormParser]

    def post(self, request):
        perm_error = check_permission(request.user, "databasebackup.restore")
        if perm_error:
            return perm_error

        serializer = TargetDatabaseActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        log_record, _ = DatabaseBackupService.start_async_clone_job(
            target_db_url=serializer.validated_data["target_db_url"],
            exclude_sessions=serializer.validated_data.get("exclude_sessions"),
            run_migrations=serializer.validated_data.get("run_migrations", True),
            truncate_existing=serializer.validated_data.get("truncate_existing", True),
            executed_by=request.user,
            run_in_background=True,
        )
        return Response(
            {
                "message": "Database clone started. Tracking live progress.",
                "data": DatabaseBackupLogSerializer(log_record).data,
            },
            status=status.HTTP_202_ACCEPTED,
        )


class DatabaseBackupStatusView(APIView):
    """Returns live progress, status, and metrics for a specific backup/restore/clone job."""

    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def get(self, request, dbbackup_id):
        perm_error = check_permission(request.user, "databasebackup.view")
        if perm_error:
            return perm_error

        log_record = get_object_or_404(
            DatabaseBackupLog.objects.select_related("created_by"),
            dbbackup_id=dbbackup_id,
        )
        return Response(
            {
                "message": "Database job status retrieved successfully.",
                "data": DatabaseBackupLogSerializer(log_record).data,
            },
            status=status.HTTP_200_OK,
        )


class DatabaseBackupLogListView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        perm_error = check_permission(request.user, "databasebackup.view")
        if perm_error:
            return perm_error

        qs = DatabaseBackupLog.objects.select_related("created_by").all()

        op_type = request.query_params.get("operation_type", "").strip()
        if op_type:
            qs = qs.filter(operation_type=op_type)

        op_status = request.query_params.get("status", "").strip()
        if op_status:
            qs = qs.filter(status=op_status)

        search = request.query_params.get("search", "").strip()
        if search:
            qs = qs.filter(
                Q(dbbackup_id__icontains=search)
                | Q(file_name__icontains=search)
                | Q(source_db_display__icontains=search)
                | Q(target_db_display__icontains=search)
            )

        paginator = UserAdminPagination()
        page = paginator.paginate_queryset(qs, request)
        serializer = DatabaseBackupLogSerializer(page, many=True)
        return Response(
            {
                "message": "Database backup logs retrieved successfully.",
                "data": {
                    "count": paginator.page.paginator.count,
                    "next": paginator.get_next_link(),
                    "previous": paginator.get_previous_link(),
                    "results": serializer.data,
                },
            },
            status=status.HTTP_200_OK,
        )
