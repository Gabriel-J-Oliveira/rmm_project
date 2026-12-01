# Generated for RC49-03C-P durable round-robin reconciliation.
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('agents', '0069_rc49_publisher_job_permission'),
    ]

    operations = [
        migrations.CreateModel(
            name='SoftwarePublisherPolicyReconciliationState',
            fields=[
                ('key', models.CharField(default='fleet', max_length=40, primary_key=True, serialize=False)),
                ('last_endpoint_uuid', models.UUIDField(blank=True, null=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
            options={
                'constraints': [models.CheckConstraint(condition=models.Q(('key', 'fleet')), name='publisher_policy_cursor_singleton')],
            },
        ),
    ]
