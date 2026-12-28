from django.db import models
from life_hub.utils import generate_ulid_with_prefix


class StorageProvider(models.Model):
    """
    Dynamic cloud storage providers (Cloudflare R2, AWS S3, Supabase, Cloudinary, Vimeo, Google Drive, etc.).
    Adding a new provider only requires inserting a record (zero schema migrations needed).
    """

    id = models.BigAutoField(primary_key=True)
    storageprovider_id = models.CharField(
        max_length=50,
        unique=True,
        db_index=True,
        editable=False,
    )

    name = models.CharField(max_length=100, db_index=True)
    slug = models.SlugField(max_length=100, unique=True, db_index=True)

    # Maps to the Python adapter class in storage/adapters/
    adapter_code = models.CharField(
        max_length=50,
        db_index=True,
        help_text="Core adapter code: 's3', 'supabase', 'cloudinary', 'vimeo', 'gdrive'",
    )

    # Dynamic credential schema rendered by the admin UI
    credential_fields = models.JSONField(
        default=list,
        blank=True,
        help_text="Schema of credential fields [{name, label, type, secret, required, placeholder, description}]",
    )

    supported_file_types = models.JSONField(
        default=list,
        blank=True,
        help_text="Default categories supported, e.g. ['image', 'video', 'document']",
    )
    setup_guide = models.JSONField(
        default=dict,
        blank=True,
        help_text="Start-to-end connectivity guide {console_url, free_tier, recommended_mode, steps: [{step, title, description}], notes: []}",
    )
    icon = models.CharField(max_length=100, blank=True, null=True)
    description = models.TextField(blank=True, null=True)
    is_active = models.BooleanField(default=True, db_index=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "storage_provider"
        ordering = ["name"]
        indexes = [
            models.Index(fields=["storageprovider_id"]),
            models.Index(fields=["slug"]),
            models.Index(fields=["adapter_code"]),
            models.Index(fields=["is_active"]),
        ]

    def save(self, *args, **kwargs):
        if not self.storageprovider_id:
            while True:
                candidate = generate_ulid_with_prefix("spr")
                if not StorageProvider.objects.filter(storageprovider_id=candidate).exists():
                    self.storageprovider_id = candidate
                    break
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.name} ({self.slug})"
