from django.db import models
from life_hub.utils import generate_ulid_with_prefix


class StorageMode(models.Model):
    """
    Dynamic operational modes for storage instances.
    Controls upload and read permissions via database flags instead of hardcoded choices.
    """

    id = models.BigAutoField(primary_key=True)
    storagemode_id = models.CharField(
        max_length=50,
        unique=True,
        db_index=True,
        editable=False,
    )

    name = models.CharField(max_length=100, db_index=True)
    slug = models.SlugField(max_length=100, unique=True, db_index=True)

    allow_uploads = models.BooleanField(
        default=True,
        db_index=True,
        help_text="Whether new files can be uploaded to instances in this mode",
    )
    allow_reads = models.BooleanField(
        default=True,
        db_index=True,
        help_text="Whether existing files can be served/read from instances in this mode",
    )

    badge_variant = models.CharField(
        max_length=30,
        default="active",
        help_text="Semantic UI badge style: 'active', 'warning', 'pending', 'inactive', 'muted'",
    )
    description = models.TextField(blank=True, null=True)
    is_active = models.BooleanField(default=True, db_index=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "storage_mode"
        ordering = ["name"]
        indexes = [
            models.Index(fields=["storagemode_id"]),
            models.Index(fields=["slug"]),
            models.Index(fields=["allow_uploads", "allow_reads"]),
            models.Index(fields=["is_active"]),
        ]

    def save(self, *args, **kwargs):
        if not self.storagemode_id:
            while True:
                candidate = generate_ulid_with_prefix("smd")
                if not StorageMode.objects.filter(storagemode_id=candidate).exists():
                    self.storagemode_id = candidate
                    break
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.name} (Uploads: {self.allow_uploads}, Reads: {self.allow_reads})"
