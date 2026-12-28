from django.conf import settings
from django.db import models

from life_hub.utils import generate_ulid_with_prefix


DEFAULT_ALLOWED_EXTENSIONS = [
    "jpg",
    "jpeg",
    "png",
    "webp",
    "gif",
    "pdf",
    "mp4",
    "mov",
    "webm",
    "docx",
    "xlsx",
    "txt",
]

DEFAULT_BLOCKED_EXTENSIONS = [
    "exe",
    "bat",
    "cmd",
    "sh",
    "php",
    "phtml",
    "phar",
    "py",
    "js",
    "mjs",
    "html",
    "htm",
    "svg",
    "jsp",
    "asp",
    "aspx",
    "dll",
    "vbs",
    "ps1",
    "jar",
    "msi",
]

DEFAULT_ALLOWED_MIME_PREFIXES = [
    "image/",
    "video/",
    "application/pdf",
    "text/plain",
    "application/vnd.openxmlformats-officedocument.",
    "application/msword",
    "application/vnd.ms-excel",
]


class GlobalStorageConfig(models.Model):
    """
    Singleton system configuration for global allowed/blocked file types,
    anti-malware magic-byte inspection, and backup policies.
    """

    id = models.BigAutoField(primary_key=True)
    globalconfig_id = models.CharField(
        max_length=50,
        unique=True,
        db_index=True,
        editable=False,
    )

    allowed_extensions = models.JSONField(
        default=list,
        help_text="Global extension whitelist e.g. ['jpg', 'png', 'pdf', 'mp4']",
    )
    blocked_extensions = models.JSONField(
        default=list,
        help_text="Explicit blacklist e.g. ['exe', 'php', 'sh', 'js', 'html']",
    )
    allowed_mime_prefixes = models.JSONField(
        default=list,
        help_text="Allowed MIME type prefixes e.g. ['image/', 'video/', 'application/pdf']",
    )

    enforce_magic_bytes = models.BooleanField(
        default=True,
        help_text="Inspect binary file signatures to block renamed executables or spoofed extensions",
    )
    reject_double_extensions = models.BooleanField(
        default=True,
        help_text="Block filenames containing hidden dangerous extensions like shell.php.jpg",
    )
    max_global_file_size_mb = models.PositiveIntegerField(default=100)
    backup_retention_days = models.PositiveIntegerField(default=30)

    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="storage_config_updates",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "storage_globalconfig"
        ordering = ["id"]

    def save(self, *args, **kwargs):
        if not self.globalconfig_id:
            while True:
                candidate = generate_ulid_with_prefix("gsc")
                if not GlobalStorageConfig.objects.filter(globalconfig_id=candidate).exists():
                    self.globalconfig_id = candidate
                    break
        super().save(*args, **kwargs)

    @classmethod
    def get_settings(cls):
        """Returns the active singleton GlobalStorageConfig record, creating defaults if missing."""
        obj = cls.objects.first()
        if not obj:
            obj = cls.objects.create(
                allowed_extensions=list(DEFAULT_ALLOWED_EXTENSIONS),
                blocked_extensions=list(DEFAULT_BLOCKED_EXTENSIONS),
                allowed_mime_prefixes=list(DEFAULT_ALLOWED_MIME_PREFIXES),
                enforce_magic_bytes=True,
                reject_double_extensions=True,
                max_global_file_size_mb=100,
                backup_retention_days=30,
            )
        return obj

    def __str__(self):
        return f"Global Storage Security ({self.globalconfig_id})"
