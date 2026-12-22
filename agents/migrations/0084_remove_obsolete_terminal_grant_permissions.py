from django.db import migrations


OBSOLETE_PERMISSIONS = (
    'open_terminalsession',
    'open_admin_terminalsession',
    'manage_admin_terminal_grant',
    'manage_conpty_terminal_grant',
    'self_manage_conpty_terminal_grant',
)


def remove_obsolete_permissions(apps, schema_editor):
    Permission = apps.get_model('auth', 'Permission')
    Permission.objects.using(schema_editor.connection.alias).filter(
        content_type__app_label='agents',
        content_type__model='terminalsession',
        codename__in=OBSOLETE_PERMISSIONS,
    ).delete()


class Migration(migrations.Migration):
    dependencies = [('agents', '0083_homologated_operations_permission')]

    operations = [migrations.RunPython(remove_obsolete_permissions, migrations.RunPython.noop)]
