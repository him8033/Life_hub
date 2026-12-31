from django.db import migrations

from life_hub.utils import generate_ulid_with_prefix


def seed_system_settings_defaults(apps, schema_editor):
    db_alias = schema_editor.connection.alias
    GlobalSystemSetting = apps.get_model("system_settings", "GlobalSystemSetting")

    if not GlobalSystemSetting.objects.using(db_alias).exists():
        GlobalSystemSetting.objects.using(db_alias).create(
            systemsetting_id=generate_ulid_with_prefix("sys"),
            site_name="Life Hub",
            site_tagline="Unified platform for travel discovery, locations, and personal portfolios.",
            maintenance_mode=False,
            maintenance_message="We are currently performing scheduled maintenance. Please check back shortly.",
            allow_new_registrations=True,
            allow_social_login=True,
            backup_filename_prefix="lifehub_db",
            backup_retention_days=30,
            exclude_sessions_by_default=True,
            excluded_tables=[],
        )

    # Seed RBAC permissions into account app if present
    try:
        Permission = apps.get_model("account", "Permission")
        Role = apps.get_model("account", "Role")
        RolePermission = apps.get_model("account", "RolePermission")
    except LookupError:
        return

    permissions_data = [
        ("systemsetting.view", "View Global System Settings", "systemsetting", "View platform global settings"),
        ("systemsetting.edit", "Edit Global System Settings", "systemsetting", "Update platform global settings"),
        ("systemsettingitem.list", "List Custom System Settings", "systemsettingitem", "List dynamic key-value settings"),
        ("systemsettingitem.create", "Create Custom System Setting", "systemsettingitem", "Add dynamic key-value setting"),
        ("systemsettingitem.edit", "Edit Custom System Setting", "systemsettingitem", "Update dynamic key-value setting"),
        ("systemsettingitem.delete", "Delete Custom System Setting", "systemsettingitem", "Delete dynamic key-value setting"),
        ("databasebackup.view", "View Database Overview & Backups", "databasebackup", "View live database overview and backup logs"),
        ("databasebackup.create", "Download Database Backup", "databasebackup", "Export and download full database backup"),
        ("databasebackup.restore", "Restore / Clone Database Backup", "databasebackup", "Test target DB and restore or clone database backup"),
    ]

    admin_role = Role.objects.using(db_alias).filter(slug="admin").first()
    for slug, name, module, description in permissions_data:
        perm, _ = Permission.objects.using(db_alias).get_or_create(
            slug=slug,
            defaults={
                "permission_id": generate_ulid_with_prefix("perm"),
                "name": name,
                "module": module,
                "description": description,
                "is_active": True,
            },
        )
        if admin_role:
            RolePermission.objects.using(db_alias).get_or_create(
                role=admin_role,
                permission=perm,
                defaults={"rolepermission_id": generate_ulid_with_prefix("rp")},
            )


def reverse_seed_system_settings_defaults(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("system_settings", "0001_initial"),
        ("account", "0018_populate_required_variables"),
    ]

    operations = [
        migrations.RunPython(
            seed_system_settings_defaults,
            reverse_seed_system_settings_defaults,
        ),
    ]
