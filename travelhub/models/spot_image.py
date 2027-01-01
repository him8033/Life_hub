# travelhub/models/spot_image.py

from cloudinary.models import CloudinaryField, CloudinaryResource
from cloudinary.utils import cloudinary_url
from django.conf import settings
from django.db import models

from life_hub.utils import generate_ulid_with_prefix
from travelhub.models import TravelSpot


BUCKET_PATH_TOKENS = ("$bucket_path", "${bucket_path}")


def extract_bucket_relative_path(value) -> str | None:
    """
    Extract normalized relative path after '$bucket_path/' or '${bucket_path}/'.
    Returns None when value does not use a bucket_path template prefix.
    """
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    for token in BUCKET_PATH_TOKENS:
        if cleaned == token or cleaned.startswith(f"{token}/"):
            return cleaned[len(token):].lstrip("/")
    return None


def is_bucket_var_image_ref(value) -> bool:
    """Return True when value starts with '$bucket_path' or '${bucket_path}' token."""
    return extract_bucket_relative_path(value) is not None


def is_external_image_ref(value) -> bool:
    """Return True when value is an HTTP(S) URL, root-relative path, or $bucket_path template."""
    if not isinstance(value, str):
        return False
    cleaned = value.strip()
    return cleaned.startswith(("http://", "https://", "/")) or is_bucket_var_image_ref(cleaned)


def resolve_bucket_image_url(value: str, bucket_path: str | None = None) -> str:
    """Replace $bucket_path / ${bucket_path} prefix with common_bucket_path from System Settings."""
    rel_path = extract_bucket_relative_path(value)
    if not rel_path:
        return ""

    if bucket_path is None:
        from system_settings.services.settings_service import SystemSettingsService
        bucket_path = SystemSettingsService.get_common_bucket_path()

    base = (bucket_path or "").strip().rstrip("/")
    if not base:
        return ""
    return f"{base}/{rel_path}"


class ExternalImageValue(str):
    """String subclass providing .url so external URLs work transparently with .url callers."""

    @property
    def url(self) -> str:
        return str(self)


class ExternalAwareCloudinaryField(CloudinaryField):
    """CloudinaryField subclass that keeps hardcoded external URLs verbatim (no extension stripping)."""

    def deconstruct(self):
        # Emit base CloudinaryField path so migrations stay aligned with 0007_spotimage.
        _, _, args, kwargs = super().deconstruct()
        return self.name, "cloudinary.models.CloudinaryField", args, kwargs

    def parse_cloudinary_resource(self, value):
        if isinstance(value, str) and is_external_image_ref(value):
            return ExternalImageValue(value.strip())
        return super().parse_cloudinary_resource(value)

    def from_db_value(self, value, expression, connection, *args, **kwargs):
        if isinstance(value, str) and is_external_image_ref(value):
            return ExternalImageValue(value.strip())
        return super().from_db_value(value, expression, connection, *args, **kwargs)

    def to_python(self, value):
        if isinstance(value, ExternalImageValue):
            return value
        if isinstance(value, str) and is_external_image_ref(value):
            return ExternalImageValue(value.strip())
        return super().to_python(value)

    def get_prep_value(self, value):
        if isinstance(value, ExternalImageValue):
            return str(value)
        return super().get_prep_value(value)


class SpotImage(models.Model):
    id = models.BigAutoField(primary_key=True)

    spotimage_id = models.CharField(
        max_length=50,
        unique=True,
        editable=False,
        db_index=True,
    )

    travelspot = models.ForeignKey(
        TravelSpot,
        on_delete=models.CASCADE,
        related_name="images",
    )

    image = ExternalAwareCloudinaryField("image")

    public_id = models.CharField(
        max_length=255,
        editable=False,
    )

    caption = models.CharField(
        max_length=255,
        null=True,
        blank=True,
    )

    is_primary = models.BooleanField(default=False)
    position = models.PositiveIntegerField(default=1)
    is_active = models.BooleanField(default=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="spotimages_created",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="spotimages_updated",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["position"]
        indexes = [
            models.Index(fields=["spotimage_id"]),
            models.Index(fields=["is_primary"]),
        ]

    def save(self, *args, **kwargs):
        if not self.spotimage_id:
            while True:
                candidate = generate_ulid_with_prefix("img")
                if not SpotImage.objects.filter(spotimage_id=candidate).exists():
                    self.spotimage_id = candidate
                    break

        if not self.pk:
            last = (
                SpotImage.objects.filter(travelspot=self.travelspot, deleted_at__isnull=True)
                .order_by("-position")
                .first()
            )

            self.position = (last.position + 1) if last else 1
            if not last:
                self.is_primary = True

        super().save(*args, **kwargs)

    def _extract_raw_image_ref(self) -> str:
        val = self.image
        if not val:
            return ""
        if isinstance(val, ExternalImageValue):
            return str(val).strip()
        if isinstance(val, CloudinaryResource):
            raw = str(val.public_id or "").strip()
            if raw and val.format and not raw.endswith(f".{val.format}"):
                raw = f"{raw}.{val.format}"
            return raw
        return str(val).strip()

    def get_image_url(self, bucket_path: str | None = None) -> str:
        """Resolve $bucket_path template URLs, hardcoded direct URLs, or Cloudinary delivery URLs."""
        raw_image = self._extract_raw_image_ref()
        if is_bucket_var_image_ref(raw_image):
            return resolve_bucket_image_url(raw_image, bucket_path=bucket_path)
        if is_external_image_ref(raw_image):
            return raw_image

        raw_public_id = (self.public_id or "").strip()
        if is_bucket_var_image_ref(raw_public_id):
            return resolve_bucket_image_url(raw_public_id, bucket_path=bucket_path)
        if is_external_image_ref(raw_public_id):
            return raw_public_id

        cloud_target = ""
        if raw_public_id:
            cloud_target = raw_public_id[4:] if raw_public_id.startswith("cld/") else raw_public_id
        elif raw_image:
            cloud_target = raw_image[4:] if raw_image.startswith("cld/") else raw_image

        if not cloud_target:
            return ""

        url, _ = cloudinary_url(
            cloud_target,
            quality="auto",
            fetch_format="auto",
        )
        if url:
            return url

        if hasattr(self.image, "url") and self.image.url:
            return self.image.url
        return raw_image
