from django.db import migrations
from storage.provider_guides import PROVIDER_SETUP_GUIDES


def refresh_provider_guides(apps, schema_editor):
    StorageProvider = apps.get_model("storage", "StorageProvider")
    for slug, guide in PROVIDER_SETUP_GUIDES.items():
        StorageProvider.objects.filter(slug=slug).update(setup_guide=guide)


class Migration(migrations.Migration):

    dependencies = [
        ("storage", "0004_populate_provider_setup_guides"),
    ]

    operations = [
        migrations.RunPython(refresh_provider_guides, migrations.RunPython.noop),
    ]
