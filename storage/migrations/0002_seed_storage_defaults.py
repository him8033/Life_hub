from django.db import migrations
from life_hub.utils import generate_ulid_with_prefix
from storage.models.global_config import (
    DEFAULT_ALLOWED_EXTENSIONS,
    DEFAULT_ALLOWED_MIME_PREFIXES,
    DEFAULT_BLOCKED_EXTENSIONS,
)


def seed_storage_defaults(apps, schema_editor):
    StorageProvider = apps.get_model("storage", "StorageProvider")
    StorageMode = apps.get_model("storage", "StorageMode")
    GlobalStorageConfig = apps.get_model("storage", "GlobalStorageConfig")

    providers_data = [
        {
            "name": "Cloudflare R2",
            "slug": "cloudflare_r2",
            "adapter_code": "s3",
            "icon": "FiCloud",
            "supported_file_types": ["image", "document", "video"],
            "description": "S3-compatible object storage with zero egress bandwidth fees.",
            "credential_fields": [
                {"name": "endpoint_url", "label": "R2 S3 Endpoint URL", "type": "url", "secret": False, "required": True, "placeholder": "https://<account_id>.r2.cloudflarestorage.com"},
                {"name": "bucket_name", "label": "Bucket Name", "type": "text", "secret": False, "required": True, "placeholder": "life-hub-media"},
                {"name": "access_key", "label": "Access Key ID", "type": "password", "secret": True, "required": True, "placeholder": "R2 Access Key ID"},
                {"name": "secret_key", "label": "Secret Access Key", "type": "password", "secret": True, "required": True, "placeholder": "R2 Secret Access Key"},
                {"name": "public_domain", "label": "Public Custom Domain", "type": "url", "secret": False, "required": False, "placeholder": "https://cdn.example.com"},
                {"name": "region", "label": "Region", "type": "text", "secret": False, "required": False, "placeholder": "auto"},
            ],
        },
        {
            "name": "AWS S3",
            "slug": "aws_s3",
            "adapter_code": "s3",
            "icon": "FiHardDrive",
            "supported_file_types": ["image", "document", "video"],
            "description": "Amazon Simple Storage Service (S3) bucket.",
            "credential_fields": [
                {"name": "bucket_name", "label": "Bucket Name", "type": "text", "secret": False, "required": True, "placeholder": "my-s3-bucket"},
                {"name": "region", "label": "AWS Region", "type": "text", "secret": False, "required": True, "placeholder": "ap-south-1"},
                {"name": "access_key", "label": "AWS Access Key ID", "type": "password", "secret": True, "required": True, "placeholder": "AKIA..."},
                {"name": "secret_key", "label": "AWS Secret Access Key", "type": "password", "secret": True, "required": True, "placeholder": "AWS Secret Key"},
                {"name": "public_domain", "label": "CloudFront / Custom Domain", "type": "url", "secret": False, "required": False, "placeholder": "https://d123.cloudfront.net"},
                {"name": "endpoint_url", "label": "Custom Endpoint URL (Optional)", "type": "url", "secret": False, "required": False, "placeholder": "Optional S3-compatible URL"},
            ],
        },
        {
            "name": "Supabase Storage",
            "slug": "supabase",
            "adapter_code": "supabase",
            "icon": "FiDatabase",
            "supported_file_types": ["image", "document", "video"],
            "description": "Supabase project storage bucket via REST or S3 gateway.",
            "credential_fields": [
                {"name": "supabase_url", "label": "Supabase Project URL", "type": "url", "secret": False, "required": True, "placeholder": "https://<project-ref>.supabase.co"},
                {"name": "bucket_name", "label": "Bucket Name", "type": "text", "secret": False, "required": True, "placeholder": "public-assets"},
                {"name": "service_role_key", "label": "Service Role / Secret Key", "type": "password", "secret": True, "required": True, "placeholder": "eyJhbG..."},
                {"name": "public_domain", "label": "Custom CDN Domain (Optional)", "type": "url", "secret": False, "required": False, "placeholder": "https://cdn.example.com"},
            ],
        },
        {
            "name": "Cloudinary",
            "slug": "cloudinary",
            "adapter_code": "cloudinary",
            "icon": "FiImage",
            "supported_file_types": ["image", "video", "document"],
            "description": "Cloudinary media cloud supporting on-the-fly transformations.",
            "credential_fields": [
                {"name": "cloud_name", "label": "Cloud Name", "type": "text", "secret": False, "required": True, "placeholder": "my-cloud-name"},
                {"name": "api_key", "label": "API Key", "type": "password", "secret": True, "required": True, "placeholder": "Cloudinary API Key"},
                {"name": "api_secret", "label": "API Secret", "type": "password", "secret": True, "required": True, "placeholder": "Cloudinary API Secret"},
                {"name": "folder", "label": "Base Folder (Optional)", "type": "text", "secret": False, "required": False, "placeholder": "lifehub"},
            ],
        },
        {
            "name": "Vimeo",
            "slug": "vimeo",
            "adapter_code": "vimeo",
            "icon": "FiVideo",
            "supported_file_types": ["video"],
            "description": "Dedicated Vimeo video hosting and adaptive player streaming.",
            "credential_fields": [
                {"name": "access_token", "label": "Vimeo Personal Access Token", "type": "password", "secret": True, "required": True, "placeholder": "Token with upload & delete scopes"},
                {"name": "client_id", "label": "Client ID (Optional)", "type": "text", "secret": False, "required": False, "placeholder": "Vimeo App Client ID"},
                {"name": "client_secret", "label": "Client Secret (Optional)", "type": "password", "secret": True, "required": False, "placeholder": "Vimeo App Client Secret"},
            ],
        },
        {
            "name": "Google Drive",
            "slug": "google_drive",
            "adapter_code": "gdrive",
            "icon": "FiFolder",
            "supported_file_types": ["document", "image", "video"],
            "description": "Google Drive folder storage authenticated via Service Account JSON.",
            "credential_fields": [
                {"name": "folder_id", "label": "Drive Folder ID", "type": "text", "secret": False, "required": True, "placeholder": "1AbCdEfGhIjKlMnOpQrStUvWxYz"},
                {"name": "service_account_json", "label": "Service Account JSON Key", "type": "textarea", "secret": True, "required": True, "placeholder": "{\"type\": \"service_account\", ...}"},
            ],
        },
        {
            "name": "Backblaze B2",
            "slug": "backblaze_b2",
            "adapter_code": "s3",
            "icon": "FiServer",
            "supported_file_types": ["image", "document", "video"],
            "description": "Backblaze B2 S3-compatible object storage.",
            "credential_fields": [
                {"name": "endpoint_url", "label": "B2 S3 Endpoint URL", "type": "url", "secret": False, "required": True, "placeholder": "https://s3.us-west-004.backblazeb2.com"},
                {"name": "bucket_name", "label": "Bucket Name", "type": "text", "secret": False, "required": True, "placeholder": "my-b2-bucket"},
                {"name": "region", "label": "Region", "type": "text", "secret": False, "required": True, "placeholder": "us-west-004"},
                {"name": "access_key", "label": "Key ID", "type": "password", "secret": True, "required": True, "placeholder": "Backblaze Key ID"},
                {"name": "secret_key", "label": "Application Key", "type": "password", "secret": True, "required": True, "placeholder": "Backblaze Application Key"},
                {"name": "public_domain", "label": "Friendly / CDN URL (Optional)", "type": "url", "secret": False, "required": False, "placeholder": "https://f004.backblazeb2.com/file/my-b2-bucket"},
            ],
        },
        {
            "name": "Local Disk",
            "slug": "local_disk",
            "adapter_code": "local",
            "icon": "FiHardDrive",
            "supported_file_types": ["image", "document", "video"],
            "description": "Server local filesystem storage for development, staging, or offline archives.",
            "credential_fields": [
                {"name": "base_dir", "label": "Local Subfolder", "type": "text", "secret": False, "required": False, "placeholder": "storage_local"},
                {"name": "public_base_url", "label": "Public Base URL", "type": "text", "secret": False, "required": False, "placeholder": "/media/storage_local"},
            ],
        },
    ]

    for p in providers_data:
        StorageProvider.objects.update_or_create(
            slug=p["slug"],
            defaults={
                "storageprovider_id": generate_ulid_with_prefix("spr"),
                "name": p["name"],
                "adapter_code": p["adapter_code"],
                "icon": p["icon"],
                "supported_file_types": p["supported_file_types"],
                "credential_fields": p["credential_fields"],
                "description": p["description"],
                "is_active": True,
            },
        )

    modes_data = [
        {
            "name": "Read & Write",
            "slug": "read_write",
            "allow_uploads": True,
            "allow_reads": True,
            "badge_variant": "active",
            "description": "Active instance accepting new uploads and serving existing files.",
        },
        {
            "name": "Read Only",
            "slug": "read_only",
            "allow_uploads": False,
            "allow_reads": True,
            "badge_variant": "warning",
            "description": "Draining or full instance: new uploads are blocked while existing files remain readable.",
        },
        {
            "name": "Maintenance",
            "slug": "maintenance",
            "allow_uploads": False,
            "allow_reads": True,
            "badge_variant": "pending",
            "description": "Uploads paused for maintenance or migration; existing files remain readable.",
        },
        {
            "name": "Disabled",
            "slug": "disabled",
            "allow_uploads": False,
            "allow_reads": False,
            "badge_variant": "inactive",
            "description": "Instance turned off: both uploads and reads are blocked.",
        },
    ]

    for m in modes_data:
        StorageMode.objects.update_or_create(
            slug=m["slug"],
            defaults={
                "storagemode_id": generate_ulid_with_prefix("smd"),
                "name": m["name"],
                "allow_uploads": m["allow_uploads"],
                "allow_reads": m["allow_reads"],
                "badge_variant": m["badge_variant"],
                "description": m["description"],
                "is_active": True,
            },
        )

    if not GlobalStorageConfig.objects.exists():
        GlobalStorageConfig.objects.create(
            globalconfig_id=generate_ulid_with_prefix("gsc"),
            allowed_extensions=list(DEFAULT_ALLOWED_EXTENSIONS),
            blocked_extensions=list(DEFAULT_BLOCKED_EXTENSIONS),
            allowed_mime_prefixes=list(DEFAULT_ALLOWED_MIME_PREFIXES),
            enforce_magic_bytes=True,
            reject_double_extensions=True,
            max_global_file_size_mb=100,
            backup_retention_days=30,
        )

    # Seed RBAC permissions into account app if present
    try:
        Permission = apps.get_model("account", "Permission")
        Role = apps.get_model("account", "Role")
        RolePermission = apps.get_model("account", "RolePermission")
    except LookupError:
        return

    permissions_data = [
        ("storageprovider.list", "List Storage Providers", "storageprovider", "List storage platforms"),
        ("storageprovider.create", "Create Storage Provider", "storageprovider", "Add storage platform"),
        ("storageprovider.edit", "Edit Storage Provider", "storageprovider", "Edit storage platform"),
        ("storagemode.list", "List Storage Modes", "storagemode", "List storage modes"),
        ("storagemode.create", "Create Storage Mode", "storagemode", "Add storage mode"),
        ("storagemode.edit", "Edit Storage Mode", "storagemode", "Edit storage mode"),
        ("storageinstance.list", "List Storage Instances", "storageinstance", "List configured storage instances"),
        ("storageinstance.view", "View Storage Instance", "storageinstance", "View storage instance details"),
        ("storageinstance.create", "Create Storage Instance", "storageinstance", "Connect new storage instance"),
        ("storageinstance.edit", "Edit Storage Instance", "storageinstance", "Edit storage instance settings"),
        ("storageinstance.delete", "Delete Storage Instance", "storageinstance", "Remove storage instance"),
        ("storageasset.list", "List Storage Assets", "storageasset", "List registered media assets"),
        ("storageasset.view", "View Storage Asset", "storageasset", "View storage asset details"),
        ("storageasset.create", "Upload Storage Asset", "storageasset", "Upload files via storage hub"),
        ("storageasset.delete", "Delete Storage Asset", "storageasset", "Delete storage asset"),
        ("storageconfig.view", "View Storage Security Config", "storageconfig", "View global storage security settings"),
        ("storageconfig.edit", "Edit Storage Security Config", "storageconfig", "Update global file security rules"),
        ("storagebackup.list", "List Storage Backups", "storagebackup", "List storage backups and migration logs"),
        ("storagebackup.create", "Execute Backup / Restore / Migrate", "storagebackup", "Export ZIP backups, restore ZIPs, and migrate instances"),
    ]

    admin_role = Role.objects.filter(slug="admin").first()
    for slug, name, module, description in permissions_data:
        perm, _ = Permission.objects.get_or_create(
            slug=slug,
            defaults={
                "permission_id": generate_ulid_with_prefix("perm"),
                "name": name,
                "module": module,
                "description": description,
                "is_active": True,
            },
        )
        if admin_role:
            RolePermission.objects.get_or_create(
                role=admin_role,
                permission=perm,
                defaults={"rolepermission_id": generate_ulid_with_prefix("rp")},
            )


def reverse_seed_storage_defaults(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("storage", "0001_initial"),
        ("account", "0018_populate_required_variables"),
    ]

    operations = [
        migrations.RunPython(seed_storage_defaults, reverse_seed_storage_defaults),
    ]
