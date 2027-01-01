import json
import os
import re

import cloudinary.uploader
from django.db.models import Q
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from PIL import Image, UnidentifiedImageError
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
    ProjectVariablesUpdateSerializer,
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
        sync_result = SystemSettingsService.update_global_config_and_sync(
            serializer.validated_data,
            user=request.user,
            trigger_webhook=True,
        )
        response_data = GlobalSystemSettingSerializer(sync_result["config"]).data
        response_data["public_revalidation"] = sync_result["revalidation"]
        response_data["public_bootstrap"] = sync_result["public_bootstrap"]
        if sync_result["snapshot_error"]:
            response_data["snapshot_error"] = sync_result["snapshot_error"]
        return Response(
            {
                "message": "Global system settings updated and public cache snapshot synced.",
                "data": response_data,
            },
            status=status.HTTP_200_OK,
        )


ALLOWED_ASSET_TYPES = {"logo", "dark_logo", "favicon", "og_image"}
ASSET_FILE_FIELD_MAP = {
    "logo_file": ("logo", "config", "logo_url"),
    "dark_logo_file": ("dark_logo", "config", "dark_logo_url"),
    "favicon_file": ("favicon", "config", "favicon_url"),
    "og_image_file": ("og_image", "variables", "og_image_url"),
}
ALLOWED_ASSET_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".svg"}
MAX_ASSET_UPLOAD_BYTES = 5 * 1024 * 1024
_SVG_DANGEROUS_RE = re.compile(
    r"<\s*(script|foreignobject|iframe|object|embed)\b|on[a-z]+\s*=|javascript\s*:",
    re.IGNORECASE,
)


def _validate_asset_file(uploaded, field_key="file"):
    """Validate an uploaded branding/SEO image file without uploading yet."""
    if not uploaded:
        return {field_key: ["Please select an image file to upload."]}

    if uploaded.size > MAX_ASSET_UPLOAD_BYTES:
        return {field_key: ["Image file size must be 5 MB or smaller."]}

    filename = os.path.basename(uploaded.name or "")
    name_parts = filename.lower().split(".")
    ext = f".{name_parts[-1]}" if len(name_parts) > 1 else ""
    if ext not in ALLOWED_ASSET_EXTENSIONS:
        return {
            field_key: [
                "Unsupported file extension. Allowed: PNG, JPG, JPEG, WEBP, GIF, ICO, SVG."
            ]
        }
    if len(name_parts) > 2:
        suspicious = {"php", "phtml", "js", "py", "sh", "exe", "bat", "html", "htm"}
        if any(part in suspicious for part in name_parts[:-1]):
            return {field_key: ["Invalid filename containing executable extension."]}

    if ext == ".svg":
        raw_bytes = uploaded.read()
        decoded = raw_bytes.decode("utf-8", errors="ignore")
        if "<svg" not in decoded.lower() or _SVG_DANGEROUS_RE.search(decoded):
            return {
                field_key: ["Invalid or unsafe SVG file. Remove scripts or event handlers."]
            }
        uploaded.seek(0)
    else:
        try:
            img = Image.open(uploaded)
            img.verify()
            uploaded.seek(0)
        except (UnidentifiedImageError, OSError, SyntaxError):
            return {field_key: ["Uploaded file is not a valid image."]}

    return None


def _upload_validated_asset(uploaded, asset_type):
    """Upload a previously validated branding/SEO image file to Cloudinary."""
    filename = os.path.basename(uploaded.name or "")
    ext = f".{filename.lower().split('.')[-1]}" if "." in filename else ""
    folder = f"lifehub/branding/{asset_type}"
    upload_kwargs = {
        "folder": folder,
        "resource_type": "image",
        "overwrite": False,
        "unique_filename": True,
    }
    if ext == ".svg":
        upload_kwargs["format"] = "svg"
    return cloudinary.uploader.upload(uploaded, **upload_kwargs)


def _parse_project_variables_request_data(request):
    """
    Normalize JSON or multipart/form-data payload for ProjectVariablesView.
    In multipart mode, nested JSON fields (`theme_config`, `variables`) arrive
    as JSON strings alongside optional image files (`logo_file`, etc.).
    """
    if request.FILES or "multipart/form-data" in (request.content_type or "").lower():
        payload = {}
        for key in request.data.keys():
            if key in ASSET_FILE_FIELD_MAP:
                continue
            val = request.data.get(key)
            if key in ("theme_config", "variables") and isinstance(val, str):
                raw_json = val.strip()
                if not raw_json:
                    payload[key] = {}
                    continue
                try:
                    payload[key] = json.loads(raw_json)
                except (ValueError, TypeError):
                    return None, {key: [f"Invalid JSON payload for '{key}'."]}
            else:
                payload[key] = val
        return payload, None
    return request.data, None


class ProjectVariablesView(APIView):
    """
    Dedicated endpoint powering the Project Variables settings module:
    branding, logos, fonts, theme palette, SEO/Meta/OG, footer social links,
    and contact us details saved in one atomic transaction with SSR cache sync.

    Accepts both JSON and `multipart/form-data` so cropped branding/OG images
    (`logo_file`, `dark_logo_file`, `favicon_file`, `og_image_file`) can be
    uploaded and saved in ONE single API call when the user clicks Save.
    """

    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def get(self, request):
        perm_error = check_permission(request.user, "systemsetting.view")
        if perm_error:
            return perm_error

        state = SystemSettingsService.get_project_variables_state()
        return Response(
            {
                "message": "Project variables retrieved successfully.",
                "data": {
                    "config": GlobalSystemSettingSerializer(state["config"]).data,
                    "variables": state["variables"],
                    "definitions": state["definitions"],
                    "public_bootstrap": state["public_bootstrap"],
                },
            },
            status=status.HTTP_200_OK,
        )

    def put(self, request):
        perm_error = check_permission(request.user, "systemsetting.edit")
        if perm_error:
            return perm_error

        payload, parse_error = _parse_project_variables_request_data(request)
        if parse_error:
            return Response({"errors": parse_error}, status=status.HTTP_400_BAD_REQUEST)

        # Validate attached files before touching Cloudinary or the database
        pending_files = []
        for field_key, (asset_type, target_bucket, target_name) in ASSET_FILE_FIELD_MAP.items():
            uploaded = request.FILES.get(field_key)
            if uploaded is not None:
                file_err = _validate_asset_file(uploaded, field_key=field_key)
                if file_err:
                    return Response({"errors": file_err}, status=status.HTTP_400_BAD_REQUEST)
                pending_files.append((field_key, uploaded, asset_type, target_bucket, target_name))

        config = SystemSettingsService.get_global_config()
        serializer = ProjectVariablesUpdateSerializer(
            config,
            data=payload,
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        validated = dict(serializer.validated_data)
        variables_input = dict(validated.pop("variables", {}) or {})

        # Upload validated files only after all form fields pass validation
        for field_key, uploaded, asset_type, target_bucket, target_name in pending_files:
            try:
                result = _upload_validated_asset(uploaded, asset_type)
            except Exception as exc:
                return Response(
                    {"errors": {field_key: [f"Image upload failed: {str(exc)}"]}},
                    status=status.HTTP_502_BAD_GATEWAY,
                )
            secure_url = result.get("secure_url") or result.get("url") or ""
            if target_bucket == "config":
                validated[target_name] = secure_url
            else:
                variables_input[target_name] = secure_url

        sync_result = SystemSettingsService.update_project_variables_and_sync(
            config_fields=validated,
            variables_input=variables_input,
            user=request.user,
            trigger_webhook=True,
        )
        return Response(
            {
                "message": "Project variables saved and public cache synced.",
                "data": {
                    "config": GlobalSystemSettingSerializer(sync_result["config"]).data,
                    "variables": sync_result["variables"],
                    "definitions": sync_result["definitions"],
                    "public_bootstrap": sync_result["public_bootstrap"],
                    "public_revalidation": sync_result["revalidation"],
                    "snapshot_error": sync_result["snapshot_error"],
                },
            },
            status=status.HTTP_200_OK,
        )


class PublicCacheRefreshView(APIView):
    """
    Recomputes the stored public home-summary snapshot in GlobalSystemSetting,
    clears Django caches, and triggers Next.js on-demand cache revalidation.
    """

    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def post(self, request):
        perm_error = check_permission(request.user, "systemsetting.edit")
        if perm_error:
            return perm_error

        mode = str(request.data.get("mode", "immediate")).strip().lower()
        sync_result = SystemSettingsService.refresh_public_snapshot(
            user=request.user,
            trigger_webhook=True,
            mode="swr" if mode == "swr" else "immediate",
        )
        return Response(
            {
                "message": (
                    "Public snapshot refreshed and frontend cache revalidated."
                    if not sync_result["snapshot_error"]
                    else "Cache revalidation attempted, but refreshing public summary encountered an error."
                ),
                "data": {
                    "config": GlobalSystemSettingSerializer(sync_result["config"]).data,
                    "public_bootstrap": sync_result["public_bootstrap"],
                    "public_revalidation": sync_result["revalidation"],
                    "snapshot_error": sync_result["snapshot_error"],
                },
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

        is_public = request.query_params.get("is_public")
        if is_public is not None and str(is_public).strip():
            val = str(is_public).strip().lower()
            if val in ("true", "1"):
                qs = qs.filter(is_public=True, is_secret=False)
            elif val in ("false", "0"):
                qs = qs.filter(is_public=False)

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
        deleted_key = SystemSettingsService.delete_setting_item(item, user=request.user)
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


# ============================================================
# BRANDING & SEO ASSET UPLOAD (CLOUDINARY)
# ============================================================


class SettingsAssetUploadView(APIView):
    """
    Standalone asset upload helper endpoint for branding/SEO images.
    Note: Branding & SEO save forms now send cropped files directly inside
    `PUT /api/v1/settings/project-variables/` as multipart/form-data so only
    one API call is needed; this endpoint remains available for standalone use.
    """

    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        perm_error = check_permission(request.user, "systemsetting.edit")
        if perm_error:
            return perm_error

        asset_type = str(request.data.get("asset_type", "logo")).strip().lower()
        if asset_type not in ALLOWED_ASSET_TYPES:
            return Response(
                {
                    "errors": {
                        "asset_type": [
                            "Invalid asset_type. Choose one of: logo, dark_logo, favicon, og_image."
                        ]
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        uploaded = request.FILES.get("file")
        file_err = _validate_asset_file(uploaded, field_key="file")
        if file_err:
            return Response({"errors": file_err}, status=status.HTTP_400_BAD_REQUEST)

        try:
            result = _upload_validated_asset(uploaded, asset_type)
        except Exception as exc:
            return Response(
                {"errors": {"file": [f"Image upload failed: {str(exc)}"]}},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        secure_url = result.get("secure_url") or result.get("url") or ""
        return Response(
            {
                "message": "Asset uploaded successfully. Save this section to apply changes live.",
                "data": {
                    "url": secure_url,
                    "public_id": result.get("public_id", ""),
                    "asset_type": asset_type,
                    "width": result.get("width"),
                    "height": result.get("height"),
                    "format": result.get("format"),
                },
            },
            status=status.HTTP_201_CREATED,
        )
