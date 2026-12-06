"""Backend calendar and transactional materialization; execution stays in DEC-04A."""
import math
import json
import uuid
import time
from datetime import datetime, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection, transaction, OperationalError
from django.db.models import Q
from django.utils import timezone
from config.authz import is_nightowl_technical_user
from .identity import machine_id_matches, machine_name_matches
from .models import (AgentJob, AgentMachine, AutomationDefinition, AutomationOccurrence,
                     AutomationSchedulerHealth, AuditEvent, InventorySnapshot)

from .native_actions import AUTOMATION_ACTIONS, get_action, validate_schema

ALLOWED = tuple(action.action_id for action in AUTOMATION_ACTIONS)
ACTIVE = ('queued', 'sent', 'running')
QUARANTINE = frozenset({'CS-CVEL-0029', 'CS-CVEL-0059', 'CS-CVEL-0133', 'CS-CVEL-0262'})
UTC = dt_timezone.utc
# Telemetry analyses are heavier than enqueueing job occurrences. Keep a separate
# hard cap so enabling both scheduler modes never doubles analysis work to `limit`.
TELEMETRY_ANALYSIS_MAX_PER_ROUND = 5
AUTOMATION_SCHEDULER_LOCK_ID = 74104905


def authorize(user, permission='view_automationdefinition'):
    if (not user or not user.is_active or not is_nightowl_technical_user(user) or
            not user.has_perm('agents.' + permission)):
        raise PermissionError('automation_forbidden')


def database_budget():
    if connection.vendor=='postgresql':
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL lock_timeout = '5s'")
            cursor.execute("SET LOCAL statement_timeout = '30s'")


def local_instant(value, zone):
    """First fold only; nonexistent wall times are never silently shifted."""
    first = value.replace(tzinfo=zone, fold=0)
    return first.astimezone(UTC) if first.astimezone(UTC).astimezone(zone).replace(tzinfo=None) == value else None


def parse_instant(value, zone):
    if not isinstance(value, str):
        raise ValueError('invalid_datetime')
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        raise ValueError('invalid_datetime') from None
    if parsed.tzinfo:
        return parsed.astimezone(UTC)
    instant = local_instant(parsed, zone)
    if instant is None:
        raise ValueError('nonexistent_local_time')
    return instant


def slot(definition, after, inclusive=False):
    """Next calendar slot, O(1) intervals and bounded calendar search. No cron."""
    start = definition.starts_at
    after = after if inclusive else after + timedelta(microseconds=1)
    kind = definition.schedule['kind']
    if kind == 'once':
        answer = start if start >= after else None
    elif kind == 'interval':
        seconds = definition.schedule['minutes'] * 60
        n = max(0, math.ceil((after-start).total_seconds()/seconds))
        answer = start + timedelta(seconds=n*seconds)
    else:
        zone = ZoneInfo(definition.timezone_name)
        wall = start.astimezone(zone)
        day = max(start, after).astimezone(zone).date()
        answer = None
        for offset in range(370):
            date = day + timedelta(days=offset)
            if kind == 'weekly' and date.weekday() not in definition.schedule['weekdays']:
                continue
            if kind == 'monthly' and date.day != definition.schedule['monthday']:
                continue
            candidate = local_instant(datetime.combine(date, wall.time().replace(tzinfo=None)), zone)
            if candidate and candidate >= start and candidate >= after:
                answer = candidate
                break
    if answer and definition.ends_at and answer > definition.ends_at:
        return None
    return answer


def latest_due(definition, now):
    """Coalesce downtime to at most one latest slot, never replay all old slots."""
    kind = definition.schedule['kind']
    if kind == 'once':
        return definition.starts_at
    ceiling = min(now, definition.ends_at) if definition.ends_at else now
    if kind == 'interval':
        step = definition.schedule['minutes'] * 60
        return definition.starts_at + timedelta(seconds=max(0, int((ceiling-definition.starts_at).total_seconds()//step))*step)
    zone = ZoneInfo(definition.timezone_name)
    wall = definition.starts_at.astimezone(zone)
    for offset in range(370):
        date = ceiling.astimezone(zone).date() - timedelta(days=offset)
        if kind == 'weekly' and date.weekday() not in definition.schedule['weekdays']:
            continue
        if kind == 'monthly' and date.day != definition.schedule['monthday']:
            continue
        candidate = local_instant(datetime.combine(date, wall.time().replace(tzinfo=None)), zone)
        if candidate and definition.starts_at <= candidate <= ceiling:
            return candidate
    return definition.next_due_at


def validate_payload(kind, payload, version=None):
    action = get_action(kind, version)
    if not action or 'automation' not in action.execution_modes:
        raise ValueError('automation_action_version_unavailable' if version is not None else 'job_not_schedulable')
    try:
        if kind == 'windows_update_install':
            from .windows_update import validate_install_parameters
            return validate_install_parameters(payload)
        if kind == 'disk_cleanup':
            from .disk_cleanup import validate_policy_parameters
            return validate_policy_parameters(payload)
        if kind == 'printer_operation_campaign':
            if not isinstance(payload, dict) or set(payload) != {'profile_id', 'profile_revision', 'operation'}:
                raise ValueError('invalid_printer_policy_parameters')
            profile_id = str(uuid.UUID(str(payload['profile_id']))).lower()
            revision = payload['profile_revision']
            operation = payload['operation']
            if type(revision) is not int or revision < 1 or operation not in {'install', 'update', 'repair', 'remove'}:
                raise ValueError('invalid_printer_policy_parameters')
            return {'profile_id': profile_id, 'profile_revision': revision, 'operation': operation}
        if kind == 'run_approved_script':
            from .script_library import resolve, validate_reference
            reference = validate_reference(payload)
            script = resolve(reference['script_id'], reference['script_version'])
            if not script.automation_approved or script.effect != 'read_only':
                raise ValueError('script_automation_not_approved')
            return reference
        return validate_schema(action.parameter_schema, payload,
            error_code=('invalid_log_limit' if action.validator == 'log_limit' else
                        'invalid_ping_count' if action.validator == 'ping_count' else 'unexpected_parameters'))
    except ValueError:
        raise


def endpoint_identity(endpoint, expected=None):
    if (endpoint.has_terminal_lifecycle or not endpoint.machine_id or
            endpoint.hostname.upper().split('.')[0] in QUARANTINE or
            machine_id_matches(endpoint.machine_id).count()!=1 or
            machine_name_matches(endpoint.hostname, endpoint.domain).count()!=1):
        raise ValueError('endpoint_identity_unavailable')
    identity = {'id':str(endpoint.pk), 'machine_id':endpoint.machine_id,
                'hostname':endpoint.hostname, 'domain':endpoint.domain}
    if expected and identity != expected:
        raise ValueError('endpoint_identity_changed')
    return identity


def audit(definition, action, user=None, **metadata):
    AuditEvent.objects.create(event_type='automation.'+action, title='Automacao: '+action,
        description='Operacao tipada de agendamento.', actor_type=AuditEvent.ACTOR_USER if user else AuditEvent.ACTOR_SCHEDULER,
        actor_name=user.get_username() if user else 'process_job_automations',
        metadata=json.loads(json.dumps({'definition_id':str(definition.pk), 'revision':definition.revision, **metadata},cls=DjangoJSONEncoder)))


def clean_definition(data, user, now, *, allow_empty_targets=False):
    authorize(user, 'add_agentjob')
    if not isinstance(data, dict) or set(data)-{'name','job_type','payload','endpoint_ids','schedule','timezone','starts_at','ends_at','validity_seconds','offline_policy'}:
        raise ValueError('invalid_definition')
    name = data.get('name','')
    if not isinstance(name,str) or not 1 <= len(name.strip()) <= 120:
        raise ValueError('invalid_name')
    kind = data.get('job_type')
    payload = validate_payload(kind, data.get('payload',{}))
    try:
        zone = ZoneInfo(data.get('timezone',''))
    except (ValueError, TypeError, ZoneInfoNotFoundError):
        raise ValueError('invalid_timezone') from None
    start = parse_instant(data.get('starts_at'),zone)
    end = parse_instant(data['ends_at'],zone) if data.get('ends_at') else None
    if start < now-timedelta(seconds=5) or (end and end < start):
        raise ValueError('invalid_schedule_range')
    schedule = data.get('schedule')
    if not isinstance(schedule,dict) or schedule.get('kind') not in ('immediate','once','daily','weekly','monthly','interval'):
        raise ValueError('invalid_recurrence')
    recurrence = schedule['kind']
    expected = {'kind'} | ({'weekdays'} if recurrence=='weekly' else {'monthday'} if recurrence=='monthly' else {'minutes'} if recurrence=='interval' else set())
    if set(schedule)!=expected:
        raise ValueError('invalid_recurrence_fields')
    if recurrence=='weekly' and (not isinstance(schedule['weekdays'],list) or not schedule['weekdays'] or
            len(schedule['weekdays'])>7 or any(type(x) is not int or not 0<=x<=6 for x in schedule['weekdays'])):
        raise ValueError('invalid_weekdays')
    if recurrence=='monthly' and (type(schedule['monthday']) is not int or not 1<=schedule['monthday']<=31):
        raise ValueError('invalid_monthday')
    if recurrence=='interval' and (type(schedule['minutes']) is not int or not 15<=schedule['minutes']<=43200):
        raise ValueError('invalid_interval')
    validity = data.get('validity_seconds',900)
    if type(validity) is not int or not 60<=validity<=86400:
        raise ValueError('invalid_validity')
    policy = data.get('offline_policy','expire')
    if policy not in ('wait','skip','expire'):
        raise ValueError('invalid_offline_policy')
    ids = data.get('endpoint_ids')
    maximum_targets = 5000 if allow_empty_targets else 50
    if not isinstance(ids, list) or (not allow_empty_targets and not 1 <= len(ids)) or len(ids) > maximum_targets:
        raise ValueError('invalid_targets')
    try:
        ids = sorted({uuid.UUID(x) for x in ids})
    except (ValueError, TypeError, AttributeError):
        raise ValueError('invalid_targets') from None
    if len(ids)!=len(data['endpoint_ids']):
        raise ValueError('duplicate_targets')
    endpoints = list(AgentMachine.objects.select_for_update().filter(pk__in=ids).order_by('pk'))
    if len(endpoints)!=len(ids):
        raise ValueError('endpoint_not_found')
    return dict(name=name.strip(), job_type=kind, payload=payload, targets=[endpoint_identity(e) for e in endpoints],
                schedule=schedule, timezone_name=zone.key, starts_at=start, ends_at=end,
                validity_seconds=validity, offline_policy=policy)


@transaction.atomic
def save_definition(user, data, definition_id=None, expected_revision=None, now=None, *, allow_empty_targets=False):
    database_budget()
    now = now or timezone.now()
    authorize(user, 'change_automationdefinition' if definition_id else 'add_automationdefinition')
    definition = AutomationDefinition.objects.select_for_update().get(pk=definition_id) if definition_id else AutomationDefinition(owner=user)
    if definition_id:
        if type(expected_revision) is not int or expected_revision != definition.revision:
            raise ValueError('revision_conflict')
        if definition.state in ('cancelled','finished'):
            raise ValueError('definition_closed')
    values = clean_definition(data,user,now,allow_empty_targets=allow_empty_targets)
    immediate=values['schedule']['kind']=='immediate'
    if immediate:
        authorize(user,'execute_automation')
        if definition_id:
            raise ValueError('immediate_not_editable')
        values['schedule']={'kind':'once'}
        values['starts_at']=now
    for key,value in values.items():
        setattr(definition,key,value)
    if definition_id:
        definition.revision += 1
    definition.owner=user
    definition.next_due_at = slot(definition,values['starts_at'],inclusive=True)
    definition.retry_at=None
    definition.retry_count=0
    definition.last_error=''
    definition.save()
    audit(definition,'edited' if definition_id else 'created',user,
          action_id=definition.job_type,
          action_version=get_action(definition.job_type).version,
          parameters=definition.payload,configuration=values)
    if immediate:
        materialize(definition,now,now,operator=user)
        definition.state='finished'
        definition.next_due_at=None
        definition.save(update_fields=['state','next_due_at','updated_at'])
    return definition


def online(endpoint,now):
    return bool(endpoint.last_seen_at and endpoint.last_seen_at >= now-timedelta(minutes=15))


def known_v2(endpoint):
    heartbeat=InventorySnapshot.objects.filter(
        machine=endpoint, raw_payload__snapshot_source='heartbeat'
    ).order_by('-received_at', '-created_at', '-pk').first()
    raw=heartbeat.raw_payload if heartbeat else {}
    agent=raw.get('agent') if isinstance(raw.get('agent'),dict) else {}
    capabilities=agent.get('capabilities')
    # Exact protocol aliases only, never a grant of operation-specific capabilities.
    return (raw.get('machine_id')==endpoint.machine_id and raw.get('agent_version')==endpoint.agent_version and
            isinstance(capabilities,list) and
            ('jobs_protocol_v2' in capabilities or 'job_protocol_v2' in capabilities))


def materialize(definition, due, now, invocation_key='scheduled', operator=None, target_ids=None,
                occurrence_id=None):
    from django.contrib.auth import get_user_model
    from .execution_policies import (_policy_action_reason, evaluate_conditions, policy_revision_for_definition,
                                     record_occurrence_evaluation, serialize_policy_revision)
    from .models import IntelligentExecutionPolicyRevision

    existing = None
    ad_scope_identity_by_endpoint = {}
    ad_scope_snapshot_id = None
    if occurrence_id:
        existing = AutomationOccurrence.objects.filter(
            pk=occurrence_id, definition=definition).first()
        if not existing:
            raise ValueError('policy_occurrence_unavailable')
        if existing.status not in ('waiting_condition', 'waiting_online'):
            return
        policy_id = (existing.snapshot or {}).get('policy_id')
        policy_revision = IntelligentExecutionPolicyRevision.objects.filter(
            policy_id=policy_id, revision=existing.revision).first() if policy_id else None
        if not policy_revision:
            existing.status, existing.reason = 'blocked', 'execution_policy_revision_unavailable'
            existing.save(update_fields=['status', 'reason'])
            return
        expires = existing.expires_at
        target = (existing.snapshot or {}).get('target')
        if not isinstance(target, dict) or str(target.get('id')) != str(existing.endpoint_id):
            existing.status, existing.reason = 'blocked', 'execution_policy_target_snapshot_invalid'
            existing.save(update_fields=['status', 'reason'])
            return
        targets = [target]
    else:
        policy_revision = policy_revision_for_definition(definition)
        expires = due + timedelta(seconds=policy_revision.window_seconds if policy_revision else definition.validity_seconds)
        targets = definition.targets
        if policy_revision and policy_revision.scope_spec:
            from .ad_policy_scopes import resolve_scope_spec
            resolved_scope = resolve_scope_spec(policy_revision.scope_spec, now)
            targets = [row['target'] for row in resolved_scope['targets']]
            ad_scope_identity_by_endpoint = {row['target']['id']: row['ad_identity']
                                              for row in resolved_scope['targets'] if row['ad_identity']}
            ad_scope_snapshot_id = resolved_scope['snapshot_id']
        if target_ids is not None:
            requested = {str(value) for value in target_ids}
            targets = [target for target in targets if target.get('id') in requested]
            if len(targets) != len(requested):
                raise ValueError('endpoint_not_assigned')

    materialized_occurrences = []
    for target in sorted(targets, key=lambda item: item['id']):
        endpoint = AgentMachine.objects.select_for_update().get(pk=target['id'])
        action_id = policy_revision.action_id if policy_revision else definition.job_type
        action_version = policy_revision.action_version if policy_revision else None
        action = get_action(action_id, action_version)
        if not action or 'automation' not in action.execution_modes:
            raise ValueError('job_not_schedulable')
        identity = (uuid.UUID(str(occurrence_id)) if occurrence_id else
                    uuid.uuid5(definition.pk, invocation_key + str(endpoint.pk)) if invocation_key != 'scheduled' else
                    uuid.uuid5(definition.pk, f'{definition.revision}:{due.isoformat()}:{endpoint.pk}'))
        actor = operator
        if existing:
            actor_id = (existing.snapshot or {}).get('owner_id')
            actor = get_user_model().objects.filter(pk=actor_id).first()
        else:
            actor = actor or definition.owner
        snapshot_defaults = {
            'name': definition.name, 'job_type': action_id, 'action_id': action_id,
            'action_version': action.version,
            'payload': policy_revision.parameters if policy_revision else definition.payload,
            'target': target, 'owner_id': actor.pk if actor else None,
            'schedule': policy_revision.schedule_snapshot if policy_revision else definition.schedule,
            'timezone': policy_revision.timezone_name if policy_revision else definition.timezone_name,
            'offline_policy': policy_revision.offline_policy if policy_revision else definition.offline_policy,
            'manual': operator is not None,
            'coalesced_from': definition.next_due_at.isoformat() if definition.next_due_at and due > definition.next_due_at else None,
        }
        if policy_revision:
            snapshot_defaults.update({
                'policy_id': str(policy_revision.policy_id), 'policy_revision': policy_revision.revision,
                'policy_snapshot_sha256': policy_revision.snapshot_sha256,
                'policy_snapshot': serialize_policy_revision(policy_revision),
                'policy_conditions': policy_revision.conditions,
                'policy_concurrency_limit': policy_revision.concurrency_limit,
            })
            ad_identity = ad_scope_identity_by_endpoint.get(str(endpoint.pk))
            if ad_identity:
                snapshot_defaults['ad_scope_identity'] = ad_identity
                snapshot_defaults['ad_scope_snapshot_id'] = ad_scope_snapshot_id
        if existing:
            occurrence = AutomationOccurrence.objects.select_for_update().get(pk=existing.pk)
            existing = occurrence
            created = False
        else:
            occurrence, created = AutomationOccurrence.objects.get_or_create(
                pk=identity,
                defaults={'definition': definition, 'revision': policy_revision.revision if policy_revision else definition.revision,
                          'scheduled_for': due, 'endpoint': endpoint, 'invocation_key': invocation_key,
                          'expires_at': expires, 'status': 'pending', 'snapshot': snapshot_defaults})
        materialized_occurrences.append(occurrence)
        if not created and (not policy_revision or occurrence.status not in ('waiting_condition', 'waiting_online')):
            continue
        snapshot = occurrence.snapshot if isinstance(occurrence.snapshot, dict) else {}
        action_id = snapshot.get('action_id', snapshot.get('job_type'))
        action_version = snapshot.get('action_version', 1)
        action = get_action(action_id, action_version)
        occurrence_policy_revision = policy_revision
        if policy_revision and not created:
            occurrence_policy_revision = IntelligentExecutionPolicyRevision.objects.filter(
                policy_id=policy_revision.policy_id, revision=occurrence.revision).first()
        try:
            authorize(actor, 'add_agentjob')
            endpoint_identity(endpoint, target)
            if occurrence_policy_revision:
                current_revision = IntelligentExecutionPolicyRevision.objects.filter(
                    policy_id=occurrence_policy_revision.policy_id).order_by('-revision').first()
                current_scope = {row.get('id') for row in current_revision.scope_snapshot
                                 if isinstance(row, dict)} if current_revision else set()
                scope_allowed = str(endpoint.pk) in current_scope
                if current_revision and current_revision.scope_spec:
                    from .ad_policy_scopes import endpoint_scope_authorized
                    scope_allowed = endpoint_scope_authorized(
                        current_revision, endpoint,
                        (occurrence.snapshot or {}).get('ad_scope_identity'))
                action_reason = (_policy_action_reason(actor, endpoint, action)
                                 if actor and action else 'execution_policy_authorization_or_action_changed')
                if (not actor or not actor.is_active or not actor.has_perm('agents.add_automationdefinition')
                        or not actor.has_perm('agents.execute_policy') or action is None
                        or current_revision is None or not scope_allowed
                        or current_revision.action_id != occurrence_policy_revision.action_id
                        or current_revision.action_version != occurrence_policy_revision.action_version
                        or action.action_id != occurrence_policy_revision.action_id
                        or action.version != occurrence_policy_revision.action_version or action_reason):
                    raise ValueError('execution_policy_authorization_or_scope_changed')
            elif action is None or action.action_id != definition.job_type:
                raise ValueError('automation_action_version_unavailable')
            payload = validate_payload(action_id, snapshot.get('payload', {}), version=action_version)
            printer_waiting_offline = (action_id == 'printer_operation_campaign'
                and not online(endpoint, now))
            if not known_v2(endpoint) and not printer_waiting_offline:
                raise ValueError('jobs_v2_capability_unconfirmed')
        except (PermissionError, ValueError) as error:
            occurrence.status, occurrence.reason = 'blocked', str(error)
            occurrence.save(update_fields=['status', 'reason'])
            audit(definition, 'occurrence', actor, occurrence_id=str(occurrence.pk),
                  endpoint_id=str(endpoint.pk), status=occurrence.status, reason=occurrence.reason)
            continue

        if policy_revision:
            if now >= occurrence.expires_at:
                _finish_waiting_occurrence(occurrence, 'expired', 'condition_window_expired', actor)
                continue
            if not online(endpoint, now):
                if occurrence_policy_revision.offline_policy == 'wait':
                    occurrence.status, occurrence.reason = 'waiting_online', 'endpoint_offline'
                    occurrence.save(update_fields=['status', 'reason'])
                    if occurrence_policy_revision.action_id == 'printer_operation_campaign':
                        from .printer_campaigns import sync_policy_printer_campaign
                        sync_policy_printer_campaign(occurrence, occurrence_policy_revision, actor,
                            target_state='waiting_online', reason='endpoint_offline', now=now)
                else:
                    final = 'skipped' if occurrence_policy_revision.offline_policy == 'skip' else 'expired'
                    _finish_waiting_occurrence(occurrence, final, 'endpoint_offline', actor)
                continue
            evaluation = evaluate_conditions(endpoint, occurrence_policy_revision.conditions, now)
            if evaluation['state'] != 'met':
                decision = ('waiting_condition' if occurrence_policy_revision.condition_handling == 'wait' else 'skipped')
                _set_policy_wait_state(occurrence, occurrence_policy_revision, evaluation,
                                       decision, 'condition_' + evaluation['state'], actor)
                if occurrence_policy_revision.action_id == 'printer_operation_campaign':
                    from .printer_campaigns import sync_policy_printer_campaign
                    sync_policy_printer_campaign(occurrence, occurrence_policy_revision, actor,
                        target_state=('waiting_condition' if decision == 'waiting_condition' else 'excluded'),
                        reason='condition_' + evaluation['state'], now=now)
                if decision == 'skipped':
                    _cancel_queued_policy_job(occurrence, 'POLICY_CONDITION_NOT_MET')
                continue
            active_policy_jobs = AutomationOccurrence.objects.filter(
                definition=definition, status='enqueued', job__status__in=ACTIVE).exclude(pk=occurrence.pk).count()
            if active_policy_jobs >= occurrence_policy_revision.concurrency_limit:
                _set_policy_wait_state(occurrence, occurrence_policy_revision, evaluation,
                                       'waiting_condition', 'concurrency_limit', actor)
                if occurrence_policy_revision.action_id == 'printer_operation_campaign':
                    from .printer_campaigns import sync_policy_printer_campaign
                    sync_policy_printer_campaign(occurrence, occurrence_policy_revision, actor,
                        target_state='waiting_condition', reason='concurrency_limit', now=now)
                continue
            record_occurrence_evaluation(occurrence, occurrence_policy_revision, evaluation, 'eligible', '', actor)

        if now >= occurrence.expires_at:
            occurrence.status = 'skipped' if definition.offline_policy == 'skip' else 'expired'
            occurrence.reason = 'window_elapsed'
        elif not online(endpoint, now) and definition.offline_policy != 'wait':
            occurrence.status = 'skipped' if definition.offline_policy == 'skip' else 'expired'
            occurrence.reason = 'endpoint_offline'
        elif endpoint.jobs.filter(status__in=ACTIVE).exclude(pk=occurrence.job_id).exists():
            occurrence.status, occurrence.reason = 'skipped', 'overlap_blocked'
        else:
            if action_id == 'ping':
                payload['target'] = endpoint.hostname.rstrip('.') + (
                    '.' + endpoint.domain.rstrip('.') if endpoint.domain and
                    not endpoint.hostname.lower().endswith('.' + endpoint.domain.lower()) else '')
            scheduled_job_type = action_id
            scheduled_payload = payload
            if action_id == 'disk_cleanup' and not policy_revision:
                occurrence.status, occurrence.reason = 'blocked', 'disk_cleanup_requires_execution_policy'
                occurrence.save(update_fields=['status', 'reason'])
                audit(definition, 'occurrence', actor, occurrence_id=str(occurrence.pk),
                      endpoint_id=str(endpoint.pk), action_id=action_id, action_version=action_version,
                      status=occurrence.status, reason=occurrence.reason)
                continue
            if policy_revision and action_id in {'windows_update_install', 'disk_cleanup', 'windows_restart', 'run_approved_script'}:
                scheduled_job_type = 'operational_action'
                scheduled_payload = {
                    'action_id': action_id, 'action_version': action_version, 'parameters': payload,
                    'policy_context': {
                        'occurrence_id': str(occurrence.pk), 'revision': occurrence.revision,
                        'expires_at': occurrence.expires_at.isoformat(),
                        'conditions': occurrence_policy_revision.conditions,
                        'condition_handling': occurrence_policy_revision.condition_handling,
                    },
                }
            update_blocker = None
            if action_id in {'windows_update_install', 'disk_cleanup'}:
                if action_id == 'windows_update_install':
                    from .windows_update import windows_update_unreconciled_job
                    update_blocker = windows_update_unreconciled_job(endpoint, exclude_job_id=occurrence.job_id)
                    blocker_reason = 'windows_update_result_reconciliation_required'
                else:
                    from .disk_cleanup import unresolved_job
                    update_blocker = unresolved_job(endpoint, exclude_job_id=occurrence.job_id)
                    blocker_reason = 'disk_cleanup_reconciliation_required'
            if update_blocker:
                occurrence.status, occurrence.reason = 'blocked', blocker_reason
            elif occurrence.job_id:
                queued_job = AgentJob.objects.select_for_update().filter(
                    pk=occurrence.job_id, status=AgentJob.STATUS_QUEUED,
                    expires_at=occurrence.expires_at, job_type=scheduled_job_type, payload=scheduled_payload).first()
                if not queued_job:
                    occurrence.status, occurrence.reason = 'blocked', 'policy_pending_job_contract_changed'
                else:
                    occurrence.status, occurrence.reason = 'enqueued', ''
            elif policy_revision and action_id == 'printer_operation_campaign':
                # No AgentJob is created here. The scheduler joins this policy
                # occurrence to a frozen 08D campaign after policy checks pass.
                occurrence.status, occurrence.reason = 'enqueued', ''
            else:
                if action_id == 'windows_restart' and policy_revision:
                    from .restart_management import create_restart_intent
                    intent, job = create_restart_intent(actor, endpoint.pk, payload,
                        request_id=str(occurrence.pk), policy_context=scheduled_payload.get('policy_context'))
                else:
                    timeout_seconds = action.timeout_seconds
                    if action_id == 'run_approved_script':
                        from .script_library import resolve
                        timeout_seconds = resolve(payload['script_id'], payload['script_version']).timeout_seconds
                    job = AgentJob.objects.create(endpoint=endpoint, job_type=scheduled_job_type, payload=scheduled_payload,
                        created_by=actor.get_username(), expires_at=occurrence.expires_at,
                        correlation_id=str(occurrence.pk), timeout_seconds=timeout_seconds)
                occurrence.job = job
                occurrence.status, occurrence.reason = 'enqueued', ''
                AuditEvent.objects.create(event_type='job.created', title='Job de automacao criado',
                    description=action_id, endpoint=endpoint,
                    actor_type=AuditEvent.ACTOR_USER if operator else AuditEvent.ACTOR_SCHEDULER,
                    actor_name=actor.get_username() if operator else 'process_job_automations',
                    metadata={'job_id': str(job.pk), 'occurrence_id': str(occurrence.pk),
                        'definition_id': str(definition.pk), 'action_id': action.action_id,
                        'action_version': action.version, 'parameters': snapshot.get('payload', {})})
        if policy_revision and action_id == 'printer_operation_campaign':
            from .printer_campaigns import sync_policy_printer_campaign
            if occurrence.status == 'enqueued':
                # A policy occurrence is the authorization record; the 08D
                # campaign scheduler remains the only AgentJob materializer.
                sync_policy_printer_campaign(occurrence, occurrence_policy_revision, actor,
                    target_state=('ready' if not occurrence.reason else 'waiting_conflict'),
                    reason=occurrence.reason, now=now)
            elif occurrence.status in ('skipped', 'expired', 'blocked'):
                state = ('expired' if occurrence.status == 'expired' else
                         'blocked' if occurrence.status == 'blocked' else 'excluded')
                sync_policy_printer_campaign(occurrence, occurrence_policy_revision, actor,
                    target_state=state, reason=occurrence.reason, now=now)
        occurrence.save()
        audit(definition, 'occurrence', actor, occurrence_id=str(occurrence.pk),
              endpoint_id=str(endpoint.pk), action_id=action_id, action_version=action_version,
              parameters=snapshot.get('payload', {}), status=occurrence.status, reason=occurrence.reason)
    return materialized_occurrences


def _cancel_queued_policy_job(occurrence, error_code):
    if not occurrence.job_id:
        return
    job = AgentJob.objects.select_for_update().filter(pk=occurrence.job_id, status=AgentJob.STATUS_QUEUED).first()
    if not job:
        return
    job.status, job.error_code, job.finished_at = AgentJob.STATUS_CANCELLED, error_code, timezone.now()
    job.save(update_fields=['status', 'error_code', 'finished_at', 'updated_at'])
    AuditEvent.objects.create(event_type='job.cancelled', title='Job de politica cancelado',
        description='A ocorrencia deixou de ser elegivel antes do despacho.', endpoint=job.endpoint,
        actor_type=AuditEvent.ACTOR_SYSTEM, actor_name='Sistema',
        metadata={'job_id': str(job.pk), 'occurrence_id': str(occurrence.pk), 'reason': error_code})


def _finish_waiting_occurrence(occurrence, status, reason, actor=None):
    occurrence.status, occurrence.reason = status, reason
    occurrence.save(update_fields=['status', 'reason'])
    _cancel_queued_policy_job(occurrence, 'POLICY_WINDOW_CLOSED')
    from .models import IntelligentExecutionPolicyRevision
    revision = IntelligentExecutionPolicyRevision.objects.filter(
        policy_id=(occurrence.snapshot or {}).get('policy_id'), revision=occurrence.revision).first()
    if revision:
        evaluation = {'state': 'indeterminate', 'operator': revision.conditions.get('operator', 'all'),
                      'evaluated_at': timezone.now().isoformat(), 'rules': []}
        from .execution_policies import record_occurrence_evaluation
        record_occurrence_evaluation(occurrence, revision, evaluation, status, reason, actor)
        occurrence.save(update_fields=['snapshot'])


def _set_policy_wait_state(occurrence, revision, evaluation, status, reason, actor=None):
    from .execution_policies import record_occurrence_evaluation
    occurrence.status, occurrence.reason = status, reason
    record_occurrence_evaluation(occurrence, revision, evaluation, status, reason, actor)
    occurrence.save(update_fields=['status', 'reason', 'snapshot'])


@transaction.atomic
def control_definition(user, definition_id, action, revision, now=None, request_id=None, endpoint_id=None):
    database_budget()
    now=now or timezone.now()
    authorize(user,'execute_automation' if action in ('run_now','run_now_endpoint') else 'control_automation')
    definition=AutomationDefinition.objects.select_for_update().get(pk=definition_id)
    if type(revision) is not int or revision != definition.revision:
        raise ValueError('revision_conflict')
    from .execution_policies import policy_revision_for_definition
    policy_revision = policy_revision_for_definition(definition)
    if policy_revision:
        authorize(user, 'control_policy')
        if action in ('run_now', 'run_now_endpoint'):
            raise ValueError('intelligent_policy_use_policy_api')
    if action in ('run_now','run_now_endpoint'):
        if definition.state!='active':
            raise ValueError('definition_not_active')
        authorize(user,'add_agentjob')
        try:
            key=str(uuid.UUID(request_id))
        except (ValueError, TypeError, AttributeError):
            raise ValueError('request_id_required') from None
        if action=='run_now_endpoint':
            try:
                endpoint_key=str(uuid.UUID(str(endpoint_id)))
            except (ValueError, TypeError, AttributeError):
                raise ValueError('invalid_endpoint') from None
            assigned=[target for target in definition.targets if target.get('id')==endpoint_key]
            if len(assigned)!=1:
                raise ValueError('endpoint_not_assigned')
            # The snapshot is checked again inside materialize before a job is
            # created. Restricting the target set here prevents an endpoint UI
            # action from materializing work for the rest of a fleet policy.
            materialize(definition,now,now,invocation_key=key,operator=user,target_ids={endpoint_key})
            audit(definition,'run_now_endpoint',user,endpoint_id=endpoint_key,request_id=key,scope='single_endpoint')
            return definition
        materialize(definition,now,now,invocation_key=key,operator=user)
    elif action=='cancel_next' and definition.state in ('active','paused') and definition.next_due_at:
        due=definition.next_due_at
        for target in definition.targets:
            identity=uuid.uuid5(definition.pk,f'{definition.revision}:{due.isoformat()}:{target["id"]}')
            AutomationOccurrence.objects.get_or_create(pk=identity,defaults={'definition':definition,'revision':definition.revision,
                'scheduled_for':due,'endpoint_id':target['id'],'expires_at':due+timedelta(seconds=definition.validity_seconds),
                'status':'cancelled','reason':'operator_cancelled','snapshot':{'target':target,'name':definition.name,'job_type':definition.job_type}})
    elif action=='pause' and definition.state=='active':
        definition.state='paused'
    elif action=='resume' and definition.state=='paused':
        definition.state='active'
        definition.retry_count=0
        definition.retry_at=None
        definition.last_error=''
        policy_revision = None
        try:
            from .execution_policies import policy_revision_for_definition
            policy_revision = policy_revision_for_definition(definition)
        except ImportError:
            pass
        if policy_revision and policy_revision.trigger == 'manual':
            definition.next_due_at=None
        else:
            definition.next_due_at=slot(definition,now,inclusive=True)
            if not definition.next_due_at:
                definition.state='finished'
    elif action=='cancel' and definition.state not in ('cancelled','finished'):
        definition.state='cancelled'
        definition.next_due_at=None
        for job in AgentJob.objects.select_for_update().filter(automation_occurrence__definition=definition,status='queued').order_by('pk'):
            job.status='cancelled'
            job.finished_at=now
            job.save(update_fields=['status','finished_at','updated_at'])
            job.automation_occurrence.status='cancelled'
            job.automation_occurrence.reason='definition_cancelled'
            job.automation_occurrence.save(update_fields=['status','reason'])
            AuditEvent.objects.create(event_type='job.cancelled',title='Automacao cancelada antes do despacho',description='Cancelamento autorizado.',
                endpoint=job.endpoint,actor_type=AuditEvent.ACTOR_USER,actor_name=user.get_username(),metadata={'job_id':str(job.pk)})
        AutomationOccurrence.objects.filter(definition=definition,
            status__in=('waiting_condition', 'waiting_online')).update(
            status='cancelled', reason='definition_cancelled')
    else:
        raise ValueError('invalid_state_transition')
    definition.save()
    audit(definition,action,user)
    return definition


@transaction.atomic
def cancel_occurrence(user, occurrence_id):
    database_budget()
    authorize(user,'control_automation')
    # Lock parent first, like scheduler/edit. Sent/running jobs are never claimed cancelled.
    parent=AutomationOccurrence.objects.values_list('definition_id',flat=True).get(pk=occurrence_id)
    definition=AutomationDefinition.objects.select_for_update().get(pk=parent)
    occurrence=AutomationOccurrence.objects.select_for_update().get(pk=occurrence_id)
    if occurrence.status not in ('pending','enqueued','cancelled'):
        return False
    if occurrence.job_id:
        job=AgentJob.objects.select_for_update().get(pk=occurrence.job_id)
        if job.status=='cancelled' and occurrence.status=='cancelled':
            return True
        if job.status != 'queued':
            audit(definition,'cancel_refused',user,occurrence_id=str(occurrence.pk),reason='already_dispatched')
            return False
        job.status='cancelled'
        job.finished_at=timezone.now()
        job.save(update_fields=['status','finished_at','updated_at'])
        AuditEvent.objects.create(event_type='job.cancelled',title='Job cancelado antes do despacho',description='Cancelamento de ocorrencia.',
            endpoint=job.endpoint,actor_type=AuditEvent.ACTOR_USER,actor_name=user.get_username(),metadata={'job_id':str(job.pk)})
    occurrence.status='cancelled'
    occurrence.reason='operator_cancelled'
    occurrence.save(update_fields=['status','reason'])
    audit(definition,'occurrence_cancelled',user,occurrence_id=str(occurrence.pk))
    return True


def automation_scheduler_enabled():
    """Whether any independently gated backend scheduler work is enabled."""
    ad_config = getattr(settings, 'AD_AUTH_CONFIG', {}) or {}
    return bool(
        getattr(settings, 'NIGHTOWL_JOB_AUTOMATIONS_ENABLED', False)
        or getattr(settings, 'NIGHTOWL_PERSISTED_TELEMETRY_ANALYSIS_SCHEDULER_ENABLED', False)
        or (ad_config.get('ENABLED') and ad_config.get('COMPUTER_DISCOVERY_ENABLED'))
    )


def _try_automation_scheduler_lock():
    """Use one PostgreSQL session lock to prevent overlapping backend rounds."""
    if connection.vendor != 'postgresql':
        return True
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_try_advisory_lock(%s)', [AUTOMATION_SCHEDULER_LOCK_ID])
        return bool(cursor.fetchone()[0])


def _release_automation_scheduler_lock():
    if connection.vendor != 'postgresql':
        return
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_unlock(%s)', [AUTOMATION_SCHEDULER_LOCK_ID])
    except Exception:
        # Closing the session releases a session-level lock. Do not hide the
        # scheduler's original result when a connection is already unusable.
        connection.close()


def _record_scheduler_round_health(started_at, started_ns, *, result=None, error=None):
    duration_ms = max(0, (time.monotonic_ns() - started_ns) // 1_000_000)
    with transaction.atomic():
        health, _ = AutomationSchedulerHealth.objects.select_for_update().get_or_create(key='jobs')
        health.last_started_at = started_at
        health.last_duration_ms = duration_ms
        if error is not None:
            health.last_attempt_status = 'failed'
            health.consecutive_systemic_failures += 1
            health.last_failure_class = 'database' if isinstance(error, OperationalError) else 'scheduler'
            health.last_failure_code = ('database_operation_failed' if isinstance(error, OperationalError)
                                        else 'scheduler_round_failed')
        else:
            result = result or {}
            health.last_attempt_status = 'partial' if result.get('failed', 0) else 'completed'
            health.processed = int(result.get('processed', 0))
            health.failed = int(result.get('failed', 0))
            if result.get('failed', 0):
                # Endpoint/work-item failures are visible but do not count as
                # consecutive systemic scheduler failures.
                health.consecutive_systemic_failures = 0
                health.last_failure_class = 'work_item'
                health.last_failure_code = 'scheduler_round_partial_failure'
            else:
                health.last_success_at = timezone.now()
                health.consecutive_systemic_failures = 0
                health.last_failure_class = ''
                health.last_failure_code = ''
        health.save(update_fields=[
            'last_started_at', 'last_duration_ms', 'last_attempt_status', 'processed', 'failed',
            'last_success_at', 'consecutive_systemic_failures', 'last_failure_class', 'last_failure_code',
        ])
    return duration_ms


def scheduler_round(now=None, limit=20, analysis_dry_run=False):
    """Run one bounded round, with cross-process serialization on PostgreSQL."""
    now = now or timezone.now()
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('invalid_batch_limit')
    jobs_enabled = getattr(settings, 'NIGHTOWL_JOB_AUTOMATIONS_ENABLED', False)
    analysis_enabled = getattr(settings, 'NIGHTOWL_PERSISTED_TELEMETRY_ANALYSIS_SCHEDULER_ENABLED', False)
    ad_config = getattr(settings, 'AD_AUTH_CONFIG', {}) or {}
    ad_enabled = bool(ad_config.get('ENABLED') and ad_config.get('COMPUTER_DISCOVERY_ENABLED'))

    # The explicit telemetry preview is its own read-only path and must never
    # be represented as a general automation dry-run.
    if analysis_dry_run or (not jobs_enabled and not ad_enabled):
        return _scheduler_round_impl(now=now, limit=limit, analysis_dry_run=analysis_dry_run)

    started_at = timezone.now()
    started_ns = time.monotonic_ns()
    acquired = _try_automation_scheduler_lock()
    if not acquired:
        return {'mode': 'already_running', 'processed': 0, 'failed': 0}
    try:
        try:
            result = _scheduler_round_impl(now=now, limit=limit, analysis_dry_run=analysis_dry_run)
        except Exception as error:
            _record_scheduler_round_health(started_at, started_ns, error=error)
            raise
        health_result = result.pop('_scheduler_health', None)
        _record_scheduler_round_health(started_at, started_ns, result=health_result or result)
        return result
    finally:
        _release_automation_scheduler_lock()


def _scheduler_round_impl(now=None, limit=20, analysis_dry_run=False):
    jobs_enabled = getattr(settings,'NIGHTOWL_JOB_AUTOMATIONS_ENABLED',False)
    analysis_enabled = getattr(settings,'NIGHTOWL_PERSISTED_TELEMETRY_ANALYSIS_SCHEDULER_ENABLED',False)
    ad_config = getattr(settings, 'AD_AUTH_CONFIG', {}) or {}
    ad_enabled = bool(ad_config.get('ENABLED') and ad_config.get('COMPUTER_DISCOVERY_ENABLED'))
    if not jobs_enabled and not analysis_enabled and not ad_enabled and not analysis_dry_run:
        raise ValueError('scheduler_disabled')
    now=now or timezone.now()
    if type(limit) is not int or not 1<=limit<=100:
        raise ValueError('invalid_batch_limit')
    if analysis_dry_run:
        from .telemetry_persisted_analysis import scheduled_analysis_round
        analysis = scheduled_analysis_round(now=now, limit=limit, dry_run=True)
        return {'processed': 0, 'failed': 0, 'telemetry_analysis': analysis}
    ad_scope_sync = {'status': 'disabled'}
    if ad_enabled:
        try:
            from .ad_policy_scopes import synchronize_if_due
            ad_scope_sync = synchronize_if_due(now)
        except Exception:
            # AD discovery is fail-closed for policy materialization, but must
            # not prevent unrelated automation and telemetry work from progressing.
            ad_scope_sync = {'status': 'failed', 'error_code': 'ad_scope_sync_failed'}
    if not jobs_enabled:
        result = {'processed': 0, 'failed': int(ad_scope_sync.get('status') == 'failed'),
                  'ad_scope_sync': ad_scope_sync,
                  '_scheduler_health': {'processed': 0,
                                        'failed': int(ad_scope_sync.get('status') == 'failed')}}
        if analysis_enabled:
            from .telemetry_persisted_analysis import scheduled_analysis_round
            analysis = scheduled_analysis_round(
                now=now, limit=min(limit, TELEMETRY_ANALYSIS_MAX_PER_ROUND))
            result['processed'] += analysis['processed']
            result['failed'] += analysis['failed']
            result['telemetry_analysis'] = analysis
        return result
    health,_=AutomationSchedulerHealth.objects.get_or_create(key='jobs')
    health.last_started_at=now
    health.save(update_fields=['last_started_at'])
    # Expire waiting/delivered work even if no endpoint reconnects to pull it.
    with transaction.atomic():
        database_budget()
        stale=AgentJob.objects.filter(automation_occurrence__isnull=False,status__in=('queued','sent'),expires_at__lte=now)
        stale=stale.select_for_update(skip_locked=True) if connection.features.has_select_for_update_skip_locked else stale.select_for_update()
        for job in stale.order_by('pk')[:100]:
            job.status='expired'
            job.error_code='AUTOMATION_WINDOW_ELAPSED'
            job.finished_at=now
            job.save(update_fields=['status','error_code','finished_at','updated_at'])
            try:
                occurrence = job.automation_occurrence
            except AutomationOccurrence.DoesNotExist:
                occurrence = None
            if occurrence and occurrence.status not in ('cancelled', 'blocked', 'skipped', 'expired'):
                occurrence.status = 'expired'
                occurrence.reason = 'window_elapsed'
                occurrence.save(update_fields=['status', 'reason'])
            AuditEvent.objects.create(event_type='job.expired',title='Janela da automacao encerrada',description='Nenhuma execucao tardia autorizada.',
                endpoint=job.endpoint,actor_type=AuditEvent.ACTOR_SCHEDULER,actor_name='process_job_automations',metadata={'job_id':str(job.pk)})
    ids=list(AutomationDefinition.objects.filter(Q(retry_at__isnull=True)|Q(retry_at__lte=now),state='active',next_due_at__lte=now).order_by('next_due_at').values_list('pk',flat=True)[:limit])
    processed=failed=0
    for pk in ids:
        try:
            with transaction.atomic():
                database_budget()
                query=AutomationDefinition.objects.filter(pk=pk,state='active',next_due_at__lte=now)
                definition=query.select_for_update(skip_locked=True).first() if connection.features.has_select_for_update_skip_locked else query.select_for_update().first()
                if not definition or (definition.retry_at and definition.retry_at>now):
                    continue
                due=latest_due(definition,now)
                materialize(definition,due,now)
                definition.next_due_at=slot(definition,due)
                definition.last_processed_at=now
                definition.retry_count=0
                definition.retry_at=None
                definition.last_error=''
                if not definition.next_due_at:
                    definition.state='finished'
                definition.save()
                processed+=1
        except AgentMachine.DoesNotExist:
            with transaction.atomic():
                database_budget()
                definition=AutomationDefinition.objects.select_for_update().get(pk=pk)
                definition.state='paused'
                definition.last_error='definition_target_unavailable'
                definition.save(update_fields=['state','last_error','updated_at'])
                audit(definition,'blocked',reason=definition.last_error)
            failed+=1
        except OperationalError:
            # No partial jobs survive the rolled-back transaction. No raw DB messages.
            with transaction.atomic():
                database_budget()
                definition=AutomationDefinition.objects.select_for_update().get(pk=pk)
                if definition.state!='active' or not definition.next_due_at or definition.next_due_at>now:
                    continue
                definition.retry_count+=1
                definition.retry_at=now+timedelta(seconds=min(900,15*2**min(definition.retry_count,6)))
                definition.last_error='database_transient_failure'
                if definition.retry_count>=5:
                    definition.state='paused'
                definition.save()
                audit(definition,'retry',attempt=definition.retry_count,reason=definition.last_error,state=definition.state)
            failed+=1
        except ValueError as error:
            code = str(error)
            if not code.startswith('ad_scope_'):
                raise
            with transaction.atomic():
                database_budget()
                definition = AutomationDefinition.objects.select_for_update().get(pk=pk)
                if definition.state != 'active' or not definition.next_due_at or definition.next_due_at > now:
                    continue
                definition.retry_at = now + timedelta(minutes=5)
                definition.last_error = code[:120]
                definition.save(update_fields=['retry_at', 'last_error', 'updated_at'])
                audit(definition, 'scope_wait', reason=code)
            failed += 1
    from .restart_management import process_pending_restart_intents
    restart_intents = process_pending_restart_intents(now=now, limit=min(100, limit * 5))
    from .execution_policies import reevaluate_waiting_policy_occurrences
    waiting_policy_occurrences = reevaluate_waiting_policy_occurrences(now=now, limit=min(100, limit * 5))
    changes={'processed':processed,'failed':failed}
    if not failed:
        changes['last_success_at']=now
    AutomationSchedulerHealth.objects.filter(key='jobs').update(**changes)
    job_failed = failed + int(ad_scope_sync.get('status') == 'failed')
    result={'processed':processed,'failed':job_failed,
            'ad_scope_sync': ad_scope_sync,
            'policy_occurrences_rechecked':waiting_policy_occurrences,
            'restart_intents': restart_intents,
            '_scheduler_health': {'processed': processed, 'failed': job_failed}}
    if analysis_enabled or analysis_dry_run:
        from .telemetry_persisted_analysis import scheduled_analysis_round
        analysis = scheduled_analysis_round(
            now=now, limit=min(limit, TELEMETRY_ANALYSIS_MAX_PER_ROUND),
            dry_run=True if analysis_dry_run else None)
        result['telemetry_analysis'] = analysis
        if not analysis_dry_run:
            result['processed'] += analysis['processed']
            result['failed'] += analysis['failed']
    return result


def validate_scheduled_dispatch(job):
    """Recheck immutable target and current rights before delivery and true start."""
    try:
        occurrence=job.automation_occurrence
    except AutomationOccurrence.DoesNotExist:
        return
    from django.contrib.auth import get_user_model
    user=get_user_model().objects.filter(pk=occurrence.snapshot.get('owner_id')).first()
    authorize(user,'add_agentjob')
    endpoint_identity(job.endpoint,occurrence.snapshot['target'])
    action_id = occurrence.snapshot.get('action_id', occurrence.snapshot.get('job_type'))
    action_version = occurrence.snapshot.get('action_version', 1)
    action = get_action(action_id, action_version)
    expected_job_type = 'operational_action' if action_id in {'windows_update_install', 'disk_cleanup', 'windows_restart', 'run_approved_script'} else action_id
    if action is None or action.action_id != action_id or job.job_type != expected_job_type:
        raise ValueError('automation_action_version_unavailable')
    payload=validate_payload(action_id,occurrence.snapshot.get('payload',{}),version=action_version)
    if action_id == 'windows_restart' and occurrence.snapshot.get('policy_id'):
        from .restart_management import normalize_parameters
        payload = normalize_parameters(payload, policy=True)
    if job.job_type == 'operational_action' and action_id in {'windows_update_install', 'disk_cleanup', 'windows_restart', 'run_approved_script'}:
        from .models import IntelligentExecutionPolicyRevision
        from .execution_policies import policy_revision_for_definition
        revision = policy_revision_for_definition(occurrence.definition)
        revision = (revision if revision and revision.revision == occurrence.revision else
                    IntelligentExecutionPolicyRevision.objects.filter(
                        policy_id=(occurrence.snapshot or {}).get('policy_id'), revision=occurrence.revision).first())
        if revision is None:
            raise ValueError('execution_policy_revision_unavailable')
        payload = {
            'action_id': action_id, 'action_version': action_version, 'parameters': payload,
            'policy_context': {
                'occurrence_id': str(occurrence.pk), 'revision': occurrence.revision,
                'expires_at': occurrence.expires_at.isoformat(), 'conditions': revision.conditions,
                'condition_handling': revision.condition_handling,
            },
        }
        if action_id == 'windows_restart':
            restart_context = job.payload.get('restart_context') if isinstance(job.payload, dict) else None
            if not isinstance(restart_context, dict):
                raise ValueError('restart_context_invalid')
            payload['restart_context'] = restart_context
    if action_id=='ping':
        endpoint=job.endpoint
        payload['target']=endpoint.hostname.rstrip('.') + ('.'+endpoint.domain.rstrip('.') if endpoint.domain and not endpoint.hostname.lower().endswith('.'+endpoint.domain.lower()) else '')
    if (job.job_type!=expected_job_type or job.payload!=payload or
            job.expires_at!=occurrence.expires_at or timezone.now()<occurrence.scheduled_for):
        raise ValueError('automation_job_contract_changed')
    if not known_v2(job.endpoint):
        raise ValueError('jobs_v2_capability_unconfirmed')
    from .execution_policies import revalidate_policy_dispatch
    revalidate_policy_dispatch(job, occurrence)
