from django.db import migrations


def populate_template_variables(apps, schema_editor):
    EmailTemplate = apps.get_model('account', 'EmailTemplate')

    template_configs = {
        "email_verification": {
            "variables": ["user_name", "otp_code", "expiry_minutes", "app_name", "to_email"],
            "required_variables": ["otp_code"],
        },
        "forgot_password": {
            "variables": ["user_name", "otp_code", "expiry_minutes", "app_name", "to_email"],
            "required_variables": ["otp_code"],
        },
        "login": {
            "variables": ["user_name", "otp_code", "expiry_minutes", "app_name", "to_email"],
            "required_variables": ["otp_code"],
        },
        "verification_email": {
            "variables": ["user_name", "verification_link", "app_name", "to_email"],
            "required_variables": ["verification_link"],
        },
        "password_reset_email": {
            "variables": ["user_name", "reset_link", "app_name", "to_email"],
            "required_variables": ["reset_link"],
        },
        "welcome_email": {
            "variables": ["user_name", "app_name", "to_email"],
            "required_variables": [],
        },
        "admin_user_welcome": {
            "variables": ["user_name", "to_email", "password", "app_name"],
            "required_variables": ["password"],
        },
        "user_edit_notification": {
            "variables": ["user_name", "changes_html", "changed_by", "app_name", "to_email"],
            "required_variables": ["changes_html"],
        },
        "status_change_notification": {
            "variables": ["user_name", "old_status", "new_status", "reason", "changed_by", "app_name", "to_email"],
            "required_variables": ["new_status"],
        },
        "account_delete_notification": {
            "variables": ["user_name", "reason", "changed_by", "app_name", "to_email"],
            "required_variables": [],
        },
    }

    for slug, cfg in template_configs.items():
        EmailTemplate.objects.filter(slug=slug).update(
            variables=cfg["variables"],
            required_variables=cfg["required_variables"],
        )


def noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('account', '0017_emailtemplate_required_variables'),
    ]

    operations = [
        migrations.RunPython(populate_template_variables, noop),
    ]
