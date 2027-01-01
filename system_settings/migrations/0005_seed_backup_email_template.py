from django.db import migrations

from life_hub.utils import generate_ulid_with_prefix


def seed_backup_notification_template(apps, schema_editor):
    db_alias = schema_editor.connection.alias
    try:
        EmailTemplate = apps.get_model("account", "EmailTemplate")
    except LookupError:
        return

    defaults = {
        "name": "Database Backup Notification",
        "subject": "[{{app_name}}] DB {{operation_type}} {{status}} ({{duration_display}})",
        "body": """<h2>Database {{operation_type}} {{status}}</h2>
<p>Hello Administrator,</p>
<p>A database operation has finished on <strong>{{app_name}}</strong>.</p>
<table border="1" cellpadding="8" cellspacing="0" style="border-collapse: collapse; width: 100%; max-width: 620px;">
  <tr><td><strong>Job ID</strong></td><td>{{dbbackup_id}}</td></tr>
  <tr><td><strong>Operation</strong></td><td>{{operation_type}} ({{backup_format}})</td></tr>
  <tr><td><strong>Status</strong></td><td>{{status}}</td></tr>
  <tr><td><strong>File</strong></td><td>{{file_name}} ({{file_size_display}})</td></tr>
  <tr><td><strong>Tables / Rows</strong></td><td>{{total_tables}} table(s) • {{total_rows}} row(s)</td></tr>
  <tr><td><strong>Duration</strong></td><td>{{duration_display}}</td></tr>
  <tr><td><strong>Source DB</strong></td><td>{{source_db}}</td></tr>
  <tr><td><strong>Target DB</strong></td><td>{{target_db}}</td></tr>
  <tr><td><strong>Executed By</strong></td><td>{{executed_by}}</td></tr>
  <tr><td><strong>SHA-256</strong></td><td>{{checksum}}</td></tr>
  <tr><td><strong>Notes / Error</strong></td><td>{{error_message}}</td></tr>
</table>
<p style="margin-top: 16px;">Regards,<br>{{app_name}} System Settings</p>""",
        "description": "Sent to Backup Notification Email when database backup export, restore, or clone completes or fails.",
        "variables": [
            "app_name",
            "to_email",
            "dbbackup_id",
            "operation_type",
            "backup_format",
            "status",
            "file_name",
            "file_size_display",
            "total_tables",
            "total_rows",
            "duration_display",
            "source_db",
            "target_db",
            "executed_by",
            "checksum",
            "error_message",
        ],
        "required_variables": ["status", "operation_type", "file_name"],
        "is_active": True,
    }

    existing = EmailTemplate.objects.using(db_alias).filter(slug="database_backup_notification").first()
    if existing is None:
        EmailTemplate.objects.using(db_alias).create(
            emailtemplate_id=generate_ulid_with_prefix("emt"),
            slug="database_backup_notification",
            **defaults,
        )


def noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("system_settings", "0004_alter_databasebackuplog_backup_format"),
        ("account", "0018_populate_required_variables"),
    ]

    operations = [
        migrations.RunPython(seed_backup_notification_template, noop),
    ]
