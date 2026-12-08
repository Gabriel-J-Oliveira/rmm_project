from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [('agents', '0079_conpty_grant_management_permission')]

    operations = [
        migrations.AlterModelOptions(
            name='terminalsession',
            options={'permissions': [
                ('open_terminalsession', 'Open synthetic remote terminal transport'),
                ('open_admin_terminalsession', 'Open administrative remote terminal session'),
                ('manage_admin_terminal_grant', 'Grant and revoke administrative remote terminal access'),
                ('manage_conpty_terminal_grant', 'Grant and revoke assisted ConPTY terminal access'),
                ('self_manage_conpty_terminal_grant', 'Manage own assisted ConPTY terminal authorization'),
            ]},
        ),
    ]
