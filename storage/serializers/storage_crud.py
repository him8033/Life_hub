import re
from rest_framework import serializers

from storage.models import (
    GlobalStorageConfig,
    StorageAsset,
    StorageBackup,
    StorageInstance,
    StorageMode,
    StorageProvider,
)
from storage.encryption import SECRET_CREDENTIAL_FIELDS, is_masked_value
from storage.url_helper import validate_public_base_url


def _normalize_str_list(value, strip_dot: bool = False) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",") if part.strip()]
    elif isinstance(value, list):
        items = [str(part).strip() for part in value if str(part).strip()]
    else:
        raise serializers.ValidationError("Expected a list of strings or comma-separated string.")

    result = []
    seen = set()
    for item in items:
        clean = item.lower()
        if strip_dot:
            clean = clean.lstrip(".")
        if clean and clean not in seen:
            seen.add(clean)
            result.append(clean)
    return result


# ============================================================
# PROVIDER & MODE SERIALIZERS
# ============================================================


class StorageProviderSerializer(serializers.ModelSerializer):
    class Meta:
        model = StorageProvider
        fields = [
            "storageprovider_id",
            "name",
            "slug",
            "adapter_code",
            "credential_fields",
            "supported_file_types",
            "setup_guide",
            "icon",
            "description",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["storageprovider_id", "created_at", "updated_at"]


class StorageModeSerializer(serializers.ModelSerializer):
    class Meta:
        model = StorageMode
        fields = [
            "storagemode_id",
            "name",
            "slug",
            "allow_uploads",
            "allow_reads",
            "badge_variant",
            "description",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["storagemode_id", "created_at", "updated_at"]


# ============================================================
# STORAGE INSTANCE SERIALIZERS
# ============================================================


class StorageInstanceListSerializer(serializers.ModelSerializer):
    provider = serializers.SerializerMethodField()
    mode = serializers.SerializerMethodField()
    usage_percentage = serializers.FloatField(read_only=True)
    remaining_storage_bytes = serializers.IntegerField(read_only=True)
    masked_credentials = serializers.SerializerMethodField()

    class Meta:
        model = StorageInstance
        fields = [
            "storageinstance_id",
            "name",
            "prefix",
            "provider",
            "mode",
            "is_active",
            "is_public",
            "public_base_url",
            "priority",
            "category_scope",
            "allowed_extensions",
            "allowed_mime_types",
            "max_file_size_bytes",
            "max_storage_bytes",
            "used_storage_bytes",
            "remaining_storage_bytes",
            "usage_percentage",
            "files_count",
            "masked_credentials",
            "last_health_check_at",
            "last_health_status",
            "last_health_message",
            "description",
            "created_at",
            "updated_at",
        ]

    def get_provider(self, obj):
        return {
            "storageprovider_id": obj.provider.storageprovider_id,
            "name": obj.provider.name,
            "slug": obj.provider.slug,
            "adapter_code": obj.provider.adapter_code,
            "icon": obj.provider.icon,
        }

    def get_mode(self, obj):
        return {
            "storagemode_id": obj.mode.storagemode_id,
            "name": obj.mode.name,
            "slug": obj.mode.slug,
            "allow_uploads": obj.mode.allow_uploads,
            "allow_reads": obj.mode.allow_reads,
            "badge_variant": obj.mode.badge_variant,
        }

    def get_masked_credentials(self, obj):
        return obj.get_masked_credentials()


class StorageInstanceDetailSerializer(StorageInstanceListSerializer):
    pass


class StorageInstanceCreateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=100)
    prefix = serializers.CharField(max_length=30)
    provider_id = serializers.CharField(max_length=50)
    mode_id = serializers.CharField(max_length=50)
    is_active = serializers.BooleanField(default=True)
    is_public = serializers.BooleanField(default=True)
    public_base_url = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")
    priority = serializers.IntegerField(min_value=1, default=1)
    category_scope = serializers.JSONField(required=False, default=list)
    allowed_extensions = serializers.JSONField(required=False, default=list)
    allowed_mime_types = serializers.JSONField(required=False, default=list)
    max_file_size_bytes = serializers.IntegerField(min_value=1024, default=52428800)
    max_storage_bytes = serializers.IntegerField(min_value=1024, default=10737418240)
    credentials = serializers.DictField(required=True)
    description = serializers.CharField(required=False, allow_blank=True, allow_null=True, default="")

    def validate_name(self, value):
        cleaned = (value or "").strip()
        if not cleaned:
            raise serializers.ValidationError("Instance name is required.")
        return cleaned

    def validate_prefix(self, value):
        slug = (value or "").strip().lower()
        if not re.match(r"^[a-z0-9-]+$", slug):
            raise serializers.ValidationError("Prefix must contain only lowercase letters, numbers, and hyphens.")
        if StorageInstance.objects.filter(prefix=slug).exists():
            raise serializers.ValidationError("An instance with this prefix already exists.")
        return slug

    def validate_public_base_url(self, value):
        try:
            return validate_public_base_url(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc))

    def validate_provider_id(self, value):
        provider = StorageProvider.objects.filter(storageprovider_id=value).first() or StorageProvider.objects.filter(slug=value).first()
        if not provider:
            raise serializers.ValidationError("Selected storage provider not found.")
        return provider

    def validate_mode_id(self, value):
        mode = StorageMode.objects.filter(storagemode_id=value).first() or StorageMode.objects.filter(slug=value).first()
        if not mode:
            raise serializers.ValidationError("Selected storage mode not found.")
        return mode

    def validate_category_scope(self, value):
        return _normalize_str_list(value, strip_dot=False)

    def validate_allowed_extensions(self, value):
        return _normalize_str_list(value, strip_dot=True)

    def validate_allowed_mime_types(self, value):
        return _normalize_str_list(value, strip_dot=False)

    def validate(self, attrs):
        provider = attrs["provider_id"]
        creds = attrs.get("credentials") or {}
        if not isinstance(creds, dict):
            raise serializers.ValidationError({"credentials": "Credentials must be a key-value object."})

        missing_fields = []
        for field_def in provider.credential_fields or []:
            if field_def.get("required"):
                fname = field_def.get("name")
                if not str(creds.get(fname, "")).strip():
                    missing_fields.append(field_def.get("label") or fname)

        if missing_fields:
            raise serializers.ValidationError(
                {"credentials": f"Missing required credentials for {provider.name}: {', '.join(missing_fields)}."}
            )
        return attrs

    def create(self, validated_data):
        provider = validated_data.pop("provider_id")
        mode = validated_data.pop("mode_id")
        credentials = validated_data.pop("credentials", {})

        instance = StorageInstance(
            provider=provider,
            mode=mode,
            **validated_data,
        )
        instance.set_credentials(credentials)
        instance.save()
        return instance


class StorageInstanceEditSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=100, required=False)
    prefix = serializers.CharField(max_length=30, required=False)
    provider_id = serializers.CharField(max_length=50, required=False)
    mode_id = serializers.CharField(max_length=50, required=False)
    is_active = serializers.BooleanField(required=False)
    is_public = serializers.BooleanField(required=False)
    public_base_url = serializers.CharField(max_length=500, required=False, allow_blank=True)
    priority = serializers.IntegerField(min_value=1, required=False)
    category_scope = serializers.JSONField(required=False)
    allowed_extensions = serializers.JSONField(required=False)
    allowed_mime_types = serializers.JSONField(required=False)
    max_file_size_bytes = serializers.IntegerField(min_value=1024, required=False)
    max_storage_bytes = serializers.IntegerField(min_value=1024, required=False)
    credentials = serializers.DictField(required=False)
    description = serializers.CharField(required=False, allow_blank=True, allow_null=True)

    def validate_prefix(self, value):
        slug = (value or "").strip().lower()
        if not re.match(r"^[a-z0-9-]+$", slug):
            raise serializers.ValidationError("Prefix must contain only lowercase letters, numbers, and hyphens.")
        qs = StorageInstance.objects.filter(prefix=slug)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("An instance with this prefix already exists.")
        return slug

    def validate_provider_id(self, value):
        provider = StorageProvider.objects.filter(storageprovider_id=value).first() or StorageProvider.objects.filter(slug=value).first()
        if not provider:
            raise serializers.ValidationError("Selected storage provider not found.")
        return provider

    def validate_mode_id(self, value):
        mode = StorageMode.objects.filter(storagemode_id=value).first() or StorageMode.objects.filter(slug=value).first()
        if not mode:
            raise serializers.ValidationError("Selected storage mode not found.")
        return mode

    def validate_category_scope(self, value):
        return _normalize_str_list(value, strip_dot=False)

    def validate_allowed_extensions(self, value):
        return _normalize_str_list(value, strip_dot=True)

    def validate_allowed_mime_types(self, value):
        return _normalize_str_list(value, strip_dot=False)

    def validate_public_base_url(self, value):
        try:
            return validate_public_base_url(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc))

    def update(self, instance, validated_data):
        if "provider_id" in validated_data:
            instance.provider = validated_data.pop("provider_id")
        if "mode_id" in validated_data:
            instance.mode = validated_data.pop("mode_id")

        has_incoming_base_url = "public_base_url" in validated_data
        incoming_base_url = validated_data.pop("public_base_url", None)
        previous_base_url = (instance.public_base_url or "").strip().rstrip("/")
        explicit_base_override = None

        if has_incoming_base_url:
            if incoming_base_url == "":
                # Admin cleared custom base URL -> allow re-derivation from credentials
                instance.public_base_url = ""
            elif incoming_base_url != previous_base_url:
                # Admin explicitly supplied a custom CDN/bucket domain override
                explicit_base_override = incoming_base_url

        incoming_creds = validated_data.pop("credentials", None)
        if incoming_creds is not None:
            existing_creds = instance.get_credentials()
            merged_creds = dict(existing_creds)
            for k, v in incoming_creds.items():
                if k in SECRET_CREDENTIAL_FIELDS and (v is None or str(v).strip() == "" or is_masked_value(v)):
                    continue
                merged_creds[k] = v

            missing_fields = []
            for field_def in instance.provider.credential_fields or []:
                if field_def.get("required"):
                    fname = field_def.get("name")
                    if not str(merged_creds.get(fname, "")).strip():
                        missing_fields.append(field_def.get("label") or fname)
            if missing_fields:
                raise serializers.ValidationError(
                    {"credentials": f"Missing required credentials: {', '.join(missing_fields)}."}
                )

            instance.set_credentials(merged_creds)

        if explicit_base_override is not None:
            instance.public_base_url = explicit_base_override

        for field, val in validated_data.items():
            setattr(instance, field, val)

        instance.save()
        return instance


# ============================================================
# STORAGE ASSET SERIALIZERS
# ============================================================


class StorageAssetSerializer(serializers.ModelSerializer):
    instance_name = serializers.CharField(source="instance.name", read_only=True)
    provider_name = serializers.CharField(source="instance.provider.name", read_only=True)
    provider_slug = serializers.CharField(source="instance.provider.slug", read_only=True)
    mode_name = serializers.CharField(source="instance.mode.name", read_only=True)
    allow_reads = serializers.BooleanField(source="instance.mode.allow_reads", read_only=True)
    uploaded_by_email = serializers.EmailField(source="uploaded_by.email", read_only=True, default=None)
    public_url = serializers.SerializerMethodField()

    def get_public_url(self, obj):
        from storage.services import StorageService

        return StorageService.resolve_asset_public_url(obj)

    class Meta:
        model = StorageAsset
        fields = [
            "storageasset_id",
            "instance_prefix",
            "instance_name",
            "provider_name",
            "provider_slug",
            "mode_name",
            "allow_reads",
            "remote_file_key",
            "public_url",
            "file_name",
            "file_extension",
            "file_size_bytes",
            "mime_type",
            "sha256_hash",
            "metadata",
            "entity_type",
            "entity_id",
            "uploaded_by_email",
            "status",
            "created_at",
            "updated_at",
        ]


# ============================================================
# GLOBAL SECURITY CONFIG & BACKUP SERIALIZERS
# ============================================================


class GlobalStorageConfigSerializer(serializers.ModelSerializer):
    updated_by_email = serializers.EmailField(source="updated_by.email", read_only=True, default=None)

    class Meta:
        model = GlobalStorageConfig
        fields = [
            "globalconfig_id",
            "allowed_extensions",
            "blocked_extensions",
            "allowed_mime_prefixes",
            "enforce_magic_bytes",
            "reject_double_extensions",
            "max_global_file_size_mb",
            "backup_retention_days",
            "updated_by_email",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["globalconfig_id", "updated_by_email", "created_at", "updated_at"]

    def validate_allowed_extensions(self, value):
        return _normalize_str_list(value, strip_dot=True)

    def validate_blocked_extensions(self, value):
        return _normalize_str_list(value, strip_dot=True)

    def validate_allowed_mime_prefixes(self, value):
        return _normalize_str_list(value, strip_dot=False)

    def validate(self, attrs):
        allowed = set(attrs.get("allowed_extensions", self.instance.allowed_extensions if self.instance else []))
        blocked = set(attrs.get("blocked_extensions", self.instance.blocked_extensions if self.instance else []))
        overlap = sorted(allowed & blocked)
        if overlap:
            raise serializers.ValidationError(
                {
                    "non_field_errors": [
                        f"Extensions cannot appear in both allowed and blocked lists: {', '.join(overlap)}."
                    ]
                }
            )
        return attrs


class StorageBackupSerializer(serializers.ModelSerializer):
    instance_name = serializers.CharField(source="instance.name", read_only=True)
    instance_prefix = serializers.CharField(source="instance.prefix", read_only=True)
    created_by_email = serializers.EmailField(source="created_by.email", read_only=True, default=None)

    class Meta:
        model = StorageBackup
        fields = [
            "storagebackup_id",
            "instance_name",
            "instance_prefix",
            "backup_type",
            "backup_file_name",
            "total_files",
            "total_size_bytes",
            "checksum_sha256",
            "status",
            "details",
            "error_message",
            "created_by_email",
            "created_at",
        ]
