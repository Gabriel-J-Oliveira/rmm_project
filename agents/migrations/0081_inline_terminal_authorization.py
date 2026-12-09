from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [('agents', '0080_self_manage_conpty_terminal_grant')]

    operations = [
        migrations.AddField(
            model_name='terminalsession',
            name='grant_ttl_minutes',
            field=models.PositiveSmallIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='terminalsession',
            name='admin_auth_attempt_status',
            field=models.CharField(blank=True, max_length=16),
        ),
    ]
