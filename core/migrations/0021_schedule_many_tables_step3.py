from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("core", "0020_schedule_many_tables_copy")]
    operations = [migrations.RemoveField(model_name="schedule", name="table_name")]
