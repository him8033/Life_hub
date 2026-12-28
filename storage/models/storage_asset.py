from django.conf import settings
from django.db import models

from life_hub.utils import generate_ulid_with_prefix
from .storage_instance import StorageInstance


class StorageAsset(models.Model):
    """
    Central file registry mapping every uploaded file to its StorageInstance and owning entity.
    """

    STATUS_CHOICES = [
        ("ACTIVE", "Active"),
        ("MIGRATING", "Migrating"),
        ("ORPHANED", "Orphaned"),
        ("DELETED", "Deleted"),
    ]

    id = models.BigAutoField(primary_key=True)
    storageasset_id = models.CharField(
        max_length=50,
        unique=True,
        db_index=True,
        editable=False,
    )

    instance = models.ForeignKey(
        StorageInstance,
        on_delete=models.PROTECT,
        related_name="assets",
        db_index=True,
    )
    instance_prefix = models.CharField(max_length=30, db_index=True)

    remote_file_key = models.CharField(
        max_length=500,
        help_text="Remote path/key in S3/Supabase, Cloudinary public_id, Vimeo URI, or GDrive file ID",
    )
    public_url = models.URLField(max_length=1000, blank=True, default="")

    file_name = models.CharField(max_length=255)
    file_extension = models.CharField(max_length=20, blank=True, default="", db_index=True)
    file_size_bytes = models.BigIntegerField(default=0)
    mime_type = models.CharField(max_length=120, db_index=True)
    sha256_hash = models.CharField(max_length=64, blank=True, null=True, db_index=True)
    metadata = models.JSONField(default=dict, blank=True)

    entity_type = models.CharField(max_length=60, default="general", db_index=True)
    entity_id = models.CharField(max_length=60, default="global", db_index=True)

    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="storage_assets",
    )

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default="ACTIVE",
        db_index=True,
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "storage_asset"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["storageasset_id"]),
            models.Index(fields=["instance", "status"]),
            models.Index(fields=["instance_prefix"]),
            models.Index(fields=["entity_type", "entity_id"]),
            models.Index(fields=["file_extension"]),
            models.Index(fields=["sha256_hash"]),
            models.Index(fields=["status"]),
        ]

    def save(self, *args, **kwargs):
        if not self.storageasset_id:
            while True:
                candidate = generate_ulid_with_prefix("ast")
                if not StorageAsset.objects.filter(storageasset_id=candidate).exists():
                    self.storageasset_id = candidate
                    break
        if not self.instance_prefix and self.instance_id:
            self.instance_prefix = self.instance.prefix
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.file_name} ({self.storageasset_id}) [{self.instance_prefix}]"
