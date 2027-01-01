from django.conf import settings
from django.db import models

from life_hub.utils import generate_ulid_with_prefix


class DatabaseBackupLog(models.Model):
    """
    Audit history for database backup exports, target-DB restores, and direct clones.
    Never stores raw database passwords or secret query parameters.
    """

    OPERATION_TYPES = [
        ("EXPORT", "Backup Export"),
        ("RESTORE", "Restore to Target DB"),
        ("CLONE", "Direct DB Clone"),
        ("CLI_EXPORT", "CLI Backup Export"),
        ("CLI_RESTORE", "CLI Backup Restore"),
    ]

    BACKUP_FORMATS = [
        ("ZIP_COPY", "Portable ZIP Archive (CSV + Manifest)"),
        ("SQL_DUMP", "Portable SQL Script (.sql)"),
        ("PG_DUMP", "PostgreSQL Custom Dump"),
    ]

    STATUS_CHOICES = [
        ("PENDING", "Pending"),
        ("COMPLETED", "Completed"),
        ("FAILED", "Failed"),
    ]

    id = models.BigAutoField(primary_key=True)
    dbbackup_id = models.CharField(
        max_length=50,
        unique=True,
        db_index=True,
        editable=False,
    )

    operation_type = models.CharField(
        max_length=20,
        choices=OPERATION_TYPES,
        default="EXPORT",
        db_index=True,
    )
    backup_format = models.CharField(
        max_length=20,
        choices=BACKUP_FORMATS,
        default="ZIP_COPY",
    )
    file_name = models.CharField(max_length=255)
    file_size_bytes = models.BigIntegerField(default=0)
    total_tables = models.PositiveIntegerField(default=0)
    total_rows = models.BigIntegerField(default=0)
    checksum_sha256 = models.CharField(max_length=64, blank=True, null=True)

    source_db_display = models.CharField(max_length=255, blank=True, default="")
    target_db_display = models.CharField(max_length=255, blank=True, default="")

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default="COMPLETED",
        db_index=True,
    )
    details = models.JSONField(default=dict, blank=True)
    error_message = models.TextField(blank=True, null=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="database_backup_logs",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "system_database_backup_log"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["dbbackup_id"]),
            models.Index(fields=["operation_type", "status"]),
            models.Index(fields=["created_at"]),
        ]

    def save(self, *args, **kwargs):
        if not self.dbbackup_id:
            while True:
                candidate = generate_ulid_with_prefix("dbb")
                if not DatabaseBackupLog.objects.filter(dbbackup_id=candidate).exists():
                    self.dbbackup_id = candidate
                    break
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.operation_type} - {self.file_name} ({self.status})"
