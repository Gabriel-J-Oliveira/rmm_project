"""Typed, fail-closed conditions and policy lifecycle on the automation runner."""
import hashlib
import json
import math
import re
from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from .models import (AgentJob, AgentMachine, AutomationDefinition, AutomationOccurrence,
                     AuditEvent, EndpointPerformanceSample, IntelligentExecutionPolicy,
                     IntelligentExecutionPolicyRevision, InventorySnapshot)

FRESH_MINUTES = 15
MAX_RULES = 12
MAX_TARGETS = 50


class AutomationDispatchDeferred(Exception):
    """Keep a queued policy job pending without returning it to the endpoint."""
NUMERIC_COMPARATORS = {'eq', 'ne', 'gt', 'gte', 'lt', 'lte'}
BOOLEAN_COMPARATORS = {'eq', 'ne'}
SIGNALS = {
    'endpoint.online': {'type': 'boolean', 'unit': '', 'label': 'Endpoint online',
                        'source': 'AgentMachine.status/last_seen_at', 'freshness_seconds': FRESH_MINUTES * 60,
                        'comparators': sorted(BOOLEAN_COMPARATORS)},
    'telemetry.cpu_percent': {'type': 'number', 'unit': '%', 'label': 'Uso de CPU',
                              'source': 'EndpointPerformanceSample continuous v2',
                              'freshness_seconds': FRESH_MINUTES * 60,
                              'minimum': 0, 'maximum': 100,
                              'comparators': sorted(NUMERIC_COMPARATORS)},
    'telemetry.memory_used_percent': {'type': 'number', 'unit': '%', 'label': 'Memoria usada',
                                      'source': 'EndpointPerformanceSample continuous v2',
                                      'freshness_seconds': FRESH_MINUTES * 60,
                                      'minimum': 0, 'maximum': 100,
                                      'comparators': sorted(NUMERIC_COMPARATORS)},
    'inventory.disk_min_free_percent': {'type': 'number', 'unit': '%',
                                        'label': 'Menor espaco livre entre os volumes',
                                        'source': 'InventorySnapshot com observacao de disco validada',
                                        'freshness_seconds': 24 * 60 * 60,
                                        'minimum': 0, 'maximum': 100,
                                        'comparators': sorted(NUMERIC_COMPARATORS)},
}


def serialize_signals():
    return [{'id': key, **value} for key, value in SIGNALS.items()]


def validate_conditions(value):
    if value in (None, {}):
        return {'operator': 'all', 'rules': []}
    if not isinstance(value, dict) or set(value) != {'operator', 'rules'}:
        raise ValueError('invalid_policy_conditions')
    operator, rules = value['operator'], value['rules']
    if operator not in ('all', 'any') or not isinstance(rules, list) or len(rules) > MAX_RULES:
        raise ValueError('invalid_policy_conditions')
    normalized = []
    for rule in rules:
        if not isinstance(rule, dict) or set(rule) != {'signal', 'comparator', 'value'}:
            raise ValueError('invalid_policy_conditions')
        signal = SIGNALS.get(rule['signal'])
        if not signal or rule['comparator'] not in signal['comparators']:
            raise ValueError('invalid_policy_conditions')
        expected = rule['value']
        if signal['type'] == 'boolean':
            valid = type(expected) is bool
        else:
            valid = (type(expected) in (int, float) and math.isfinite(expected)
                     and signal['minimum'] <= expected <= signal['maximum'])
        if not valid:
            raise ValueError('invalid_policy_conditions')
        normalized.append({'signal': rule['signal'], 'comparator': rule['comparator'], 'value': expected})
    return {'operator': operator, 'rules': normalized}


def _unknown(signal, reason, observed_at=None, now=None):
    age = (now - observed_at).total_seconds() if now and observed_at else None
    return {'state': 'indeterminate', 'reason': reason, 'value': None,
            'observed_at': observed_at.isoformat() if observed_at else None,
            'age_seconds': max(0, int(age)) if age is not None else None, 'source': signal['source']}


def _known(signal, value, observed_at, now):
    age = (now - observed_at).total_seconds() if observed_at else None
    if age is None or age < 0:
        return _unknown(signal, 'observation_time_invalid', observed_at, now)
    if age > signal['freshness_seconds']:
        return _unknown(signal, 'signal_stale', observed_at, now)
    return {'state': 'known', 'reason': '', 'value': value,
            'observed_at': observed_at.isoformat(), 'age_seconds': int(age), 'source': signal['source']}


def _current_identity_heartbeat(endpoint, now):
    if not endpoint.machine_id or not endpoint.agent_version:
        return None
    from .identity import machine_id_matches, machine_name_matches
    if (machine_id_matches(endpoint.machine_id).count() != 1
            or machine_name_matches(endpoint.hostname, endpoint.domain).count() != 1):
        return None
    return InventorySnapshot.objects.filter(
        machine=endpoint, raw_payload__snapshot_source='heartbeat',
        raw_payload__machine_id=endpoint.machine_id,
        raw_payload__agent_version=endpoint.agent_version,
        received_at__gte=now - timedelta(seconds=FRESH_MINUTES * 60),
        received_at__lte=now,
    ).order_by('-received_at', '-pk').first()


def _read_signal(endpoint, signal_id, now):
    signal = SIGNALS[signal_id]
    if signal_id == 'endpoint.online':
        observed = endpoint.last_seen_at
        if not observed or endpoint.status not in (AgentMachine.STATUS_ONLINE, AgentMachine.STATUS_OFFLINE):
            return _unknown(signal, 'signal_missing', observed, now)
        reading = _known(signal, endpoint.status == AgentMachine.STATUS_ONLINE, observed, now)
        if reading['state'] == 'known' and endpoint.status == AgentMachine.STATUS_ONLINE and reading['value'] is False:
            return _unknown(signal, 'endpoint_status_conflict', observed, now)
        return reading
    if signal_id in ('telemetry.cpu_percent', 'telemetry.memory_used_percent'):
        heartbeat = _current_identity_heartbeat(endpoint, now)
        if not heartbeat:
            return _unknown(signal, 'endpoint_identity_unconfirmed', now=now)
        row = EndpointPerformanceSample.objects.filter(
            endpoint=endpoint, schema_version=2, window_end_at__isnull=False,
            window_end_at__lte=now, created_at__gte=heartbeat.received_at,
        ).order_by('-window_end_at', '-created_at').first()
        if not row:
            return _unknown(signal, 'signal_missing', now=now)
        value = row.cpu_percent if signal_id.endswith('cpu_percent') else row.memory_used_percent
        if (value is None or isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or not 0 <= value <= 100):
            return _unknown(signal, 'signal_invalid', row.window_end_at, now)
        return _known(signal, float(value), row.window_end_at, now)
    if signal_id == 'inventory.disk_min_free_percent':
        if not _current_identity_heartbeat(endpoint, now):
            return _unknown(signal, 'endpoint_identity_unconfirmed', now=now)
        snapshot = InventorySnapshot.objects.filter(
            machine=endpoint, raw_payload__machine_id=endpoint.machine_id,
            raw_payload__agent_version=endpoint.agent_version,
        ).order_by('-received_at', '-pk').first()
        if not snapshot:
            return _unknown(signal, 'endpoint_identity_unconfirmed', now=now)
        from .alert_policy_engine import _inventory_timestamp
        observed = _inventory_timestamp(SimpleNamespace(metric='disk'), snapshot)
        if not observed:
            return _unknown(signal, 'inventory_observation_unknown', snapshot.received_at, now)
        disks = snapshot.disks
        if not isinstance(disks, list) or not disks:
            return _unknown(signal, 'signal_missing', observed, now)
        free_percentages = []
        for disk in disks:
            if not isinstance(disk, dict):
                return _unknown(signal, 'inventory_disk_invalid', observed, now)
            size, free = disk.get('size_bytes'), disk.get('free_bytes')
            if (type(size) is not int or type(free) is not int or size <= 0 or free < 0 or free > size):
                return _unknown(signal, 'inventory_disk_invalid', observed, now)
            free_percentages.append(free * 100.0 / size)
        return _known(signal, min(free_percentages), observed, now)
    return _unknown(signal, 'signal_unavailable', now=now)


def _compare(actual, comparator, expected):
    return {'eq': lambda: actual == expected, 'ne': lambda: actual != expected,
            'gt': lambda: actual > expected, 'gte': lambda: actual >= expected,
            'lt': lambda: actual < expected, 'lte': lambda: actual <= expected}[comparator]()


def evaluate_conditions(endpoint, conditions, now=None):
    now = now or timezone.now()
    conditions = validate_conditions(conditions)
    if not conditions['rules']:
        return {'state': 'met', 'operator': conditions['operator'], 'evaluated_at': now.isoformat(), 'rules': []}
    rows = []
    for rule in conditions['rules']:
        reading = _read_signal(endpoint, rule['signal'], now)
        state = ('indeterminate' if reading['state'] != 'known' else
                 'met' if _compare(reading['value'], rule['comparator'], rule['value']) else 'not_met')
        rows.append({'signal': rule['signal'], 'comparator': rule['comparator'], 'expected': rule['value'],
                     'actual': reading['value'], 'state': state, 'reason': reading['reason'],
                     'observed_at': reading['observed_at'], 'age_seconds': reading['age_seconds'],
                     'source': reading['source']})
    states = [row['state'] for row in rows]
    if conditions['operator'] == 'all':
        overall = 'not_met' if 'not_met' in states else 'indeterminate' if 'indeterminate' in states else 'met'
    else:
        overall = 'met' if 'met' in states else 'indeterminate' if 'indeterminate' in states else 'not_met'
    return {'state': overall, 'operator': conditions['operator'], 'evaluated_at': now.isoformat(), 'rules': rows}


def _policy_action_reason(user, endpoint, action):
    from .automation import endpoint_identity, known_v2
    try:
        endpoint_identity(endpoint)
    except ValueError as error:
        return str(error)
    printer_waiting_offline = (action.action_id == 'printer_operation_campaign'
        and (endpoint.status != AgentMachine.STATUS_ONLINE or not endpoint.last_seen_at
             or endpoint.last_seen_at < timezone.now() - timedelta(minutes=15)))
    if not known_v2(endpoint) and not printer_waiting_offline:
        return 'jobs_v2_capability_unconfirmed'
    if action.action_id == 'printer_operation_campaign':
        if (not getattr(settings, 'NIGHTOWL_PRINTER_POLICY_CAMPAIGNS_ENABLED', False)
                or not getattr(settings, 'NIGHTOWL_PRINTER_CAMPAIGNS_ENABLED', False)
                or not getattr(settings, 'NIGHTOWL_PRINTER_OPERATIONS_ENABLED', False)
                or not getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED', False)):
            return 'printer_policy_campaigns_disabled'
        allowed = getattr(settings, 'NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS', ())
        try:
            allowed_ids = {str(UUID(str(value))) for value in allowed}
        except (ValueError, TypeError, AttributeError):
            return 'printer_operations_configuration_invalid'
        if not allowed_ids or str(endpoint.pk) not in allowed_ids:
            return 'endpoint_not_allowed'
        from .operational_actions import authorize_scope
        try:
            authorize_scope(user, endpoint, 'printer_profile_operation', {'operation': 'campaign'})
        except (PermissionError, ValueError):
            return 'action_scope_forbidden'
    if action.action_id == 'windows_update_install':
        if (not getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED', False)
                or not getattr(settings, 'NIGHTOWL_WINDOWS_UPDATE_INSTALL_ENABLED', False)):
            return 'windows_update_install_disabled'
        allowed = {str(item) for item in getattr(settings, 'NIGHTOWL_WINDOWS_UPDATE_INSTALL_ALLOWED_ENDPOINT_IDS', ())}
        if str(endpoint.pk) not in allowed:
            return 'endpoint_not_allowed'
    elif action.action_id == 'disk_cleanup':
        if (not getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED', False)
                or not getattr(settings, 'NIGHTOWL_DISK_CLEANUP_ENABLED', False)):
            return 'disk_cleanup_disabled'
        allowed = {str(item) for item in getattr(settings, 'NIGHTOWL_DISK_CLEANUP_ALLOWED_ENDPOINT_IDS', ())}
        if str(endpoint.pk) not in allowed:
            return 'endpoint_not_allowed'
        if not user.has_perm('agents.change_agentmachine'):
            return 'action_permission_required'
    for permission in action.required_permissions:
        if not user.has_perm(permission):
            return 'action_permission_required'
    mode_capabilities = action.mode_capabilities.get('automation', ('jobs_protocol_v2',))
    from .internal_jobs import internal_capability
    for capability in mode_capabilities:
        if capability in ('jobs_protocol_v2', 'job_protocol_v2'):
            if not known_v2(endpoint) and not printer_waiting_offline:
                return 'action_capability_unconfirmed'
        elif not internal_capability(endpoint, capability) and not printer_waiting_offline:
            return 'action_capability_unconfirmed'
    if any(not any(internal_capability(endpoint, cap) for cap in group)
           for group in action.capability_any_of):
        return 'action_capability_unconfirmed'
    return ''


def _normalize_policy_data(user, data, now, *, editing=False):
    from .automation import authorize, validate_payload
    if not isinstance(data, dict):
        raise ValueError('invalid_policy')
    allowed = {'name', 'description', 'action_id', 'action_version', 'parameters', 'endpoint_ids',
               'trigger', 'schedule', 'timezone', 'starts_at', 'ends_at', 'window_seconds',
               'conditions', 'concurrency_limit', 'offline_policy', 'condition_handling', 'scope_spec'}
    if set(data) - allowed:
        raise ValueError('invalid_policy')
    authorize(user, 'add_agentjob')
    authorize(user, 'execute_policy')
    authorize(user, 'change_automationdefinition' if editing else 'add_automationdefinition')
    authorize(user, 'change_intelligentexecutionpolicy' if editing else 'add_intelligentexecutionpolicy')
    name = data.get('name')
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 120:
        raise ValueError('invalid_name')
    description = data.get('description', '')
    if not isinstance(description, str) or len(description) > 2000:
        raise ValueError('invalid_description')
    action_id, action_version = data.get('action_id'), data.get('action_version')
    from .native_actions import get_action
    action = get_action(action_id, action_version)
    current_action = get_action(action_id)
    if (not action or not action.available or 'automation' not in action.execution_modes
            or not current_action or current_action.version != action_version):
        raise ValueError('automation_action_version_unavailable')
    for permission in action.required_permissions:
        if not user.has_perm(permission):
            raise PermissionError('automation_forbidden')
    parameters = validate_payload(action_id, data.get('parameters', {}), version=action_version)
    if action_id == 'printer_operation_campaign':
        # Bind the policy to an exact, approved profile revision at authoring
        # time. The campaign service revalidates the same revision at runtime.
        from .printer_operations import _snapshot
        _snapshot(parameters['profile_id'], parameters['profile_revision'])
    trigger = data.get('trigger')
    if trigger not in ('manual', 'recurring'):
        raise ValueError('invalid_policy_trigger')
    timezone_name = data.get('timezone', 'America/Sao_Paulo')
    if trigger == 'manual':
        schedule = {'kind': 'once'}
        starts_at = now.isoformat()
        ends_at = None
    else:
        schedule = data.get('schedule')
        if not isinstance(schedule, dict) or schedule.get('kind') not in ('daily', 'weekly', 'monthly', 'interval'):
            raise ValueError('invalid_policy_schedule')
        starts_at = data.get('starts_at')
        ends_at = data.get('ends_at')
    window = data.get('window_seconds', 900)
    concurrency = data.get('concurrency_limit', 1)
    if type(window) is not int or not 60 <= window <= 86400:
        raise ValueError('invalid_policy_window')
    if type(concurrency) is not int or not 1 <= concurrency <= 25:
        raise ValueError('invalid_policy_concurrency')
    offline_policy = data.get('offline_policy', 'wait')
    if offline_policy not in ('wait', 'skip', 'expire'):
        raise ValueError('invalid_offline_policy')
    handling = data.get('condition_handling', 'wait')
    if handling not in ('wait', 'ignore'):
        raise ValueError('invalid_condition_handling')
    conditions = validate_conditions(data.get('conditions'))
    from .ad_policy_scopes import normalize_scope_spec, resolve_scope_spec
    scope_spec = normalize_scope_spec(data.get('scope_spec'))
    resolved_scope = None
    ids = data.get('endpoint_ids')
    target_limit = 1000 if action_id == 'printer_operation_campaign' else MAX_TARGETS
    if not isinstance(ids, list):
        raise ValueError('invalid_targets')
    try:
        manual_ids = [str(UUID(str(item))) for item in ids]
    except (ValueError, TypeError, AttributeError):
        raise ValueError('invalid_targets') from None
    if len(set(manual_ids)) != len(manual_ids):
        raise ValueError('duplicate_targets')
    if scope_spec is None:
        if not 1 <= len(manual_ids) <= target_limit:
            raise ValueError('invalid_targets')
        parsed_ids = manual_ids
    else:
        if set(manual_ids) != set(scope_spec['include']['endpoint_ids']):
            raise ValueError('ad_scope_manual_targets_mismatch')
        resolved_scope = resolve_scope_spec(scope_spec, now)
        parsed_ids = [row['target']['id'] for row in resolved_scope['targets']]
        scope_limit = 1000 if action_id == 'printer_operation_campaign' else 5000
        if len(parsed_ids) > scope_limit:
            raise ValueError('ad_scope_target_limit_exceeded')
    definition_data = {
        'name': name.strip(), 'job_type': action_id, 'payload': parameters,
        'endpoint_ids': parsed_ids, 'schedule': schedule,
        'timezone': timezone_name, 'starts_at': starts_at, 'ends_at': ends_at,
        'validity_seconds': window, 'offline_policy': offline_policy,
    }
    return {'name': name.strip(), 'description': description, 'action': action,
            'action_id': action_id, 'action_version': action_version, 'parameters': parameters,
            'endpoint_ids': parsed_ids, 'trigger': trigger, 'schedule': schedule,
            'timezone': timezone_name, 'starts_at': starts_at, 'ends_at': ends_at,
            'window_seconds': window, 'conditions': conditions, 'concurrency_limit': concurrency,
            'offline_policy': offline_policy, 'condition_handling': handling,
            'scope_spec': scope_spec,
            'resolved_scope': resolved_scope,
            'definition_data': definition_data}


def _validated_values(user, normalized, now):
    from .automation import clean_definition
    return clean_definition(normalized['definition_data'], user, now,
                            allow_empty_targets=normalized['scope_spec'] is not None)


@transaction.atomic
def preview_execution_policy(user, data, now=None):
    from .automation import ACTIVE, authorize, online
    now = now or timezone.now()
    authorize(user, 'view_agentmachine')
    normalized = _normalize_policy_data(user, data, now)
    values = _validated_values(user, normalized, now)
    endpoints = {str(item.pk): item for item in AgentMachine.objects.filter(
        pk__in=[target['id'] for target in values['targets']])}
    rows = []
    for target in values['targets']:
        endpoint = endpoints.get(target['id'])
        if endpoint is None:
            rows.append({'endpoint_id': target['id'], 'hostname': target.get('hostname', ''),
                         'state': 'blocked', 'reason': 'endpoint_not_found', 'condition': None})
            continue
        reason = _policy_action_reason(user, endpoint, normalized['action'])
        if reason:
            rows.append({'endpoint_id': str(endpoint.pk), 'hostname': endpoint.hostname,
                         'state': 'blocked', 'reason': reason, 'condition': None})
            continue
        if endpoint.jobs.filter(status__in=ACTIVE).exists():
            rows.append({'endpoint_id': str(endpoint.pk), 'hostname': endpoint.hostname,
                         'state': 'blocked', 'reason': 'overlap_blocked', 'condition': None})
            continue
        condition = evaluate_conditions(endpoint, normalized['conditions'], now)
        if condition['state'] != 'met':
            state = ('waiting_condition' if normalized['condition_handling'] == 'wait'
                     else 'ignored')
            rows.append({'endpoint_id': str(endpoint.pk), 'hostname': endpoint.hostname,
                         'state': state, 'reason': 'condition_' + condition['state'],
                         'condition': condition})
            continue
        if not online(endpoint, now):
            state = 'waiting_online' if normalized['offline_policy'] == 'wait' else 'excluded'
            reason = 'endpoint_offline'
        else:
            state, reason = 'eligible', ''
        rows.append({'endpoint_id': str(endpoint.pk), 'hostname': endpoint.hostname,
                     'state': state, 'reason': reason, 'condition': condition})
    return {'preview_only': True, 'evaluated_at': now.isoformat(), 'action_id': normalized['action_id'],
            'action_version': normalized['action_version'], 'trigger': normalized['trigger'],
            'scope_snapshot_id': (normalized['resolved_scope'].get('snapshot_id')
                                  if normalized['resolved_scope'] else None),
            'unbound_ad_computers': (normalized['resolved_scope'].get('unbound_count', 0)
                                     if normalized['resolved_scope'] else 0),
            'scope_count': len(values['targets']),
            'condition_handling': normalized['condition_handling'], 'endpoints': rows,
            'summary': {state: sum(row['state'] == state for row in rows)
                        for state in ('eligible', 'waiting_condition', 'waiting_online', 'ignored', 'excluded', 'blocked')}}


def _revision_snapshot(normalized, definition):
    return {
        'name': definition.name,
        'description': normalized['description'],
        'action_id': normalized['action_id'],
        'action_version': normalized['action_version'],
        'parameters': normalized['parameters'],
        'scope': definition.targets,
        'scope_spec': normalized['scope_spec'] or {},
        'trigger': normalized['trigger'],
        'schedule': definition.schedule,
        'timezone': definition.timezone_name,
        'starts_at': definition.starts_at.isoformat(),
        'ends_at': definition.ends_at.isoformat() if definition.ends_at else None,
        'window_seconds': normalized['window_seconds'],
        'conditions': normalized['conditions'],
        'concurrency_limit': normalized['concurrency_limit'],
        'offline_policy': normalized['offline_policy'],
        'condition_handling': normalized['condition_handling'],
    }


def serialize_policy_revision(revision):
    return {
        'name': revision.name_snapshot, 'description': revision.description_snapshot,
        'revision': revision.revision, 'action_id': revision.action_id,
        'action_version': revision.action_version, 'parameters': revision.parameters,
        'scope': revision.scope_snapshot, 'trigger': revision.trigger,
        'scope_spec': revision.scope_spec,
        'schedule': revision.schedule_snapshot, 'timezone': revision.timezone_name,
        'starts_at': revision.starts_at.isoformat(),
        'ends_at': revision.ends_at.isoformat() if revision.ends_at else None,
        'window_seconds': revision.window_seconds,
        'conditions': revision.conditions, 'concurrency_limit': revision.concurrency_limit,
        'offline_policy': revision.offline_policy, 'condition_handling': revision.condition_handling,
        'snapshot_sha256': revision.snapshot_sha256,
        'created_at': revision.created_at.isoformat(),
        'created_by': revision.created_by.get_username() if revision.created_by else '',
    }


def _audit_policy(policy, event, user, revision, **metadata):
    AuditEvent.objects.create(
        event_type='execution_policy.' + event,
        title='Politica de execucao: ' + event,
        description='Alteracao auditada da politica de execucao.',
        actor_type=AuditEvent.ACTOR_USER if user else AuditEvent.ACTOR_SCHEDULER,
        actor_name=user.get_username() if user else 'process_job_automations',
        metadata={'policy_id': str(policy.pk), 'definition_id': str(policy.automation_definition_id),
                  'revision': revision.revision, 'snapshot_sha256': revision.snapshot_sha256, **metadata})


def _invalidate_incompatible_pending_occurrences(policy, old_revision, new_revision, actor):
    if not old_revision:
        return 0
    action_changed = (old_revision.action_id, old_revision.action_version) != (
        new_revision.action_id, new_revision.action_version)
    new_scope = {row.get('id') for row in new_revision.scope_snapshot if isinstance(row, dict)}
    pending = AutomationOccurrence.objects.filter(
        definition_id=policy.automation_definition_id,
        revision__lt=new_revision.revision,
        status__in=('pending', 'enqueued', 'waiting_condition', 'waiting_online'),
    ).select_related('endpoint').order_by('pk')
    refs = list(pending.values('pk', 'endpoint_id', 'job_id', 'revision', 'status'))
    queued_jobs = {job.pk: job for job in AgentJob.objects.select_for_update().filter(
        pk__in=[row['job_id'] for row in refs if row['job_id']], status=AgentJob.STATUS_QUEUED).order_by('pk')}
    locked_occurrences = {item.pk: item for item in AutomationOccurrence.objects.select_for_update()
                          .filter(pk__in=[row['pk'] for row in refs]).order_by('pk')}
    invalidated = 0
    for ref in refs:
        occurrence = locked_occurrences.get(ref['pk'])
        if not occurrence or occurrence.status not in ('pending', 'enqueued', 'waiting_condition', 'waiting_online'):
            continue
        reason = ('policy_action_changed' if action_changed else
                  'policy_scope_changed' if str(occurrence.endpoint_id) not in new_scope else '')
        if not reason:
            continue
        if occurrence.job_id:
            job = queued_jobs.get(occurrence.job_id)
            if not job:
                # It may have been pulled while this edit waited for the job lock.
                # A dispatched result is historical and cannot be retroactively revoked.
                if AgentJob.objects.filter(pk=occurrence.job_id).exclude(status=AgentJob.STATUS_QUEUED).exists():
                    continue
            else:
                job.status = AgentJob.STATUS_CANCELLED
                job.error_code = reason.upper()
                job.finished_at = timezone.now()
                job.save(update_fields=['status', 'error_code', 'finished_at', 'updated_at'])
                AuditEvent.objects.create(
                    event_type='job.cancelled', title='Job de politica invalidado',
                    description='A revisao atual deixou de autorizar a ocorrencia.',
                    endpoint=job.endpoint, actor_type=AuditEvent.ACTOR_USER,
                    actor_name=actor.get_username(), metadata={'job_id': str(job.pk),
                        'occurrence_id': str(occurrence.pk), 'reason': reason,
                        'policy_revision': new_revision.revision})
        occurrence.status, occurrence.reason = 'blocked', reason
        occurrence.save(update_fields=['status', 'reason'])
        _audit_policy(policy, 'occurrence_invalidated', actor, new_revision,
                      occurrence_id=str(occurrence.pk), endpoint_id=str(occurrence.endpoint_id),
                      occurrence_revision=occurrence.revision, reason=reason)
        invalidated += 1
    return invalidated


@transaction.atomic
def save_execution_policy(user, data, policy_id=None, expected_revision=None, now=None):
    from .automation import authorize, save_definition
    now = now or timezone.now()
    authorize(user, 'add_intelligentexecutionpolicy' if policy_id is None else 'change_intelligentexecutionpolicy')
    normalized = _normalize_policy_data(user, data, now, editing=policy_id is not None)
    _validated_values(user, normalized, now)
    old_revision = None
    previous_owner_id = None
    if policy_id:
        policy_stub = IntelligentExecutionPolicy.objects.only('automation_definition_id').get(pk=policy_id)
        definition = AutomationDefinition.objects.select_for_update().get(pk=policy_stub.automation_definition_id)
        policy = IntelligentExecutionPolicy.objects.select_for_update().get(pk=policy_id)
        if type(expected_revision) is not int or expected_revision != definition.revision:
            raise ValueError('revision_conflict')
        old_revision = IntelligentExecutionPolicyRevision.objects.filter(
            policy=policy, revision=definition.revision).first()
        previous_owner_id = definition.owner_id
        definition = save_definition(user, normalized['definition_data'], definition.pk,
                                    expected_revision=expected_revision, now=now,
                                    allow_empty_targets=normalized['scope_spec'] is not None)
        policy.description = normalized['description']
        policy.save(update_fields=['description', 'updated_at'])
        event = 'updated'
    else:
        definition = save_definition(user, normalized['definition_data'], now=now,
                                     allow_empty_targets=normalized['scope_spec'] is not None)
        policy = IntelligentExecutionPolicy.objects.create(automation_definition=definition,
                                                            description=normalized['description'])
        event = 'created'
    if normalized['trigger'] == 'manual':
        definition.next_due_at = None
        definition.save(update_fields=['next_due_at', 'updated_at'])
    snapshot = _revision_snapshot(normalized, definition)
    canonical = json.dumps(snapshot, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    revision = IntelligentExecutionPolicyRevision.objects.create(
        policy=policy, revision=definition.revision, name_snapshot=definition.name,
        description_snapshot=normalized['description'], action_id=normalized['action_id'],
        action_version=normalized['action_version'], parameters=normalized['parameters'],
        scope_snapshot=definition.targets, trigger=normalized['trigger'],
        scope_spec=normalized['scope_spec'] or {},
        schedule_snapshot=definition.schedule, timezone_name=definition.timezone_name,
        starts_at=definition.starts_at, ends_at=definition.ends_at,
        window_seconds=normalized['window_seconds'],
        conditions=normalized['conditions'], concurrency_limit=normalized['concurrency_limit'],
        offline_policy=normalized['offline_policy'], condition_handling=normalized['condition_handling'],
        snapshot_sha256=hashlib.sha256(canonical.encode('utf-8')).hexdigest(), created_by=user)
    invalidated = _invalidate_incompatible_pending_occurrences(policy, old_revision, revision, user)
    _audit_policy(policy, event, user, revision, action_id=revision.action_id,
                  action_version=revision.action_version, parameters=revision.parameters,
                  endpoint_count=len(revision.scope_snapshot), trigger=revision.trigger,
                  owner_changed=previous_owner_id is not None and previous_owner_id != definition.owner_id,
                  pending_occurrences_invalidated=invalidated,
                  pending_operator_snapshots_preserved=max(
                      0, AutomationOccurrence.objects.filter(definition=definition,
                          revision__lt=revision.revision,
                          status__in=('pending', 'enqueued', 'waiting_condition', 'waiting_online')).count()))
    return policy, definition, revision


@transaction.atomic
def control_execution_policy(user, policy_id, action, revision_number):
    from .automation import authorize, control_definition
    authorize(user, 'control_policy')
    stub = IntelligentExecutionPolicy.objects.only('automation_definition_id').get(pk=policy_id)
    definition = AutomationDefinition.objects.get(pk=stub.automation_definition_id)
    revision = IntelligentExecutionPolicyRevision.objects.filter(policy_id=policy_id).order_by('-revision').first()
    if not revision:
        raise ValueError('policy_revision_missing')
    cancelled_occurrences = list(AutomationOccurrence.objects.filter(
        definition=definition, status__in=('waiting_condition', 'waiting_online')).values_list('pk', flat=True)) if action == 'cancel' else []
    definition = control_definition(user, definition.pk, action, revision_number)
    _audit_policy(IntelligentExecutionPolicy.objects.get(pk=policy_id), action, user, revision,
                  state=definition.state)
    for occurrence_id in cancelled_occurrences:
        _audit_policy(IntelligentExecutionPolicy.objects.get(pk=policy_id), 'occurrence_cancelled', user, revision,
                      occurrence_id=str(occurrence_id), reason='definition_cancelled')
    return definition


@transaction.atomic
def run_execution_policy(user, policy_id, expected_revision, request_id, now=None):
    from .automation import authorize, materialize
    now = now or timezone.now()
    authorize(user, 'execute_policy')
    authorize(user, 'execute_automation')
    authorize(user, 'add_agentjob')
    stub = IntelligentExecutionPolicy.objects.only('automation_definition_id').get(pk=policy_id)
    definition = AutomationDefinition.objects.select_for_update().get(pk=stub.automation_definition_id)
    policy = IntelligentExecutionPolicy.objects.select_for_update().get(pk=policy_id)
    if type(expected_revision) is not int or expected_revision != definition.revision:
        raise ValueError('revision_conflict')
    if definition.state != 'active':
        raise ValueError('policy_not_active')
    revision = IntelligentExecutionPolicyRevision.objects.filter(policy=policy, revision=definition.revision).first()
    if not revision:
        raise ValueError('policy_revision_missing')
    if revision.trigger != IntelligentExecutionPolicyRevision.TRIGGER_MANUAL:
        raise ValueError('manual_trigger_not_allowed')
    try:
        invocation_key = str(UUID(str(request_id)))
    except (ValueError, TypeError, AttributeError):
        raise ValueError('request_id_required') from None
    occurrences = materialize(definition, now, now, invocation_key=invocation_key, operator=user) or []
    rows = []
    for occurrence in AutomationOccurrence.objects.select_related('job', 'endpoint').filter(
            pk__in=[item.pk for item in occurrences]):
        rows.append({'id': str(occurrence.pk), 'endpoint_id': str(occurrence.endpoint_id),
                     'hostname': occurrence.endpoint.hostname,
                     'status': occurrence.job.status if occurrence.job_id else occurrence.status,
                     'reason': (occurrence.job.error_code or occurrence.reason) if occurrence.job_id else occurrence.reason,
                     'job_id': str(occurrence.job_id) if occurrence.job_id else None})
    _audit_policy(policy, 'run_requested', user, revision, invocation_id=invocation_key,
                  endpoint_count=len(rows))
    return rows


def policy_revision_for_definition(definition):
    try:
        policy = definition.intelligent_policy
    except IntelligentExecutionPolicy.DoesNotExist:
        return None
    return IntelligentExecutionPolicyRevision.objects.filter(policy=policy, revision=definition.revision).first()


def resolve_policy_target_scope(revision, *, occurrences=None):
    """Resolve the revision's frozen endpoint cohort through a stable contract.

    RC49-04F can replace this source with its typed dynamic-scope resolver while
    preserving the returned UUID + machine identity snapshots. This function
    intentionally performs no hostname or AD lookup.
    """
    from .printer_campaigns import MAX_TARGETS
    if revision.action_id != 'printer_operation_campaign':
        raise ValueError('execution_policy_scope_invalid')
    occurrence_rows = list(occurrences or ())
    scope_spec = getattr(revision, 'scope_spec', None)
    dynamic_scope = isinstance(scope_spec, dict) and bool(scope_spec)
    if dynamic_scope:
        # RC49-04F materializes each window from its resolved AD cohort and
        # records that window's endpoint and AD proof on each occurrence. Use
        # those immutable rows as the cohort; the policy's earlier preview-time
        # target list is not authoritative for this execution window.
        rows = []
        for occurrence in occurrence_rows:
            snapshot = occurrence.snapshot if isinstance(occurrence.snapshot, dict) else {}
            target = snapshot.get('target')
            if not isinstance(target, dict):
                raise ValueError('execution_policy_scope_invalid')
            row = {'target': target}
            if snapshot.get('ad_scope_identity') is not None:
                row['ad_identity'] = snapshot['ad_scope_identity']
            rows.append(row)
    else:
        rows = revision.scope_snapshot
    if not isinstance(rows, list) or not rows or len(rows) > MAX_TARGETS:
        raise ValueError('execution_policy_scope_invalid')
    occurrence_ad_identity = {}
    occurrence_snapshot_ids = set()
    for occurrence in occurrence_rows:
        snapshot = occurrence.snapshot if isinstance(occurrence.snapshot, dict) else {}
        ad_identity = snapshot.get('ad_scope_identity')
        if ad_identity is not None:
            occurrence_ad_identity[str(occurrence.endpoint_id)] = ad_identity
        ad_snapshot_id = snapshot.get('ad_scope_snapshot_id')
        if ad_snapshot_id:
            occurrence_snapshot_ids.add(str(ad_snapshot_id))
    if len(occurrence_snapshot_ids) > 1:
        raise ValueError('execution_policy_scope_invalid')
    resolved, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('execution_policy_scope_invalid')
        target = row.get('target') if isinstance(row.get('target'), dict) else row
        try:
            endpoint_id = str(UUID(str(target.get('id'))))
        except (ValueError, TypeError, AttributeError):
            raise ValueError('execution_policy_scope_invalid') from None
        machine_id = target.get('machine_id')
        hostname = target.get('hostname')
        domain = target.get('domain')
        if (endpoint_id in seen or not isinstance(machine_id, str) or not machine_id.strip()
                or not isinstance(hostname, str) or not hostname.strip()
                or not isinstance(domain, str)):
            raise ValueError('execution_policy_scope_invalid')
        seen.add(endpoint_id)
        normalized = {'id': endpoint_id, 'machine_id': machine_id,
                      'hostname': hostname, 'domain': domain}
        ad_identity = row.get('ad_identity') or occurrence_ad_identity.get(endpoint_id)
        if ad_identity is not None:
            # RC49-04F may supply an AD object proof. Preserve the complete
            # typed identity in the frozen cohort instead of reducing it to a
            # hostname or re-resolving AD on every occurrence.
            if (not isinstance(ad_identity, dict)
                    or set(ad_identity) != {'object_guid', 'object_sid', 'domain_dns', 'snapshot_id'}
                    or not isinstance(ad_identity.get('object_sid'), str)
                    or not re.fullmatch(r'S-1-[0-9]+(?:-[0-9]+){1,15}', ad_identity['object_sid'].strip(), re.IGNORECASE)
                    or not isinstance(ad_identity.get('domain_dns'), str)
                    or not ad_identity['domain_dns'].strip()):
                raise ValueError('execution_policy_scope_invalid')
            try:
                ad_identity = {**ad_identity,
                    'object_guid': str(UUID(str(ad_identity['object_guid']))).lower(),
                    'snapshot_id': str(UUID(str(ad_identity['snapshot_id'])))}
            except (ValueError, TypeError, AttributeError):
                raise ValueError('execution_policy_scope_invalid') from None
            normalized['ad_identity'] = ad_identity
        resolved.append(normalized)
    if set(occurrence_ad_identity) - seen:
        raise ValueError('execution_policy_scope_invalid')
    snapshot_id = next(iter(occurrence_snapshot_ids), None)
    source = 'resolved_policy_window' if dynamic_scope else 'frozen_endpoint_identity'
    cohort_material = {'source': source, 'snapshot_id': snapshot_id,
                       'targets': resolved}
    canonical = json.dumps(cohort_material, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    return {**cohort_material, 'cohort_sha256': hashlib.sha256(canonical.encode()).hexdigest()}


def record_occurrence_evaluation(occurrence, revision, evaluation, decision, reason, actor=None):
    snapshot = occurrence.snapshot if isinstance(occurrence.snapshot, dict) else {}
    previous = snapshot.get('policy_evaluation') if isinstance(snapshot.get('policy_evaluation'), dict) else {}
    signature = (decision, reason, evaluation.get('state'))
    prior_signature = (previous.get('decision'), previous.get('reason'), previous.get('state'))
    snapshot['policy_evaluation'] = {**evaluation, 'decision': decision, 'reason': reason,
                                    'policy_revision': revision.revision}
    if signature != prior_signature:
        history = snapshot.get('policy_evaluation_history')
        history = history if isinstance(history, list) else []
        history.append({'evaluated_at': evaluation.get('evaluated_at'), 'decision': decision,
                        'reason': reason, 'state': evaluation.get('state')})
        snapshot['policy_evaluation_history'] = history[-100:]
        _audit_policy(occurrence.definition.intelligent_policy, 'evaluated', actor, revision,
                      occurrence_id=str(occurrence.pk), endpoint_id=str(occurrence.endpoint_id),
                      decision=decision, reason=reason, condition_state=evaluation.get('state'))
    occurrence.snapshot = snapshot


def revalidate_policy_dispatch(job, occurrence):
    from .automation import authorize, endpoint_identity, known_v2
    snapshot = occurrence.snapshot if isinstance(occurrence.snapshot, dict) else {}
    policy_id = snapshot.get('policy_id')
    if not policy_id:
        return
    policy = IntelligentExecutionPolicy.objects.select_related('automation_definition').filter(pk=policy_id).first()
    if not policy:
        raise ValueError('execution_policy_missing')
    definition = policy.automation_definition
    if definition.state == 'paused':
        raise AutomationDispatchDeferred('execution_policy_paused')
    if definition.state == 'cancelled':
        raise ValueError('execution_policy_not_active')
    revision = IntelligentExecutionPolicyRevision.objects.filter(policy=policy, revision=occurrence.revision).first()
    if not revision or snapshot.get('policy_revision') != revision.revision:
        raise ValueError('execution_policy_revision_unavailable')
    if snapshot.get('policy_snapshot_sha256') != revision.snapshot_sha256:
        raise ValueError('execution_policy_snapshot_changed')
    if (snapshot.get('action_id') != revision.action_id
            or snapshot.get('action_version') != revision.action_version
            or snapshot.get('payload') != revision.parameters
            or occurrence.expires_at != occurrence.scheduled_for + timedelta(seconds=revision.window_seconds)):
        raise ValueError('execution_policy_occurrence_contract_changed')
    current_revision = IntelligentExecutionPolicyRevision.objects.filter(
        policy=policy).order_by('-revision').first()
    current_scope = {item.get('id') for item in current_revision.scope_snapshot
                     if isinstance(item, dict) and item.get('id')} if current_revision else set()
    scope_allowed = bool(current_revision and str(job.endpoint_id) in current_scope)
    if current_revision and current_revision.scope_spec:
        from .ad_policy_scopes import endpoint_scope_authorized
        scope_allowed = endpoint_scope_authorized(
            current_revision, job.endpoint, snapshot.get('ad_scope_identity'))
    if not current_revision or not scope_allowed:
        raise ValueError('execution_policy_scope_changed')
    if (current_revision.action_id != revision.action_id
            or current_revision.action_version != revision.action_version):
        raise ValueError('execution_policy_action_changed')
    user_id = snapshot.get('owner_id')
    from django.contrib.auth import get_user_model
    user = get_user_model().objects.filter(pk=user_id).first()
    authorize(user, 'add_agentjob')
    authorize(user, 'add_automationdefinition')
    authorize(user, 'execute_policy')
    from .native_actions import get_action, validate_schema
    action = get_action(revision.action_id, revision.action_version)
    expected_job_type = ('operational_action' if revision.action_id in {'windows_update_install', 'disk_cleanup', 'windows_restart'}
                         else revision.action_id)
    if not action or action.action_id != revision.action_id or job.job_type != expected_job_type or action.version != revision.action_version:
        raise ValueError('automation_action_version_unavailable')
    action_reason = _policy_action_reason(user, job.endpoint, action)
    if action_reason:
        raise ValueError(action_reason)
    endpoint_identity(job.endpoint, snapshot.get('target'))
    if not known_v2(job.endpoint):
        raise ValueError('jobs_v2_capability_unconfirmed')
    if revision.action_id == 'windows_restart':
        from .restart_management import normalize_parameters
        expected_payload = normalize_parameters(revision.parameters, policy=True)
    else:
        expected_payload = validate_schema(action.parameter_schema, revision.parameters)
    if job.job_type == 'ping':
        endpoint = job.endpoint
        expected_payload['target'] = endpoint.hostname.rstrip('.') + (
            '.' + endpoint.domain.rstrip('.') if endpoint.domain and
            not endpoint.hostname.lower().endswith('.' + endpoint.domain.lower()) else '')
    if revision.action_id in {'windows_update_install', 'disk_cleanup', 'windows_restart'}:
        expected_payload = {
            'action_id': revision.action_id, 'action_version': revision.action_version,
            'parameters': expected_payload,
            'policy_context': {
                'occurrence_id': str(occurrence.pk), 'revision': occurrence.revision,
                'expires_at': occurrence.expires_at.isoformat(),
                'conditions': revision.conditions,
                'condition_handling': revision.condition_handling,
            },
        }
        if revision.action_id == 'windows_restart':
            restart_context = job.payload.get('restart_context') if isinstance(job.payload, dict) else None
            if not isinstance(restart_context, dict):
                raise ValueError('restart_context_invalid')
            expected_payload['restart_context'] = restart_context
    if (job.payload != expected_payload or job.expires_at != occurrence.expires_at
            or timezone.now() < occurrence.scheduled_for or occurrence.expires_at <= timezone.now()):
        raise ValueError('execution_policy_job_contract_changed')
    evaluation = evaluate_conditions(job.endpoint, revision.conditions)
    if evaluation['state'] != 'met':
        from .automation import AuditEvent
        reason = 'condition_' + evaluation['state']
        decision = 'waiting_condition' if revision.condition_handling == 'wait' else 'skipped'
        occurrence.status = decision
        occurrence.reason = reason
        record_occurrence_evaluation(occurrence, revision, evaluation, decision, reason, user)
        occurrence.save(update_fields=['status', 'reason', 'snapshot'])
        if revision.action_id == 'windows_restart':
            from .restart_management import defer_restart_policy_dispatch
            if decision == 'waiting_condition':
                defer_restart_policy_dispatch(job, reason)
            else:
                from .models import EndpointRestartIntent
                context = job.payload.get('restart_context') if isinstance(job.payload, dict) else {}
                intent = EndpointRestartIntent.objects.select_for_update().filter(
                    pk=(context or {}).get('intent_id'), endpoint=job.endpoint).first()
                if intent and intent.status not in {'cancelled', 'expired', 'reboot_confirmed'}:
                    intent.status = EndpointRestartIntent.STATUS_FAILED
                    intent.status_reason = reason[:80]
                    intent.next_action_at = None
                    intent.save(update_fields=['status', 'status_reason', 'next_action_at', 'updated_at'])
                    from .restart_management import _audit
                    _audit(intent, 'endpoint.restart.policy_ignored', None, reason=reason,
                           metadata={'job_id': str(job.pk)})
        if decision == 'skipped':
            job.status = AgentJob.STATUS_CANCELLED
            job.error_code = 'POLICY_CONDITION_NOT_MET'
            job.finished_at = timezone.now()
            job.save(update_fields=['status', 'error_code', 'finished_at', 'updated_at'])
            AuditEvent.objects.create(
                event_type='job.cancelled', title='Job de politica ignorado',
                description='A condicao deixou de ser atendida antes do despacho.',
                endpoint=job.endpoint, actor_type=AuditEvent.ACTOR_SYSTEM,
                actor_name='Sistema', metadata={'job_id': str(job.pk),
                    'occurrence_id': str(occurrence.pk), 'reason': reason})
        raise AutomationDispatchDeferred('execution_policy_condition_changed')


def record_local_condition_result(job, result):
    """Reconcile policy WU result into condition wait, success, or a non-success terminal state."""
    payload = job.payload if isinstance(job.payload, dict) else {}
    context = payload.get('policy_context')
    action_id = payload.get('action_id')
    if action_id not in {'windows_update_install', 'disk_cleanup'}:
        return False
    output = result.get('output') if isinstance(result, dict) else None
    evaluation = output.get('policy_condition') if isinstance(output, dict) else None
    if not isinstance(context, dict) or not isinstance(evaluation, dict):
        return False
    if evaluation.get('state') not in {'met', 'not_met', 'indeterminate'}:
        raise ValueError('invalid_local_policy_condition_result')
    from .models import AutomationOccurrence
    occurrence = AutomationOccurrence.objects.select_for_update().filter(
        pk=context.get('occurrence_id'), job=job, revision=context.get('revision')).first()
    if not occurrence or occurrence.status != 'enqueued':
        raise ValueError('policy_occurrence_result_binding_invalid')
    policy = IntelligentExecutionPolicy.objects.filter(automation_definition=occurrence.definition).first()
    revision = IntelligentExecutionPolicyRevision.objects.filter(
        policy=policy, revision=occurrence.revision).first() if policy else None
    if not revision or revision.condition_handling != context.get('condition_handling'):
        raise ValueError('policy_occurrence_revision_invalid')
    now = timezone.now()
    snapshot = occurrence.snapshot if isinstance(occurrence.snapshot, dict) else {}
    history = snapshot.get('local_condition_history')
    history = history if isinstance(history, list) else []
    history.append({'job_id': str(job.pk), 'evaluated_at': evaluation.get('evaluated_at'),
                    'state': evaluation['state'], 'reason': evaluation.get('reason', ''),
                    'rules': evaluation.get('rules', [])})
    snapshot['local_condition_history'] = history[-50:]
    occurrence.snapshot = snapshot
    cleanup_items = output.get('items') if isinstance(output.get('items'), list) else []
    cleanup_has_effect = (action_id == 'disk_cleanup' and
                          (any(isinstance(item, dict) and item.get('status') == 'removed'
                               for item in cleanup_items)
                           or (type(output.get('bytes_removed')) is int and output['bytes_removed'] > 0)))
    cleanup_unknown = action_id == 'disk_cleanup' and output.get('status') == 'result_unknown'
    if evaluation['state'] == 'met' or cleanup_has_effect or cleanup_unknown:
        if action_id == 'windows_update_install':
            rows = output.get('updates') if isinstance(output.get('updates'), list) else []
            statuses = [row.get('status') for row in rows if isinstance(row, dict)]
            summary = {state: statuses.count(state) for state in sorted(set(statuses))}
            snapshot['windows_update_result'] = {'job_id': str(job.pk), 'states': summary,
                'reboot_pending': bool(output.get('reboot_pending')),
                'coverage_state': 'already_current' if output.get('selection_state') == 'no_updates_available'
                                  else 'installation_result'}
            if 'result_unknown' in statuses:
                occurrence.status, occurrence.reason = 'blocked', 'windows_update_result_unknown'
            elif any(state in statuses for state in ('recoverable_failure', 'permanent_failure')):
                occurrence.status, occurrence.reason = 'failed', 'windows_update_item_failed'
            else:
                occurrence.status, occurrence.reason = 'succeeded', (
                    'already_current' if output.get('selection_state') == 'no_updates_available' else '')
            audit_metadata = {'windows_update_states': summary}
        else:
            cleanup_status = output.get('status')
            snapshot['disk_cleanup_result'] = {'job_id': str(job.pk), 'status': cleanup_status,
                'bytes_removed': output.get('bytes_removed'), 'free_space_delta_bytes': output.get('free_space_delta_bytes')}
            if cleanup_status == 'result_unknown':
                occurrence.status, occurrence.reason = 'blocked', 'disk_cleanup_result_unknown'
            elif cleanup_status in {'failed', 'partial'}:
                occurrence.status, occurrence.reason = 'failed', 'disk_cleanup_' + cleanup_status
            else:
                occurrence.status, occurrence.reason = 'succeeded', ''
            audit_metadata = {'disk_cleanup_status': cleanup_status}
        occurrence.snapshot = snapshot
        occurrence.save(update_fields=['status', 'reason', 'snapshot'])
        _audit_policy(policy, 'occurrence', None, revision, occurrence_id=str(occurrence.pk),
                      endpoint_id=str(occurrence.endpoint_id), status=occurrence.status,
                      reason=occurrence.reason, job_id=str(job.pk), **audit_metadata)
        return True
    occurrence.job = None
    reason = 'local_condition_' + evaluation['state']
    if revision.condition_handling == IntelligentExecutionPolicyRevision.CONDITION_WAIT and now < occurrence.expires_at:
        occurrence.status = 'waiting_condition'
    else:
        occurrence.status = 'expired' if now >= occurrence.expires_at else 'skipped'
    occurrence.reason = reason
    occurrence.save(update_fields=['job', 'status', 'reason', 'snapshot'])
    _audit_policy(policy, 'evaluated', None, revision,
                  occurrence_id=str(occurrence.pk), endpoint_id=str(occurrence.endpoint_id),
                  decision=occurrence.status, reason=reason,
                  condition_state=evaluation['state'], job_id=str(job.pk), local=True)
    return True


def record_windows_update_policy_job_failure(job):
    """Close a policy occurrence when the agent cannot return a WUA result envelope."""
    payload = job.payload if isinstance(job.payload, dict) else {}
    context = payload.get('policy_context')
    action_id = payload.get('action_id')
    if (action_id not in {'windows_update_install', 'disk_cleanup'} or not isinstance(context, dict)
            or job.status not in {'failed', 'timed_out', 'interrupted', 'cancelled'}):
        return False
    from .models import AutomationOccurrence
    occurrence = AutomationOccurrence.objects.select_for_update().filter(
        pk=context.get('occurrence_id'), job=job, revision=context.get('revision')).first()
    if not occurrence or occurrence.status != 'enqueued':
        return False
    policy = IntelligentExecutionPolicy.objects.filter(automation_definition=occurrence.definition).first()
    revision = IntelligentExecutionPolicyRevision.objects.filter(
        policy=policy, revision=occurrence.revision).first() if policy else None
    if not revision or revision.action_id != action_id:
        raise ValueError('policy_occurrence_revision_invalid')
    error_code = str(job.error_code or '').upper()
    if not re.fullmatch(r'[A-Z0-9_]{1,64}', error_code):
        error_code = ''
    uncertain = job.status in {'timed_out', 'interrupted', 'cancelled'}
    occurrence.status = 'blocked' if uncertain else 'failed'
    prefix = 'disk_cleanup' if action_id == 'disk_cleanup' else 'windows_update'
    occurrence.reason = (prefix + '_result_unknown' if uncertain
                         else prefix + '_agent_failed')
    snapshot = occurrence.snapshot if isinstance(occurrence.snapshot, dict) else {}
    snapshot['disk_cleanup_result' if action_id == 'disk_cleanup' else 'windows_update_result'] = {
        'job_id': str(job.pk), 'status': 'result_unknown' if uncertain else 'agent_failed',
        'error_code': error_code, 'recorded_at': timezone.now().isoformat(),
        'reconciliation_required': uncertain,
    }
    occurrence.snapshot = snapshot
    occurrence.save(update_fields=['status', 'reason', 'snapshot'])
    _audit_policy(policy, 'occurrence', None, revision, occurrence_id=str(occurrence.pk),
        endpoint_id=str(occurrence.endpoint_id), status=occurrence.status, reason=occurrence.reason,
        job_id=str(job.pk), error_code=error_code, reconciliation_required=uncertain)
    return True


def reevaluate_waiting_policy_occurrences(now=None, limit=100):
    """Revisit pending policy occurrences inside the existing automation round."""
    from .automation import database_budget, materialize
    now = now or timezone.now()
    ids = list(AutomationOccurrence.objects.filter(
        definition__intelligent_policy__isnull=False,
        definition__state__in=('active', 'finished'), status__in=('waiting_condition', 'waiting_online'),
    ).order_by('scheduled_for', 'created_at').values_list('pk', flat=True)[:limit])
    processed = 0
    for occurrence_id in ids:
        ref = AutomationOccurrence.objects.filter(pk=occurrence_id).values(
            'definition_id', 'endpoint_id', 'scheduled_for', 'invocation_key').first()
        if not ref:
            continue
        try:
            with transaction.atomic():
                database_budget()
                query = AutomationDefinition.objects.filter(pk=ref['definition_id'], state__in=('active', 'finished'))
                definition = (query.select_for_update(skip_locked=True).first()
                              if connection.features.has_select_for_update_skip_locked
                              else query.select_for_update().first())
                if not definition:
                    continue
                materialize(definition, ref['scheduled_for'], now,
                            invocation_key=ref['invocation_key'], target_ids={str(ref['endpoint_id'])},
                            occurrence_id=occurrence_id)
                processed += 1
        except Exception as error:
            from django.db import OperationalError
            if isinstance(error, OperationalError):
                continue
            raise
    return processed
