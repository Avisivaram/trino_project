from django.db import migrations, models
from django.db.models import F


def backfill(apps, schema_editor):
    # Runs from before this column existed started processing as soon as they were created.
    TableRun = apps.get_model("core", "TableRun")
    TableRun.objects.filter(running_since__isnull=True).update(running_since=F("start_datetime"))


class Migration(migrations.Migration):
    dependencies = [("core", "0021_schedule_many_tables_step3")]

    operations = [
        migrations.AddField(
            model_name="tablerun",
            name="running_since",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
