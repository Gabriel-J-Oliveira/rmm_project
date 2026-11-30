from django.db import migrations, models


def install_wave_campaign_guard(apps, schema_editor):
    Wave = apps.get_model('agents', 'AgentRolloutWave')
    Target = apps.get_model('agents', 'AgentRolloutTarget')
    Campaign = apps.get_model('agents', 'AgentRolloutCampaign')
    wave, target, campaign = (model._meta.db_table for model in (Wave, Target, Campaign))
    name = 'rollout_guard_wave_campaign'
    condition = (
        f'OLD.campaign_id <> NEW.campaign_id AND '
        f'(EXISTS (SELECT 1 FROM {target} WHERE wave_id=OLD.id) OR '
        f'EXISTS (SELECT 1 FROM {campaign} WHERE current_wave_id=OLD.id))'
    )
    if schema_editor.connection.vendor == 'postgresql':
        lock = f'PERFORM 1 FROM {campaign} WHERE id IN (OLD.campaign_id,NEW.campaign_id) ORDER BY id FOR UPDATE;'
        schema_editor.execute(
            f"CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN {lock} "
            f"IF {condition} THEN RAISE EXCEPTION '{name}' USING ERRCODE='23514'; "
            'END IF; RETURN NEW; END $$'
        )
        schema_editor.execute(
            f'CREATE TRIGGER {name} BEFORE UPDATE ON {wave} FOR EACH ROW EXECUTE FUNCTION {name}()'
        )
    else:
        schema_editor.execute(
            f"CREATE TRIGGER {name} BEFORE UPDATE ON {wave} WHEN {condition} "
            f"BEGIN SELECT RAISE(ABORT,'{name}'); END"
        )


def drop_table_guards(apps, schema_editor):
    Target = apps.get_model('agents', 'AgentRolloutTarget')
    Wave = apps.get_model('agents', 'AgentRolloutWave')
    for suffix, model in (
        ('target_freeze', Target), ('target_transition', Target), ('target_binding', Target),
        ('target_insert', Target), ('target_delete', Target), ('target_wave', Target),
        ('target_wave_update', Target), ('wave_campaign', Wave),
    ):
        name = f'rollout_guard_{suffix}'
        table = model._meta.db_table
        if schema_editor.connection.vendor == 'postgresql':
            schema_editor.execute(f'DROP TRIGGER IF EXISTS {name} ON {table}')
            schema_editor.execute(f'DROP FUNCTION IF EXISTS {name}()')
        else:
            schema_editor.execute(f'DROP TRIGGER IF EXISTS {name}')


def install_target_guard(apps, schema_editor, *, name, table, condition, event='UPDATE', result='NEW', lock_ids='OLD.campaign_id,NEW.campaign_id'):
    campaign = apps.get_model('agents', 'AgentRolloutCampaign')._meta.db_table
    if schema_editor.connection.vendor == 'postgresql':
        lock = f'PERFORM 1 FROM {campaign} WHERE id IN ({lock_ids}) ORDER BY id FOR UPDATE;'
        schema_editor.execute(
            f"CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN {lock} "
            f"IF {condition} THEN RAISE EXCEPTION '{name}' USING ERRCODE='23514'; "
            f'END IF; RETURN {result}; END $$'
        )
        schema_editor.execute(
            f'CREATE TRIGGER {name} BEFORE {event} ON {table} FOR EACH ROW EXECUTE FUNCTION {name}()'
        )
    else:
        schema_editor.execute(
            f"CREATE TRIGGER {name} BEFORE {event} ON {table} WHEN {condition} "
            f"BEGIN SELECT RAISE(ABORT,'{name}'); END"
        )


def install_table_guards(apps, schema_editor, *, include_already_current):
    Target = apps.get_model('agents', 'AgentRolloutTarget')
    Campaign = apps.get_model('agents', 'AgentRolloutCampaign')
    RemovalAudit = apps.get_model('agents', 'AgentRemovalAudit')
    target, campaign, audit = (model._meta.db_table for model in (Target, Campaign, RemovalAudit))
    pg = schema_editor.connection.vendor == 'postgresql'
    distinct = ' IS DISTINCT FROM ' if pg else ' IS NOT '
    mutable = {'state', 'agent_job', 'started_at', 'completed_at', 'updated_at'}
    fields = [field.column for field in Target._meta.fields if field.name not in mutable]
    changed = ' OR '.join(f'OLD."{column}"{distinct}NEW."{column}"' for column in fields)
    frozen = (
        f"(EXISTS (SELECT 1 FROM {campaign} WHERE id=OLD.campaign_id AND state<>'draft') OR "
        f"EXISTS (SELECT 1 FROM {campaign} WHERE id=NEW.campaign_id AND state<>'draft')) AND ({changed})"
    )
    install_target_guard(apps, schema_editor, name='rollout_guard_target_freeze', table=target, condition=frozen)
    install_target_guard(
        apps, schema_editor, name='rollout_guard_target_insert', table=target,
        condition=f"EXISTS (SELECT 1 FROM {campaign} WHERE id=NEW.campaign_id AND state<>'draft')",
        event='INSERT',
        lock_ids='NEW.campaign_id',
    )

    binding = (
        f'(OLD.agent_job_id IS NOT NULL AND '
        f'(OLD.agent_job_id{distinct}NEW.agent_job_id OR OLD.started_at{distinct}NEW.started_at)) OR '
        f'(OLD.completed_at IS NOT NULL AND OLD.completed_at{distinct}NEW.completed_at)'
    )
    install_target_guard(apps, schema_editor, name='rollout_guard_target_binding', table=target, condition=binding)
    replace_transition_guard(apps, schema_editor, include_already_current=include_already_current)

    deletion = f"EXISTS (SELECT 1 FROM {campaign} WHERE id=OLD.campaign_id AND state<>'draft')"
    deletion += (
        f" AND NOT (EXISTS (SELECT 1 FROM {campaign} WHERE id=OLD.campaign_id AND state IN ('completed','aborted'))"
        f" AND EXISTS (SELECT 1 FROM {audit} WHERE endpoint_id=OLD.endpoint_id"
        " AND outcome='removed' AND receipt_digest<>''))"
    )
    install_target_guard(apps, schema_editor, name='rollout_guard_target_delete', table=target,
                         condition=deletion, event='DELETE', result='OLD', lock_ids='OLD.campaign_id')
    target_wave = (
        f'NEW.wave_id IS NOT NULL AND NOT EXISTS '
        f'(SELECT 1 FROM {apps.get_model("agents", "AgentRolloutWave")._meta.db_table} '
        'WHERE id=NEW.wave_id AND campaign_id=NEW.campaign_id)'
    )
    install_target_guard(apps, schema_editor, name='rollout_guard_target_wave', table=target,
                         condition=target_wave, event='INSERT', lock_ids='NEW.campaign_id')
    install_target_guard(apps, schema_editor, name='rollout_guard_target_wave_update', table=target,
                         condition=target_wave)
    install_wave_campaign_guard(apps, schema_editor)


def install_old_table_guards(apps, schema_editor):
    install_table_guards(apps, schema_editor, include_already_current=False)


def install_new_table_guards(apps, schema_editor):
    install_table_guards(apps, schema_editor, include_already_current=True)


def reverse_new_table_guards(apps, schema_editor):
    Target = apps.get_model('agents', 'AgentRolloutTarget')
    if Target.objects.using(schema_editor.connection.alias).filter(state='already_current').exists():
        raise RuntimeError('ROLLBACK_UNSAFE: stable targets already_current require migration 0067')
    drop_table_guards(apps, schema_editor)


def replace_transition_guard(apps, schema_editor, *, include_already_current):
    Target = apps.get_model('agents', 'AgentRolloutTarget')
    Campaign = apps.get_model('agents', 'AgentRolloutCampaign')
    table = Target._meta.db_table
    campaign_table = Campaign._meta.db_table
    name = 'rollout_guard_target_transition'
    pg = schema_editor.connection.vendor == 'postgresql'
    if pg:
        schema_editor.execute(f'DROP TRIGGER IF EXISTS {name} ON {table}')
        schema_editor.execute(f'DROP FUNCTION IF EXISTS {name}()')
    else:
        schema_editor.execute(f'DROP TRIGGER IF EXISTS {name}')

    transitions = (
        "(OLD.state='eligible' AND NEW.state='queued') OR "
        "(OLD.state='queued' AND NEW.state IN ('running','succeeded','failed','rolled_back','cancelled')) OR "
        "(OLD.state='running' AND NEW.state IN ('succeeded','failed','rolled_back','cancelled'))"
    )
    if include_already_current:
        transitions += " OR (OLD.state IN ('eligible','queued','running') AND NEW.state='already_current')"
    condition = f"OLD.state<>NEW.state AND NOT ({transitions})"
    if pg:
        lock_campaign = f'PERFORM 1 FROM {campaign_table} WHERE id IN (OLD.campaign_id,NEW.campaign_id) ORDER BY id FOR UPDATE;'
        schema_editor.execute(
            f"CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN {lock_campaign} "
            f"IF {condition} THEN RAISE EXCEPTION '{name}' USING ERRCODE='23514'; END IF; RETURN NEW; END $$"
        )
        schema_editor.execute(f'CREATE TRIGGER {name} BEFORE UPDATE ON {table} FOR EACH ROW EXECUTE FUNCTION {name}()')
    else:
        schema_editor.execute(
            f"CREATE TRIGGER {name} BEFORE UPDATE ON {table} WHEN {condition} "
            f"BEGIN SELECT RAISE(ABORT,'{name}'); END"
        )


class Migration(migrations.Migration):
    dependencies = [('agents', '0066_stable_empty_campaign_anchor')]

    operations = [
        migrations.RunPython(drop_table_guards, install_old_table_guards),
        migrations.RemoveConstraint(model_name='agentrollouttarget', name='rollout_target_runtime'),
        migrations.AlterField(
            model_name='agentrollouttarget', name='state',
            field=models.CharField(choices=[
                ('excluded', 'excluded'), ('eligible', 'eligible'), ('queued', 'queued'),
                ('running', 'running'), ('succeeded', 'succeeded'), ('already_current', 'already_current'),
                ('failed', 'failed'), ('rolled_back', 'rolled_back'), ('cancelled', 'cancelled'),
            ], max_length=20),
        ),
        migrations.AddConstraint(
            model_name='agentrollouttarget',
            constraint=models.CheckConstraint(condition=(
                models.Q(state='excluded', eligibility_at_selection=False, wave__isnull=True,
                         agent_job__isnull=True, started_at__isnull=True, completed_at__isnull=True)
                | models.Q(state='eligible', eligibility_at_selection=True, wave__isnull=False,
                           agent_job__isnull=True, started_at__isnull=True, completed_at__isnull=True)
                | (models.Q(eligibility_at_selection=True, wave__isnull=False, agent_job__isnull=False,
                            started_at__isnull=False)
                   & (models.Q(state__in=['queued', 'running'], completed_at__isnull=True)
                      | models.Q(state__in=['succeeded', 'failed', 'rolled_back', 'cancelled'],
                                completed_at__isnull=False)))
                | (models.Q(state='already_current', eligibility_at_selection=True, wave__isnull=False,
                           completed_at__isnull=False)
                   & (models.Q(agent_job__isnull=True, started_at__isnull=True)
                      | models.Q(agent_job__isnull=False, started_at__isnull=False)))
            ), name='rollout_target_runtime'),
        ),
        migrations.RunPython(install_new_table_guards, reverse_new_table_guards),
    ]
