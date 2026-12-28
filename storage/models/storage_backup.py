from django.conf import settings
from django.db import models

from life_hub.utils import generate_ulid_with_prefix
from .storage_instance import StorageInstance


class StorageBackup(models.Model):
    """
    Audit log of backup exports, local ZIP restores, and instance-to-instance migrations.
    """

    OPERATION_TYPES = [
        ("EXPORT", "Local Backup Export"),
        ("RESTORE", "Backup Restore"),
        ("MIGRATION", "Instance Migration"),
    ]

    STATUS_CHOICES = [
        ("PENDING", "Pending"),
        ("COMPLETED", "Completed"),
        ("FAILED", "Failed"),
    ]

    id = models.BigAutoField(primary_key=True)
    storagebackup_id = models.CharField(
        max_length=50,
        unique=True,
        db_index=True,
        editable=False,
    )

    instance = models.ForeignKey(
        StorageInstance,
        on_delete=models.CASCADE,
        related_name="backups",
        db_index=True,
    )
    backup_type = models.CharField(max_length=20, choices=OPERATION_TYPES, default="EXPORT")
    backup_file_name = models.CharField(max_length=255)
    total_files = models.PositiveIntegerField(default=0)
    total_size_bytes = models.BigIntegerField(default=0)
    checksum_sha256 = models.CharField(max_length=64, blank=True, null=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="COMPLETED")
    details = models.JSONField(default=dict, blank=True)
    error_message = models.TextField(blank=True, null=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="storage_backups",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "storage_backup"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["storagebackup_id"]),
            models.Index(fields=["instance", "backup_type"]),
            models.Index(fields=["status"]),
        ]

    def save(self, *args, **kwargs):
        if not self.storagebackup_id:
            while True:
                candidate = generate_ulid_with_prefix("sbk")
                if not StorageBackup.objects.filter(storagebackup_id=candidate).exists():
                    self.storagebackup_id = candidate
                    break
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.backup_type} - {self.backup_file_name} ({self.status})"
