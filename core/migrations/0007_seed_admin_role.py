from django.db import migrations


def seed(apps, schema_editor):
    UserRole = apps.get_model("core", "UserRole")
    UserRole.objects.get_or_create(username="admin", defaults={"role": "admin"})


class Migration(migrations.Migration):
    dependencies = [("core", "0006_userrole")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
