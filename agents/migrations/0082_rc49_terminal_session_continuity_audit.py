from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('agents', '0081_inline_terminal_authorization')]

    operations = [
        migrations.AddField(
            model_name='terminalaccessgrant',
            name='inline_session_id',
            field=models.UUIDField(blank=True, db_index=True, null=True),
        ),
        migrations.AddField(
            model_name='adminterminalaccessgrant',
            name='inline_session_id',
            field=models.UUIDField(blank=True, db_index=True, null=True),
        ),
        migrations.AddField(
            model_name='terminalsession',
            name='windows_account_name',
            field=models.CharField(blank=True, max_length=512),
        ),
        migrations.AddField(
            model_name='terminalsession',
            name='windows_display_name',
            field=models.CharField(blank=True, max_length=256),
        ),
        migrations.AddField(
            model_name='terminalsession',
            name='inline_authorization_state',
            field=models.CharField(choices=[('not_applicable', 'Not applicable'), ('pending', 'Pending'), ('active', 'Active'), ('expired', 'Expired'), ('not_issued', 'Not issued'), ('independent_preserved', 'Independent grant preserved')], default='not_applicable', max_length=24),
        ),
        migrations.AddField(
            model_name='terminalsession',
            name='authorization_ended_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
