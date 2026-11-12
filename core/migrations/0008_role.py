import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0007_seed_admin_role")]

    operations = [
        migrations.CreateModel(
            name="Role",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=50, unique=True)),
                ("is_admin", models.BooleanField(default=False, help_text="Full access to every system and the management pages.")),
                ("systems", models.ManyToManyField(blank=True, related_name="roles", to="core.system")),
            ],
            options={"ordering": ["name"]},
        ),
        migrations.AddField(
            model_name="userrole",
            name="role_fk",
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.PROTECT, related_name="users", to="core.role"),
        ),
    ]
