from django.conf import settings
from django.db import migrations, models


def assign_initial_operator(apps, schema_editor):
    Permission = apps.get_model('auth', 'Permission')
    ContentType = apps.get_model('contenttypes', 'ContentType')
    User = apps.get_model(*settings.AUTH_USER_MODEL.split('.'))
    alias = schema_editor.connection.alias
    content_type, _ = ContentType.objects.using(alias).get_or_create(
        app_label='agents', model='agentmachine')
    permission, _ = Permission.objects.using(alias).get_or_create(
        content_type=content_type,
        codename='use_homologated_operations',
        defaults={'name': 'Can use homologated NightOwl endpoint operations'},
    )
    operator = User.objects.using(alias).filter(username='gabriel.oliveira').first()
    if operator:
        operator.user_permissions.db_manager(alias).add(permission)


def revoke_initial_operator(apps, schema_editor):
    Permission = apps.get_model('auth', 'Permission')
    User = apps.get_model(*settings.AUTH_USER_MODEL.split('.'))
    alias = schema_editor.connection.alias
    permission = Permission.objects.using(alias).filter(
        content_type__app_label='agents', codename='use_homologated_operations').first()
    operator = User.objects.using(alias).filter(username='gabriel.oliveira').first()
    if operator and permission:
        operator.user_permissions.db_manager(alias).remove(permission)


class Migration(migrations.Migration):
    dependencies = [
        ('agents', '0082_rc49_terminal_session_continuity_audit'),
        ('auth', '0012_alter_user_first_name_max_length'),
        ('contenttypes', '0002_remove_content_type_name'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='agentmachine',
            options={
                'ordering': ['hostname', 'domain'],
                'permissions': [
                    ('uninstall_agent', 'Can authorize NightOwl Agent uninstall'),
                    ('purge_agent', 'Can authorize NightOwl Agent purge'),
                    ('use_homologated_operations', 'Can use homologated NightOwl endpoint operations'),
                ],
            },
        ),
        migrations.RunPython(assign_initial_operator, revoke_initial_operator),
    ]
