from django.db import migrations

from life_hub.utils import generate_ulid_with_prefix
from system_settings.constants import PROJECT_VARIABLE_DEFINITIONS


def seed_project_variables(apps, schema_editor):
    db_alias = schema_editor.connection.alias
    SystemSettingItem = apps.get_model("system_settings", "SystemSettingItem")

    for entry in PROJECT_VARIABLE_DEFINITIONS:
        key = entry["key"]
        if SystemSettingItem.objects.using(db_alias).filter(key=key).exists():
            continue
        SystemSettingItem.objects.using(db_alias).create(
            settingitem_id=generate_ulid_with_prefix("ssi"),
            key=key,
            label=entry["label"],
            group=entry["group"],
            value_type=entry["value_type"],
            value=entry["default"],
            description=entry.get("description", ""),
            is_secret=False,
            is_public=True,
            is_active=True,
        )


def reverse_seed_project_variables(apps, schema_editor):
    # Preserve admin-configured variables on rollback
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("system_settings", "0008_alter_systemsettingitem_group"),
    ]

    operations = [
        migrations.RunPython(
            seed_project_variables,
            reverse_seed_project_variables,
        ),
    ]
