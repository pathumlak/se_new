from django.db import migrations


def sync_permissions(apps, schema_editor):
    from core.permissions import sync_permission_registry

    sync_permission_registry(apps, schema_editor)


class Migration(migrations.Migration):
    dependencies = [("core", "0045_supplier_orders")]

    operations = [
        migrations.RunPython(sync_permissions, migrations.RunPython.noop),
    ]
