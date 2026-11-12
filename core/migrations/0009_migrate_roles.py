from django.db import migrations


def forwards(apps, schema_editor):
    Role = apps.get_model("core", "Role")
    System = apps.get_model("core", "System")
    UserRole = apps.get_model("core", "UserRole")

    admin_role, _ = Role.objects.get_or_create(name="admin", defaults={"is_admin": True})
    # Executers could see every system before, so keep that until an admin narrows it.
    executer_role, _ = Role.objects.get_or_create(name="executer")
    executer_role.systems.set(System.objects.all())

    for ur in UserRole.objects.all():
        ur.role_fk = admin_role if ur.role == "admin" else executer_role
        ur.save(update_fields=["role_fk"])


class Migration(migrations.Migration):
    dependencies = [("core", "0008_role")]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
