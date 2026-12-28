from django.db import models

from life_hub.utils import generate_ulid_with_prefix
from storage.encryption import (
    ENCRYPTION_PREFIX,
    decrypt_credentials,
    encrypt_credentials,
    mask_credentials,
)
from storage.url_helper import (
    derive_public_base_url,
    is_bucket_prefix_adapter,
    is_path_based_adapter,
    join_public_base_url,
    validate_public_base_url,
)
from .storage_mode import StorageMode
from .storage_provider import StorageProvider


class StorageInstance(models.Model):
    """
    Connected cloud storage instance (Cloudflare R2, S3, Supabase, Cloudinary, Vimeo, Google Drive).
    API keys and secrets are always stored encrypted at rest via Fernet.
    """

    HEALTH_STATUS_CHOICES = [
        ("HEALTHY", "Healthy"),
        ("ERROR", "Error"),
        ("UNKNOWN", "Unknown"),
    ]

    id = models.BigAutoField(primary_key=True)
    storageinstance_id = models.CharField(
        max_length=50,
        unique=True,
        db_index=True,
        editable=False,
    )

    name = models.CharField(max_length=100, db_index=True)
    prefix = models.SlugField(
        max_length=30,
        unique=True,
        db_index=True,
        help_text="Unique routing identifier prepended to remote keys (e.g., r2-main, cld-1)",
    )

    provider = models.ForeignKey(
        StorageProvider,
        on_delete=models.PROTECT,
        related_name="instances",
        db_index=True,
    )
    mode = models.ForeignKey(
        StorageMode,
        on_delete=models.PROTECT,
        related_name="instances",
        db_index=True,
    )

    is_active = models.BooleanField(default=True, db_index=True)
    is_public = models.BooleanField(
        default=True,
        help_text="If false, reads generate pre-signed or restricted access URLs where supported",
    )
    public_base_url = models.CharField(
        max_length=500,
        blank=True,
        default="",
        help_text="Non-secret runtime read URL prefix (e.g. https://<proj>.supabase.co/storage/v1/object/public/LifeHub or custom CDN)",
    )
    priority = models.PositiveIntegerField(
        default=1,
        db_index=True,
        help_text="1 = highest preference; higher numbers used as fallback or next tier",
    )

    # Category & File-Type Routing Rules
    category_scope = models.JSONField(
        default=list,
        blank=True,
        help_text="Allowed entity types e.g. ['travel_spot', 'user_profile']; empty means all",
    )
    allowed_extensions = models.JSONField(
        default=list,
        blank=True,
        help_text="Allowed file extensions e.g. ['jpg', 'png', 'pdf']; empty inherits global rules",
    )
    allowed_mime_types = models.JSONField(
        default=list,
        blank=True,
        help_text="Allowed MIME patterns e.g. ['image/*', 'application/pdf']; empty inherits global rules",
    )

    # Capacity & Usage Tracking
    max_file_size_bytes = models.BigIntegerField(
        default=52428800,
        help_text="Max single file size in bytes (default: 50 MB)",
    )
    max_storage_bytes = models.BigIntegerField(
        default=10737418240,
        help_text="Max instance capacity in bytes (default: 10 GB)",
    )
    used_storage_bytes = models.BigIntegerField(default=0)
    files_count = models.PositiveIntegerField(default=0)

    # Encrypted Credentials Payload (Fernet enc_v1:...)
    credentials_encrypted = models.TextField(
        blank=True,
        default="",
        help_text="Fernet-encrypted JSON credentials. Never stores plaintext secrets.",
    )

    # Health Tracking
    last_health_check_at = models.DateTimeField(blank=True, null=True)
    last_health_status = models.CharField(
        max_length=20,
        choices=HEALTH_STATUS_CHOICES,
        default="UNKNOWN",
    )
    last_health_message = models.TextField(blank=True, null=True)

    description = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "storage_instance"
        ordering = ["priority", "used_storage_bytes", "name"]
        indexes = [
            models.Index(fields=["storageinstance_id"]),
            models.Index(fields=["prefix"]),
            models.Index(fields=["provider", "is_active"]),
            models.Index(fields=["mode", "is_active"]),
            models.Index(fields=["priority"]),
        ]

    def save(self, *args, **kwargs):
        if not self.storageinstance_id:
            while True:
                candidate = generate_ulid_with_prefix("spi")
                if not StorageInstance.objects.filter(storageinstance_id=candidate).exists():
                    self.storageinstance_id = candidate
                    break

        if self.credentials_encrypted and not self.credentials_encrypted.startswith(ENCRYPTION_PREFIX):
            raise ValueError(
                "Plaintext credentials cannot be stored directly; call set_credentials() before saving."
            )

        self.public_base_url = validate_public_base_url(self.public_base_url)
        if not self.public_base_url and self.credentials_encrypted and self.provider_id:
            try:
                derived = derive_public_base_url(self.provider.adapter_code, self.get_credentials())
                if derived:
                    self.public_base_url = derived
            except Exception:
                pass

        super().save(*args, **kwargs)

    def set_credentials(self, credentials: dict, sync_base_url: bool = True) -> None:
        """
        Encrypts credentials and keeps `public_base_url` in sync unless a custom override is set.
        """
        prev_derived = ""
        if sync_base_url and self.provider_id and self.credentials_encrypted:
            try:
                prev_derived = derive_public_base_url(
                    self.provider.adapter_code,
                    decrypt_credentials(self.credentials_encrypted),
                )
            except Exception:
                prev_derived = ""

        clean_creds = credentials or {}
        self.credentials_encrypted = encrypt_credentials(clean_creds)

        if sync_base_url and self.provider_id:
            next_derived = derive_public_base_url(self.provider.adapter_code, clean_creds)
            current_base = (self.public_base_url or "").strip().rstrip("/")
            if not current_base or (prev_derived and current_base == prev_derived):
                self.public_base_url = next_derived

    @property
    def is_path_based(self) -> bool:
        return bool(self.provider_id and is_path_based_adapter(self.provider.adapter_code))

    def resolve_public_url(self, remote_file_key: str) -> str:
        """
        Composes the runtime public URL from `public_base_url` + relative `remote_file_key`
        without decrypting credentials on bucket-prefix providers.
        """
        adapter_code = self.provider.adapter_code if self.provider_id else ""
        base = (self.public_base_url or "").strip().rstrip("/")
        if not base and self.credentials_encrypted:
            base = derive_public_base_url(adapter_code, self.get_credentials())
        if is_bucket_prefix_adapter(adapter_code) and base:
            return join_public_base_url(base, remote_file_key)
        return ""

    def get_credentials(self) -> dict:
        """Decrypts and returns credentials dictionary."""
        if not self.credentials_encrypted:
            return {}
        return decrypt_credentials(self.credentials_encrypted)

    def get_masked_credentials(self) -> dict:
        """Returns credentials with secret keys masked for safe API exposure."""
        try:
            return mask_credentials(self.get_credentials())
        except Exception:
            return {}

    @property
    def usage_percentage(self) -> float:
        if not self.max_storage_bytes or self.max_storage_bytes <= 0:
            return 0.0
        return round(min(100.0, (self.used_storage_bytes / self.max_storage_bytes) * 100), 2)

    @property
    def remaining_storage_bytes(self) -> int:
        return max(0, self.max_storage_bytes - self.used_storage_bytes)

    def __str__(self):
        return f"{self.name} ({self.prefix}) [{self.provider.name}] [{self.mode.name}]"
