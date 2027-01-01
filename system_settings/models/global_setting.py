from django.conf import settings
from django.db import models

from life_hub.utils import generate_ulid_with_prefix


class GlobalSystemSetting(models.Model):
    """
    Singleton platform-wide configuration for general site metadata,
    maintenance controls, user access toggles, and database backup defaults.
    """

    id = models.BigAutoField(primary_key=True)
    systemsetting_id = models.CharField(
        max_length=50,
        unique=True,
        db_index=True,
        editable=False,
    )

    # Platform Identity & Contact
    site_name = models.CharField(max_length=120, default="Life Hub")
    site_tagline = models.CharField(
        max_length=255,
        default="Unified platform for travel discovery, locations, and personal portfolios.",
        blank=True,
    )
    support_email = models.EmailField(blank=True, default="")
    contact_email = models.EmailField(blank=True, default="")

    # Maintenance & Access Controls
    maintenance_mode = models.BooleanField(default=False)
    maintenance_message = models.TextField(
        blank=True,
        default="We are currently performing scheduled maintenance. Please check back shortly.",
    )
    allow_new_registrations = models.BooleanField(default=True)
    allow_social_login = models.BooleanField(default=True)

    # Database Backup Defaults
    backup_filename_prefix = models.SlugField(
        max_length=50,
        default="lifehub_db",
        help_text="Filename prefix used when generating downloadable database backup archives",
    )
    backup_retention_days = models.PositiveIntegerField(
        default=30,
        help_text="Recommended retention period (in days) displayed in audit policy reminders",
    )
    exclude_sessions_by_default = models.BooleanField(
        default=True,
        help_text="Skip transient django_session rows by default when downloading backups",
    )
    excluded_tables = models.JSONField(
        default=list,
        blank=True,
        help_text="Optional list of table names to omit during backup exports",
    )
    backup_notify_email = models.EmailField(
        blank=True,
        default="",
        help_text="Optional administrator email for backup/restore summary notifications",
    )
    backup_status_poll_interval_seconds = models.PositiveIntegerField(
        default=10,
        help_text="Polling interval (in seconds) for checking background database restore/clone job status",
    )

    # Media & Storage Path Variables
    common_bucket_path = models.CharField(
        max_length=500,
        blank=True,
        default="",
        help_text="Common base bucket or CDN URL substituted when image URLs use the $bucket_path variable",
    )

    # Branding, Typography & Extensible Theme Configuration
    logo_url = models.CharField(
        max_length=500,
        blank=True,
        default="",
        help_text="Primary (light mode) logo URL or $bucket_path/<relative-path> reference",
    )
    dark_logo_url = models.CharField(
        max_length=500,
        blank=True,
        default="",
        help_text="Optional dark mode logo URL or $bucket_path/<relative-path> reference",
    )
    favicon_url = models.CharField(
        max_length=500,
        blank=True,
        default="",
        help_text="Optional site favicon URL or $bucket_path/<relative-path> reference",
    )
    font_key = models.CharField(
        max_length=40,
        default="assistant",
        help_text="Selected curated primary sans-serif font key",
    )
    editorial_font_key = models.CharField(
        max_length=40,
        default="instrument_serif",
        help_text="Selected curated editorial/display accent font key",
    )
    theme_config = models.JSONField(
        default=dict,
        blank=True,
        help_text="Extensible theme tokens (light/dark color palettes, radius, and future design variables)",
    )

    # Cached Public API Snapshot (served via Next.js SSR cache with zero client API calls)
    public_home_summary_cache = models.JSONField(
        default=dict,
        blank=True,
        help_text="Stored snapshot of public home-summary payload refreshed on settings save or manual sync",
    )
    public_snapshot_updated_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp when public_home_summary_cache was last refreshed",
    )

    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="system_setting_updates",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "system_global_setting"
        verbose_name = "Global System Setting"
        verbose_name_plural = "Global System Settings"

    def save(self, *args, **kwargs):
        if not self.systemsetting_id:
            while True:
                candidate = generate_ulid_with_prefix("sys")
                if not GlobalSystemSetting.objects.filter(systemsetting_id=candidate).exists():
                    self.systemsetting_id = candidate
                    break
        super().save(*args, **kwargs)
        from system_settings.services.settings_service import SystemSettingsService
        SystemSettingsService.clear_bucket_path_cache()
        SystemSettingsService.clear_public_bootstrap_cache()

    @classmethod
    def get_solo(cls) -> "GlobalSystemSetting":
        """Returns the singleton configuration row, creating defaults if missing."""
        obj = cls.objects.order_by("id").first()
        if obj is None:
            obj = cls.objects.create()
        return obj

    def __str__(self):
        return f"GlobalSystemSetting ({self.site_name})"
