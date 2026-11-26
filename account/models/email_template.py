from django.db import models
from life_hub.utils import generate_ulid_with_prefix


class EmailTemplate(models.Model):
    """
    Dynamic email template configuration.
    Allows administrators to configure subject, body (HTML), sender, CC, BCC,
    and reply-to fields for all application emails with placeholder substitution.
    """
    id = models.BigAutoField(primary_key=True)

    emailtemplate_id = models.CharField(
        max_length=50,
        unique=True,
        db_index=True,
        editable=False
    )

    name = models.CharField(
        max_length=150,
        db_index=True,
        help_text="Human readable name of the email template"
    )

    slug = models.SlugField(
        max_length=100,
        unique=True,
        db_index=True,
        help_text="Unique identifier key used by code to resolve template"
    )

    subject = models.CharField(
        max_length=255,
        help_text="Email subject line with optional {{placeholder}} tags"
    )

    body = models.TextField(
        help_text="Email body (HTML supported) with {{placeholder}} tags"
    )

    from_email = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="Custom sender email; defaults to system EMAIL_FROM if empty"
    )

    cc = models.TextField(
        blank=True,
        null=True,
        help_text="Comma-separated CC email addresses"
    )

    bcc = models.TextField(
        blank=True,
        null=True,
        help_text="Comma-separated BCC email addresses"
    )

    reply_to = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="Reply-to email address"
    )

    description = models.TextField(
        blank=True,
        null=True,
        help_text="Description of when and where this email is triggered"
    )

    variables = models.JSONField(
        default=list,
        blank=True,
        help_text="List of available variable placeholders (e.g. ['otp_code', 'user_name'])"
    )

    required_variables = models.JSONField(
        default=list,
        blank=True,
        help_text="List of mandatory variable placeholders that must be present in the template"
    )

    is_active = models.BooleanField(
        default=True,
        db_index=True,
        help_text="If inactive, the system falls back to default built-in template"
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'account_emailtemplate'
        indexes = [
            models.Index(fields=['emailtemplate_id']),
            models.Index(fields=['slug']),
            models.Index(fields=['is_active']),
        ]
        ordering = ['name']

    def save(self, *args, **kwargs):
        if not self.emailtemplate_id:
            while True:
                candidate = generate_ulid_with_prefix("emt")
                if not EmailTemplate.objects.filter(emailtemplate_id=candidate).exists():
                    self.emailtemplate_id = candidate
                    break
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.name} ({self.slug})"
