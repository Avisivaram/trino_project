from django.db import migrations


def copy_table_to_tables(apps, schema_editor):
    Schedule = apps.get_model("core", "Schedule")
    for schedule in Schedule.objects.exclude(table_name=None):
        schedule.tables.add(schedule.table_name_id)


def copy_back(apps, schema_editor):
    Schedule = apps.get_model("core", "Schedule")
    for schedule in Schedule.objects.all():
        first = schedule.tables.first()
        if first is not None:
            schedule.table_name_id = first.pk
            schedule.save(update_fields=["table_name"])


class Migration(migrations.Migration):
    dependencies = [("core", "0019_schedule_many_tables_step1")]
    operations = [migrations.RunPython(copy_table_to_tables, copy_back)]
