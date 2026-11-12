import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0018_one_schedule_per_table")]

    operations = [
        migrations.RemoveConstraint(model_name="schedule", name="one_schedule_per_table"),
        migrations.AlterField(
            model_name="schedule",
            name="table_name",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="old_schedules",
                to="core.tablename",
            ),
        ),
        migrations.AddField(
            model_name="schedule",
            name="name",
            field=models.CharField(blank=True, max_length=100),
        ),
        migrations.AddField(
            model_name="schedule",
            name="tables",
            field=models.ManyToManyField(blank=True, related_name="schedules", to="core.tablename"),
        ),
    ]
