import json
from typing import Any

from django.conf import settings
from django.db import models

from life_hub.utils import generate_ulid_with_prefix
from system_settings.encryption import (
    decrypt_secret_value,
    encrypt_secret_value,
    mask_secret_value,
)


class SystemSettingItem(models.Model):
    """
    Dynamic key-value configuration item allowing administrators to add or manage
    platform settings across modules without requiring schema migrations.
    """

    VALUE_TYPE_CHOICES = [
        ("string", "String"),
        ("integer", "Integer"),
        ("boolean", "Boolean"),
        ("json", "JSON"),
    ]

    GROUP_CHOICES = [
        ("general", "General"),
        ("branding", "Branding & Theme"),
        ("seo", "SEO & Meta"),
        ("social", "Social & Footer"),
        ("contact", "Contact Details"),
        ("public", "Public Storefront"),
        ("database", "Database"),
        ("security", "Security"),
        ("notifications", "Notifications"),
        ("features", "Feature Flags"),
    ]

    id = models.BigAutoField(primary_key=True)
    settingitem_id = models.CharField(
        max_length=50,
        unique=True,
        db_index=True,
        editable=False,
    )

    key = models.SlugField(
        max_length=120,
        unique=True,
        db_index=True,
        help_text="Unique dot/underscore identifier (e.g. features_enable_ai_assist)",
    )
    label = models.CharField(max_length=150)
    group = models.CharField(
        max_length=40,
        choices=GROUP_CHOICES,
        default="general",
        db_index=True,
    )
    value_type = models.CharField(
        max_length=20,
        choices=VALUE_TYPE_CHOICES,
        default="string",
    )
    value = models.TextField(blank=True, default="")
    description = models.TextField(blank=True, default="")
    is_secret = models.BooleanField(default=False)
    is_public = models.BooleanField(
        default=False,
        db_index=True,
        help_text="Expose non-secret item inside the public site-bootstrap payload for SSR pages",
    )
    is_active = models.BooleanField(default=True, db_index=True)

    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="system_setting_items_updated",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "system_setting_item"
        ordering = ["group", "key"]
        indexes = [
            models.Index(fields=["settingitem_id"]),
            models.Index(fields=["key"]),
            models.Index(fields=["group", "is_active"]),
            models.Index(fields=["is_public", "is_active"]),
        ]

    def save(self, *args, **kwargs):
        if not self.settingitem_id:
            while True:
                candidate = generate_ulid_with_prefix("ssi")
                if not SystemSettingItem.objects.filter(settingitem_id=candidate).exists():
                    self.settingitem_id = candidate
                    break
        if self.is_secret:
            self.is_public = False
        if self.is_secret and self.value:
            self.value = encrypt_secret_value(self.value)
        super().save(*args, **kwargs)
        from system_settings.services.settings_service import SystemSettingsService
        if self.key in ("common_bucket_path", "bucket_path"):
            SystemSettingsService.clear_bucket_path_cache()
        SystemSettingsService.clear_public_bootstrap_cache()

    def delete(self, *args, **kwargs):
        should_clear_bucket = self.key in ("common_bucket_path", "bucket_path")
        result = super().delete(*args, **kwargs)
        from system_settings.services.settings_service import SystemSettingsService
        if should_clear_bucket:
            SystemSettingsService.clear_bucket_path_cache()
        SystemSettingsService.clear_public_bootstrap_cache()
        return result

    def get_raw_value(self) -> str:
        """Returns raw string value (decrypted if secret)."""
        if self.is_secret and self.value:
            return decrypt_secret_value(self.value)
        return self.value

    def get_display_value(self) -> str:
        """Returns safe masked value when secret, or raw value otherwise."""
        if self.is_secret:
            raw = self.get_raw_value()
            return mask_secret_value(raw)
        return self.value

    def get_typed_value(self) -> Any:
        """Parses the stored string into its declared Python type."""
        raw = self.get_raw_value()
        if self.value_type == "boolean":
            return str(raw).strip().lower() in ("1", "true", "yes", "on")
        if self.value_type == "integer":
            try:
                return int(str(raw).strip())
            except ValueError:
                return 0
        if self.value_type == "json":
            try:
                return json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                return raw
        return raw

    def __str__(self):
        return f"{self.key} ({self.group})"
