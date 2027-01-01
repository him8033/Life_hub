import re
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import URLValidator
from rest_framework import serializers

from system_settings.models import DatabaseBackupLog, GlobalSystemSetting, SystemSettingItem
from system_settings.services.settings_service import (
    ALLOWED_EDITORIAL_FONT_KEYS,
    ALLOWED_FONT_KEYS,
    normalize_theme_config,
    validate_asset_reference,
)

_BUCKET_URL_VALIDATOR = URLValidator(schemes=["http", "https"])


def _normalize_table_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        parts = [p.strip() for p in value.split(",") if p.strip()]
    elif isinstance(value, list):
        parts = [str(p).strip() for p in value if str(p).strip()]
    else:
        raise serializers.ValidationError("Expected a list of table names or comma-separated text.")

    cleaned: list[str] = []
    seen = set()
    for part in parts:
        if not re.match(r"^[a-zA-Z0-9_]+$", part):
            raise serializers.ValidationError(f"Invalid table name '{part}'. Use letters, digits, and underscores only.")
        if part == "django_migrations":
            raise serializers.ValidationError("'django_migrations' cannot be excluded from database backups.")
        if part not in seen:
            seen.add(part)
            cleaned.append(part)
    return cleaned


class GlobalSystemSettingSerializer(serializers.ModelSerializer):
    updated_by_email = serializers.SerializerMethodField()
    public_home_summary_stats = serializers.SerializerMethodField()
    public_variables_count = serializers.SerializerMethodField()

    class Meta:
        model = GlobalSystemSetting
        fields = [
            "systemsetting_id",
            "site_name",
            "site_tagline",
            "support_email",
            "contact_email",
            "maintenance_mode",
            "maintenance_message",
            "allow_new_registrations",
            "allow_social_login",
            "backup_filename_prefix",
            "backup_retention_days",
            "exclude_sessions_by_default",
            "excluded_tables",
            "backup_notify_email",
            "backup_status_poll_interval_seconds",
            "common_bucket_path",
            "logo_url",
            "dark_logo_url",
            "favicon_url",
            "font_key",
            "editorial_font_key",
            "theme_config",
            "public_snapshot_updated_at",
            "public_home_summary_stats",
            "public_variables_count",
            "updated_by_email",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "systemsetting_id",
            "public_snapshot_updated_at",
            "public_home_summary_stats",
            "public_variables_count",
            "updated_by_email",
            "created_at",
            "updated_at",
        ]

    def get_updated_by_email(self, obj):
        return obj.updated_by.email if obj.updated_by else None

    def get_public_home_summary_stats(self, obj):
        cache_data = obj.public_home_summary_cache if isinstance(obj.public_home_summary_cache, dict) else {}
        return cache_data.get("stats") or {}

    def get_public_variables_count(self, obj):
        return SystemSettingItem.objects.filter(
            is_public=True,
            is_active=True,
            is_secret=False,
        ).count()

    def validate_site_name(self, value):
        clean = (value or "").strip()
        if len(clean) < 2:
            raise serializers.ValidationError("Site name must be at least 2 characters.")
        return clean

    def validate_backup_filename_prefix(self, value):
        clean = (value or "").strip()
        if not re.match(r"^[a-zA-Z0-9_-]{2,50}$", clean):
            raise serializers.ValidationError(
                "Backup prefix must be 2-50 characters using letters, numbers, hyphens, or underscores."
            )
        return clean

    def validate_backup_retention_days(self, value):
        if value < 1 or value > 3650:
            raise serializers.ValidationError("Retention days must be between 1 and 3650.")
        return value

    def validate_excluded_tables(self, value):
        return _normalize_table_list(value)

    def validate_backup_status_poll_interval_seconds(self, value):
        if value < 3 or value > 300:
            raise serializers.ValidationError(
                "Status polling interval must be between 3 and 300 seconds."
            )
        return value

    def validate_common_bucket_path(self, value):
        clean = (value or "").strip().rstrip("/")
        if not clean:
            return ""
        try:
            _BUCKET_URL_VALIDATOR(clean)
        except DjangoValidationError as exc:
            raise serializers.ValidationError("Enter a valid http:// or https:// bucket URL.") from exc
        if len(clean) > 500:
            raise serializers.ValidationError("Common bucket path must be 500 characters or fewer.")
        return clean

    def validate_logo_url(self, value):
        return validate_asset_reference(value, "Logo URL")

    def validate_dark_logo_url(self, value):
        return validate_asset_reference(value, "Dark Logo URL")

    def validate_favicon_url(self, value):
        return validate_asset_reference(value, "Favicon URL")

    def validate_font_key(self, value):
        clean = (value or "assistant").strip().lower()
        if clean not in ALLOWED_FONT_KEYS:
            raise serializers.ValidationError(
                f"Unsupported font '{clean}'. Allowed: {', '.join(ALLOWED_FONT_KEYS)}."
            )
        return clean

    def validate_editorial_font_key(self, value):
        clean = (value or "instrument_serif").strip().lower()
        if clean not in ALLOWED_EDITORIAL_FONT_KEYS:
            raise serializers.ValidationError(
                f"Unsupported editorial font '{clean}'. Allowed: {', '.join(ALLOWED_EDITORIAL_FONT_KEYS)}."
            )
        return clean

    def validate_theme_config(self, value):
        return normalize_theme_config(value, strict=True)


class SystemSettingItemListSerializer(serializers.ModelSerializer):
    display_value = serializers.SerializerMethodField()
    typed_value = serializers.SerializerMethodField()
    updated_by_email = serializers.SerializerMethodField()

    class Meta:
        model = SystemSettingItem
        fields = [
            "settingitem_id",
            "key",
            "label",
            "group",
            "value_type",
            "display_value",
            "typed_value",
            "description",
            "is_secret",
            "is_public",
            "is_active",
            "updated_by_email",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def get_display_value(self, obj):
        return obj.get_display_value()

    def get_typed_value(self, obj):
        if obj.is_secret:
            return obj.get_display_value()
        return obj.get_typed_value()

    def get_updated_by_email(self, obj):
        return obj.updated_by.email if obj.updated_by else None


class SystemSettingItemWriteSerializer(serializers.ModelSerializer):
    value = serializers.CharField(required=False, allow_blank=True, default="")

    class Meta:
        model = SystemSettingItem
        fields = [
            "key",
            "label",
            "group",
            "value_type",
            "value",
            "description",
            "is_secret",
            "is_public",
            "is_active",
        ]

    def validate_key(self, value):
        clean = (value or "").strip().lower()
        if not re.match(r"^[a-z0-9][a-z0-9_-]{1,118}$", clean):
            raise serializers.ValidationError(
                "Key must be lowercase letters, numbers, hyphens, or underscores (2-120 chars)."
            )
        qs = SystemSettingItem.objects.filter(key=clean)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("A setting with this key already exists.")
        return clean

    def validate_label(self, value):
        clean = (value or "").strip()
        if len(clean) < 2:
            raise serializers.ValidationError("Label must be at least 2 characters.")
        return clean

    def validate(self, attrs):
        is_secret = attrs.get("is_secret", getattr(self.instance, "is_secret", False))
        is_public = attrs.get("is_public", getattr(self.instance, "is_public", False))
        if is_secret and is_public:
            raise serializers.ValidationError(
                {"is_public": ["Secret settings cannot be exposed in the public site bootstrap."]}
            )
        return attrs


class DatabaseBackupLogSerializer(serializers.ModelSerializer):
    created_by_email = serializers.SerializerMethodField()
    duration_ms = serializers.SerializerMethodField()

    class Meta:
        model = DatabaseBackupLog
        fields = [
            "dbbackup_id",
            "operation_type",
            "backup_format",
            "file_name",
            "file_size_bytes",
            "total_tables",
            "total_rows",
            "checksum_sha256",
            "source_db_display",
            "target_db_display",
            "status",
            "duration_ms",
            "details",
            "error_message",
            "created_by_email",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def get_created_by_email(self, obj):
        return obj.created_by.email if obj.created_by else None

    def get_duration_ms(self, obj):
        details = obj.details if isinstance(obj.details, dict) else {}
        val = details.get("duration_ms")
        if val is None and isinstance(details.get("progress"), dict):
            val = details["progress"].get("elapsed_ms")
        try:
            return int(val) if val is not None else None
        except (TypeError, ValueError):
            return None


class TargetDatabaseActionSerializer(serializers.Serializer):
    target_db_url = serializers.CharField(
        required=True,
        allow_blank=False,
        error_messages={"required": "Target database URL is required.", "blank": "Target database URL is required."},
    )
    run_migrations = serializers.BooleanField(required=False, default=True)
    truncate_existing = serializers.BooleanField(required=False, default=True)
    exclude_sessions = serializers.BooleanField(required=False, allow_null=True, default=None)


class ProjectVariablesUpdateSerializer(GlobalSystemSettingSerializer):
    """Accepts branding/theme fields on GlobalSystemSetting plus bulk structured `variables`."""

    variables = serializers.DictField(required=False, default=dict)

    class Meta(GlobalSystemSettingSerializer.Meta):
        fields = [
            "site_name",
            "site_tagline",
            "support_email",
            "contact_email",
            "maintenance_mode",
            "maintenance_message",
            "common_bucket_path",
            "logo_url",
            "dark_logo_url",
            "favicon_url",
            "font_key",
            "editorial_font_key",
            "theme_config",
            "variables",
        ]
        read_only_fields = []
