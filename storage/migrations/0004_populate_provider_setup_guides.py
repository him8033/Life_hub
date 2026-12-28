from django.db import migrations
from storage.provider_guides import PROVIDER_SETUP_GUIDES


def populate_setup_guides(apps, schema_editor):
    StorageProvider = apps.get_model("storage", "StorageProvider")
    for slug, guide in PROVIDER_SETUP_GUIDES.items():
        StorageProvider.objects.filter(slug=slug).update(setup_guide=guide)


def reverse_populate_setup_guides(apps, schema_editor):
    StorageProvider = apps.get_model("storage", "StorageProvider")
    StorageProvider.objects.filter(slug__in=list(PROVIDER_SETUP_GUIDES.keys())).update(setup_guide={})


class Migration(migrations.Migration):

    dependencies = [
        ("storage", "0003_storageprovider_setup_guide"),
    ]

    operations = [
        migrations.RunPython(populate_setup_guides, reverse_populate_setup_guides),
    ]
