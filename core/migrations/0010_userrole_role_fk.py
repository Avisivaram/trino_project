import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0009_migrate_roles")]

    operations = [
        migrations.RemoveField(model_name="userrole", name="role"),
        migrations.RenameField(model_name="userrole", old_name="role_fk", new_name="role"),
        migrations.AlterField(
            model_name="userrole",
            name="role",
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="users", to="core.role"),
        ),
    ]
