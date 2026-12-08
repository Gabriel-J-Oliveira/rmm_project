from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [('agents', '0078_approved_script_library')]

    operations = [
        migrations.AlterModelOptions(
            name='terminalsession',
            options={'permissions': [
                ('open_terminalsession', 'Open synthetic remote terminal transport'),
                ('open_admin_terminalsession', 'Open administrative remote terminal session'),
                ('manage_admin_terminal_grant', 'Grant and revoke administrative remote terminal access'),
                ('manage_conpty_terminal_grant', 'Grant and revoke assisted ConPTY terminal access'),
            ]},
        ),
    ]
