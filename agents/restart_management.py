"""Fail-closed restart intent lifecycle on the existing AgentJob scheduler."""
import re
import uuid
from datetime import timezone as datetime_timezone
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from config.authz import has_homologated_operations_access, is_nightowl_operator
from .internal_jobs import internal_capability
from .models import (AgentJob, AgentMachine, AuditEvent, EndpointRestartAttempt,
                     EndpointRestartIntent, InventorySnapshot)
from .services import create_audit_event

ACTIVE_INTENTS = {
    EndpointRestartIntent.STATUS_PENDING_APPROVAL, EndpointRestartIntent.STATUS_QUEUED,
    EndpointRestartIntent.STATUS_NOTIFIED, EndpointRestartIntent.STATUS_DEFERRED,
    EndpointRestartIntent.STATUS_WAITING_WINDOW, EndpointRestartIntent.STATUS_APPROVED,
    EndpointRestartIntent.STATUS_REBOOT_REQUESTED, EndpointRestartIntent.STATUS_AWAITING_RETURN,
}
WINDOW_PATTERN = re.compile(r'\A(?:[01][0-9]|2[0-3]):[0-5][0-9]\Z', re.ASCII)
MODES = set(dict(EndpointRestartIntent.MODE_CHOICES))


def normalize_parameters(value, *, policy=False):
    from .native_actions import get_action, validate_schema
    action = get_action('windows_restart', 1)
    if not action:
        raise ValueError('restart_action_unavailable')
    params = validate_schema(action.parameter_schema, value)
    if (params['mode'] not in MODES or not isinstance(params['reason'], str)
            or len(params['reason'].strip()) < 5 or len(params['reason']) > 500
            or type(params['maintenance_authorized']) is not bool
            or type(params['confirm_restart']) is not bool
            or type(params['notice_minutes']) is not int or not 5 <= params['notice_minutes'] <= 60
            or type(params['defer_minutes']) is not int or not 5 <= params['defer_minutes'] <= 180
            or type(params['max_deferrals']) is not int or not 0 <= params['max_deferrals'] <= 3
            or not WINDOW_PATTERN.fullmatch(params['window_start'])
            or not WINDOW_PATTERN.fullmatch(params['window_end'])):
        raise ValueError('restart_parameters_invalid')
    if params['window_start'] == params['window_end']:
        raise ValueError('restart_window_invalid')
    try:
        ZoneInfo(params['timezone'])
    except (ZoneInfoNotFoundError, TypeError):
        raise ValueError('restart_timezone_invalid') from None
    if policy and params['mode'] in {EndpointRestartIntent.MODE_APPROVAL, EndpointRestartIntent.MODE_NOTIFY_DEFER}:
        raise ValueError('restart_policy_requires_noninteractive_mode')
    if params['mode'] != EndpointRestartIntent.MODE_INFORM and not policy and not params['confirm_restart']:
        raise ValueError('restart_confirmation_required')
    if params['mode'] == EndpointRestartIntent.MODE_INFORM:
        params['confirm_restart'] = False
        params['maintenance_authorized'] = False
    elif policy:
        params['confirm_restart'] = True
    return params


def endpoint_allowed(endpoint, *, require_capability=True, manual=False):
    if not manual and (not getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED', False)
            or not getattr(settings, 'NIGHTOWL_WINDOWS_RESTART_ENABLED', False)):
        return False, 'restart_disabled'
    if (not endpoint.is_active or endpoint.has_terminal_lifecycle or not endpoint.machine_id
            or AgentMachine.objects.filter(machine_id__iexact=endpoint.machine_id).exclude(pk=endpoint.pk).exists()):
        return False, 'identity_unavailable'
    if not re.search(r'\bwindows\b', endpoint.os_name or '', re.IGNORECASE):
        return False, 'windows_endpoint_required'
    hardware_identity = f"{endpoint.manufacturer} {endpoint.model}".casefold()
    if 'server' in endpoint.os_name.casefold() or any(marker in hardware_identity for marker in (
            'virtual machine', 'vmware', 'virtualbox', 'virtual box', 'qemu', 'kvm', 'hyper-v', 'proxmox')):
        return False, 'protected_endpoint_type'
    snapshot = (InventorySnapshot.objects.filter(machine=endpoint)
                .order_by('-received_at').only('raw_payload').first())
    raw = snapshot.raw_payload if snapshot and isinstance(snapshot.raw_payload, dict) else {}
    collections = raw.get('collections') if isinstance(raw.get('collections'), dict) else {}
    system = collections.get('system') if isinstance(collections.get('system'), dict) else {}
    if str(raw.get('machine_id') or '').casefold() != str(endpoint.machine_id).casefold():
        return False, 'machine_type_identity_unconfirmed'
    machine_type = str(system.get('machine_type') or '').strip().casefold()
    if machine_type in {'server', 'virtual_machine', 'virtual machine', 'vm', 'hypervisor', 'unknown'}:
        return False, 'protected_endpoint_type'
    if machine_type not in {'workstation', 'notebook', 'desktop'}:
        return False, 'machine_type_unconfirmed'
    if require_capability and not internal_capability(endpoint, 'windows_restart:1'):
        return False, 'restart_capability_unconfirmed'
    return True, ''


def _authorize(user, permission):
    if not user or not user.is_active or not is_nightowl_operator(user):
        raise PermissionError('restart_forbidden')
    if permission == 'agents.request_endpoint_restart':
        allowed = has_homologated_operations_access(user)
    else:
        allowed = user.has_perm('agents.add_agentjob') and user.has_perm(permission)
    if not allowed:
        raise PermissionError('restart_forbidden')


def _audit(intent, event_type, actor, *, reason='', metadata=None):
    create_audit_event(
        event_type=event_type, title='Gestao de reinicializacao', description=reason,
        endpoint=intent.endpoint, actor_type=AuditEvent.ACTOR_USER if actor else AuditEvent.ACTOR_SCHEDULER,
        actor_name=actor.get_username() if actor else 'process_job_automations',
        metadata={'intent_id': str(intent.pk), 'mode': intent.mode, 'status': intent.status,
                  'machine_id': intent.machine_id_snapshot, **(metadata or {})})


def _append_evidence(intent, item):
    data = intent.evidence if isinstance(intent.evidence, dict) else {}
    history = data.get('history') if isinstance(data.get('history'), list) else []
    history.append(item)
    data['history'] = history[-50:]
    intent.evidence = data


def _window_bounds(intent, at):
    zone = ZoneInfo(intent.window_timezone)
    local = at.astimezone(zone)
    start = datetime.combine(local.date(), intent.window_start, tzinfo=zone)
    end = datetime.combine(local.date(), intent.window_end, tzinfo=zone)
    if end <= start:
        end += timedelta(days=1)
        if local < datetime.combine(local.date(), intent.window_end, tzinfo=zone):
            start -= timedelta(days=1)
            end -= timedelta(days=1)
        elif local >= end:
            start += timedelta(days=1)
            end += timedelta(days=1)
    elif local >= end:
        start += timedelta(days=1)
        end += timedelta(days=1)
    elif local < start:
        return start, end
    return start, end


def _within_window(intent, at):
    zone = ZoneInfo(intent.window_timezone)
    local = at.astimezone(zone)
    start = datetime.combine(local.date(), intent.window_start, tzinfo=zone)
    end = datetime.combine(local.date(), intent.window_end, tzinfo=zone)
    if end <= start:
        end += timedelta(days=1)
        if local < start:
            local += timedelta(days=1)
    return start <= local < end


def _notice_fits_window(intent, at):
    start, end = _window_bounds(intent, at)
    return start <= at < end and at + timedelta(minutes=intent.notice_minutes) <= end \
        and at + timedelta(minutes=intent.notice_minutes) <= intent.expires_at


def _next_window_start(intent, at):
    start, end = _window_bounds(intent, at)
    if start <= at < end:
        start, _ = _window_bounds(intent, end + timedelta(seconds=1))
    return start.astimezone(datetime_timezone.utc)


def _actor_for(intent):
    actor = get_user_model().objects.filter(pk=intent.actor_id).first()
    if not actor or not actor.is_active or actor.get_username() != intent.actor_snapshot:
        return None
    if intent.policy_context:
        from config.authz import has_policy_execution_access
        if has_policy_execution_access(actor, (
                'agents.add_automationdefinition', 'agents.request_endpoint_restart')):
            return actor
    elif has_homologated_operations_access(actor):
        return actor
    return None


def _approver_for(intent):
    if not intent.approved_by_id:
        return None
    user = get_user_model().objects.filter(pk=intent.approved_by_id).first()
    if (not user or not user.is_active or user.get_username() != intent.approved_by_snapshot
            or not user.has_perm('agents.add_agentjob')
            or not user.has_perm('agents.approve_endpoint_restart')
            or (intent.maintenance_authorized and not user.has_perm('agents.control_endpoint_restart'))):
        return None
    return user


def _make_job(intent, phase, actor, *, now=None):
    now = now or timezone.now()
    if intent.machine_id_snapshot != intent.endpoint.machine_id:
        raise ValueError('identity_unavailable')
    allowed, reason = endpoint_allowed(intent.endpoint, manual=not bool(intent.policy_context))
    if not allowed:
        raise ValueError(reason)
    actor = actor or _actor_for(intent)
    if not actor:
        raise ValueError('restart_actor_not_authorized')
    from .native_actions import get_action
    action = get_action('windows_restart', 1)
    _assert_no_mutating_conflicts(intent.endpoint)
    sequence = intent.attempts.count() + 1
    session_snapshot = []
    if phase == 'execute':
        data = intent.evidence if isinstance(intent.evidence, dict) else {}
        session_snapshot = data.get('latest_sessions')
        if not isinstance(session_snapshot, list) or any(
                not isinstance(row, dict) or type(row.get('session_id')) is not int
                or not isinstance(row.get('user_sid'), str) or not row['user_sid']
                or row.get('state') not in {'active', 'locked', 'connected', 'disconnected'}
                for row in session_snapshot):
            raise ValueError('restart_session_identity_unconfirmed')
    context = {'intent_id': str(intent.pk), 'phase': phase, 'sequence': sequence,
               'machine_id': intent.machine_id_snapshot, 'mode': intent.mode,
               'actor': intent.actor_snapshot, 'session_snapshot': session_snapshot,
               'expires_at': intent.expires_at.isoformat()}
    payload = {'action_id': 'windows_restart', 'action_version': 1,
               'parameters': _parameters_from_intent(intent), 'restart_context': context}
    if intent.policy_context:
        payload['policy_context'] = intent.policy_context
    phase_timeout = min(3900, intent.notice_minutes * 60 + 60) if phase == 'notify' else 120
    job = AgentJob(endpoint=intent.endpoint, job_type=AgentJob.TYPE_OPERATIONAL_ACTION,
        payload=payload, created_by=intent.actor_snapshot,
        correlation_id=f'restart:{intent.pk}:{sequence}',
        timeout_seconds=phase_timeout,
        expires_at=(intent.expires_at if intent.policy_context else
                    min(intent.expires_at, now + (timedelta(hours=2) if phase == 'notify' else timedelta(minutes=15)))))
    from .operational_actions import validate_dispatch
    validate_dispatch(job, creating=True)
    job.save()
    attempt = EndpointRestartAttempt.objects.create(intent=intent, job=job, sequence=sequence,
                                                   phase=phase, outcome='queued')
    _append_evidence(intent, {'at': now.isoformat(), 'event': 'job_queued',
                              'job_id': str(job.pk), 'attempt_id': str(attempt.pk), 'phase': phase})
    intent.status = EndpointRestartIntent.STATUS_QUEUED
    intent.status_reason = ''
    intent.next_action_at = None
    intent.save(update_fields=['status', 'status_reason', 'next_action_at', 'evidence', 'updated_at'])
    _audit(intent, 'endpoint.restart.job_queued', actor,
           metadata={'job_id': str(job.pk), 'phase': phase, 'sequence': sequence})
    _bind_policy_occurrence(intent, job)
    return job


def _assert_no_mutating_conflicts(endpoint, *, exclude_job_id=None):
    active_jobs = endpoint.jobs.filter(status__in=(AgentJob.STATUS_QUEUED, AgentJob.STATUS_SENT,
                                                   AgentJob.STATUS_RUNNING))
    if exclude_job_id:
        active_jobs = active_jobs.exclude(pk=exclude_job_id)
    if active_jobs.exists():
        raise ValueError('endpoint_operation_conflict')
    from .windows_update import windows_update_unreconciled_job
    if windows_update_unreconciled_job(endpoint):
        raise ValueError('windows_update_reconciliation_required')
    from .disk_cleanup import unresolved_job
    if unresolved_job(endpoint):
        raise ValueError('disk_cleanup_reconciliation_required')
    from .printer_operations import unreconciled_printer_operation
    if unreconciled_printer_operation(endpoint, exclude_job_id=exclude_job_id):
        raise ValueError('printer_operation_reconciliation_required')
    from .software_campaign_models import SoftwareDeploymentTarget
    if SoftwareDeploymentTarget.objects.filter(endpoint=endpoint, state=
            SoftwareDeploymentTarget.STATE_INCONCLUSIVE).exists():
        raise ValueError('software_operation_reconciliation_required')
    update_jobs = endpoint.jobs.filter(job_type=AgentJob.TYPE_UPDATE_AGENT)
    if exclude_job_id:
        update_jobs = update_jobs.exclude(pk=exclude_job_id)
    if update_jobs.filter(status__in=(AgentJob.STATUS_QUEUED, AgentJob.STATUS_SENT,
            AgentJob.STATUS_RUNNING)).exists():
        raise ValueError('agent_update_reconciliation_required')
    uncertain_update_jobs = update_jobs.filter(status__in=(AgentJob.STATUS_TIMED_OUT,
        AgentJob.STATUS_INTERRUPTED, AgentJob.STATUS_EXPIRED))
    for update_job in uncertain_update_jobs:
        # Expiry before dispatch is proof the updater never received the job.
        if (update_job.status == AgentJob.STATUS_EXPIRED
                and not update_job.dispatched_at and not update_job.started_at):
            continue
        if update_job.result_received_at and update_job.result:
            from .models import AgentJobResultReceipt
            receipts = AgentJobResultReceipt.objects.filter(job=update_job)
            if not receipts.filter(Q(conflict_count__gt=0) | Q(last_conflict_at__isnull=False)).exists():
                continue
        raise ValueError('agent_update_reconciliation_required')


def has_active_restart(endpoint):
    return EndpointRestartIntent.objects.filter(endpoint=endpoint, status__in=ACTIVE_INTENTS).exists()


def job_mutates_endpoint(job):
    if job.job_type in {AgentJob.TYPE_INSTALL_SOFTWARE, AgentJob.TYPE_UPDATE_AGENT,
            AgentJob.TYPE_REPAIR_AGENT, AgentJob.TYPE_UNINSTALL_AGENT, AgentJob.TYPE_RESTART_AGENT,
            AgentJob.TYPE_SYNC_SOFTWARE_PUBLISHER_POLICY}:
        return True
    payload = job.payload if isinstance(job.payload, dict) else {}
    action = payload.get('action_id')
    if job.job_type != AgentJob.TYPE_OPERATIONAL_ACTION or action == 'windows_restart':
        return False
    if action == 'printer_profile_operation' and (payload.get('parameters') or {}).get('operation') == 'verify':
        return False
    if action == 'disk_cleanup' and (payload.get('parameters') or {}).get('mode') == 'preview':
        return False
    if action == 'run_approved_script':
        try:
            from .script_library import resolve
            script = resolve((payload.get('parameters') or {}).get('script_id'),
                             (payload.get('parameters') or {}).get('script_version'))
            return script.effect != 'read_only'
        except ValueError:
            return True
    if action in {'windows_update_install', 'disk_cleanup', 'printer_profile_operation',
            'start_service', 'stop_service', 'restart_service', 'flush_dns', 'gpupdate',
            'run_approved_script'}:
        return True
    from .administrative_actions import PERMISSIONS
    return action in PERMISSIONS


def _bind_policy_occurrence(intent, job):
    if not intent.policy_context:
        return
    from .models import AutomationOccurrence
    context = intent.policy_context
    occurrence = AutomationOccurrence.objects.select_for_update().filter(
        pk=context.get('occurrence_id'), endpoint=intent.endpoint,
        revision=context.get('revision'), expires_at=intent.expires_at,
        expires_at__gt=timezone.now()).first()
    if not occurrence:
        raise ValueError('restart_policy_occurrence_invalid')
    from .execution_policies import IntelligentExecutionPolicyRevision, _policy_action_reason
    from .native_actions import get_action
    action = get_action('windows_restart', 1)
    revision = IntelligentExecutionPolicyRevision.objects.filter(
        policy_id=(occurrence.snapshot or {}).get('policy_id'), revision=occurrence.revision).first()
    actor = _actor_for(intent)
    from config.authz import has_policy_execution_access
    if (not revision or revision.action_id != 'windows_restart' or revision.action_version != 1
            or not actor or not has_policy_execution_access(actor, (
                'agents.add_automationdefinition', 'agents.request_endpoint_restart'))
            or (intent.maintenance_authorized and not actor.has_perm('agents.control_endpoint_restart'))
            or _policy_action_reason(actor, intent.endpoint, action)):
        raise ValueError('restart_policy_authorization_changed')
    if occurrence.status not in {'pending', 'enqueued', 'waiting_condition', 'waiting_online'}:
        raise ValueError('restart_policy_occurrence_not_active')
    occurrence.job = job
    occurrence.status = 'enqueued'
    occurrence.reason = ''
    occurrence.save(update_fields=['job', 'status', 'reason'])


def _parameters_from_intent(intent):
    return {'mode': intent.mode, 'reason': intent.reason,
        'maintenance_authorized': intent.maintenance_authorized,
        'notice_minutes': intent.notice_minutes, 'defer_minutes': intent.defer_minutes,
        'max_deferrals': intent.max_deferrals, 'window_start': intent.window_start.strftime('%H:%M'),
        'window_end': intent.window_end.strftime('%H:%M'), 'timezone': intent.window_timezone,
        'confirm_restart': intent.mode != EndpointRestartIntent.MODE_INFORM}


@transaction.atomic
def create_restart_intent(user, endpoint_id, value, request_id, *, policy_context=None, request=None):
    params = normalize_parameters(value, policy=bool(policy_context))
    try:
        request_uuid = uuid.UUID(str(request_id))
    except (ValueError, TypeError, AttributeError):
        raise ValueError('restart_request_id_invalid') from None
    if str(request_uuid) != str(request_id).lower():
        raise ValueError('restart_request_id_invalid')
    if policy_context:
        from config.authz import has_policy_execution_access
        if not has_policy_execution_access(user, (
                'agents.add_automationdefinition', 'agents.request_endpoint_restart')):
            raise PermissionError('restart_policy_authorization_changed')
    else:
        _authorize(user, 'agents.request_endpoint_restart')
    if params['maintenance_authorized'] and not user.has_perm('agents.control_endpoint_restart'):
        raise PermissionError('restart_maintenance_authorization_forbidden')
    endpoint = AgentMachine.objects.select_for_update().filter(pk=endpoint_id).first()
    if not endpoint:
        raise AgentMachine.DoesNotExist
    policy_occurrence = None
    if policy_context:
        from .models import AutomationOccurrence
        if (not isinstance(policy_context, dict) or set(policy_context) != {
                'occurrence_id', 'revision', 'expires_at', 'conditions', 'condition_handling'}):
            raise ValueError('restart_policy_context_invalid')
        policy_occurrence = AutomationOccurrence.objects.select_for_update().filter(
            pk=policy_context['occurrence_id'], endpoint=endpoint,
            revision=policy_context['revision']).first()
        if (not policy_occurrence or policy_occurrence.expires_at <= timezone.now()
                or policy_context['expires_at'] != policy_occurrence.expires_at.isoformat()
                or str(policy_occurrence.pk) != str(request_uuid)):
            raise ValueError('restart_policy_occurrence_invalid')
        if (not user.has_perm('agents.add_automationdefinition')
                or not user.has_perm('agents.execute_policy')):
            raise PermissionError('restart_policy_authorization_changed')
    allowed, reason = endpoint_allowed(endpoint, manual=not bool(policy_context))
    if not allowed:
        raise ValueError(reason)
    existing = EndpointRestartIntent.objects.filter(endpoint=endpoint,
        actor_snapshot=user.get_username(), request_id=request_uuid).first()
    if existing:
        if _parameters_from_intent(existing) != params:
            raise ValueError('restart_request_id_conflict')
        return existing, existing.attempts.select_related('job').order_by('-sequence').first().job if existing.attempts.exists() else None
    if EndpointRestartIntent.objects.filter(endpoint=endpoint, status__in=ACTIVE_INTENTS).exists():
        raise ValueError('restart_operation_conflict')
    if connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(%s)', [74104904])
    if EndpointRestartIntent.objects.filter(status__in=ACTIVE_INTENTS).count() >= int(
            getattr(settings, 'NIGHTOWL_WINDOWS_RESTART_CONCURRENCY', 5)):
        raise ValueError('restart_concurrency_limit')
    now = timezone.now()
    status = EndpointRestartIntent.STATUS_QUEUED
    intent = EndpointRestartIntent.objects.create(endpoint=endpoint, machine_id_snapshot=endpoint.machine_id,
        request_id=request_uuid, policy_context=policy_context or {},
        actor=user, actor_snapshot=user.get_username(), mode=params['mode'],
        reason=params['reason'].strip(), maintenance_authorized=params['maintenance_authorized'],
        window_timezone=params['timezone'], window_start=time.fromisoformat(params['window_start']),
        window_end=time.fromisoformat(params['window_end']), notice_minutes=params['notice_minutes'],
        defer_minutes=params['defer_minutes'], max_deferrals=params['max_deferrals'],
        status=status, expires_at=(policy_occurrence.expires_at if policy_occurrence
                                   else now + timedelta(days=7)),
        next_action_at=None)
    _append_evidence(intent, {'at': now.isoformat(), 'event': 'intent_created',
                              'request_id': str(request_uuid), 'policy': bool(policy_context)})
    intent.save(update_fields=['evidence', 'updated_at'])
    _audit(intent, 'endpoint.restart.requested', user, reason=intent.reason,
           metadata={'request_id': str(request_uuid), 'policy': bool(policy_context)})
    job = _make_job(intent, 'inspect', user, now=now)
    if request is not None:
        create_audit_event(event_type='endpoint.restart.request_context', title='Contexto da solicitacao de reinicializacao',
            endpoint=endpoint, actor_type=AuditEvent.ACTOR_USER, actor_name=user.get_username(),
            metadata={'intent_id': str(intent.pk), 'job_id': str(job.pk), 'mode': intent.mode})
    return intent, job


def validate_job_dispatch(job, *, creating=False):
    payload = job.payload if isinstance(job.payload, dict) else {}
    context = payload.get('restart_context')
    if not isinstance(context, dict) or set(context) != {
            'intent_id', 'phase', 'sequence', 'machine_id', 'mode', 'actor', 'session_snapshot', 'expires_at'}:
        raise ValueError('restart_context_invalid')
    intent = EndpointRestartIntent.objects.select_for_update().filter(pk=context['intent_id']).first()
    if (not intent or intent.endpoint_id != job.endpoint_id or intent.machine_id_snapshot != job.endpoint.machine_id
            or context['machine_id'] != job.endpoint.machine_id or context['mode'] != intent.mode
            or context['actor'] != intent.actor_snapshot or context['phase'] not in {'inspect', 'notify', 'execute'}
            or context['expires_at'] != intent.expires_at.isoformat()
            or type(context['sequence']) is not int or context['sequence'] < 1):
        raise ValueError('restart_identity_binding_invalid')
    if not creating and job.status not in {AgentJob.STATUS_QUEUED, AgentJob.STATUS_SENT}:
        raise ValueError('restart_job_not_dispatchable')
    if intent.expires_at <= timezone.now() or intent.status in {
            EndpointRestartIntent.STATUS_CANCELLED, EndpointRestartIntent.STATUS_EXPIRED,
            EndpointRestartIntent.STATUS_FAILED, EndpointRestartIntent.STATUS_INCONCLUSIVE,
            EndpointRestartIntent.STATUS_CONFIRMED, EndpointRestartIntent.STATUS_REPORTED}:
        raise ValueError('restart_intent_not_active')
    actor = _actor_for(intent)
    if not actor:
        raise ValueError('restart_actor_not_authorized')
    allowed, reason = endpoint_allowed(job.endpoint, manual=not bool(job.payload.get('policy_context')))
    if not allowed:
        raise ValueError(reason)
    if context['phase'] == 'execute':
        if intent.status not in {EndpointRestartIntent.STATUS_APPROVED, EndpointRestartIntent.STATUS_NOTIFIED,
                                  EndpointRestartIntent.STATUS_QUEUED}:
            raise ValueError('restart_execution_not_authorized')
        if intent.approved_at and not _approver_for(intent):
            raise ValueError('restart_approver_authorization_changed')
        if intent.mode == EndpointRestartIntent.MODE_WINDOW and not _notice_fits_window(intent, timezone.now()):
            raise ValueError('restart_notice_exceeds_authorized_window')
        _assert_no_mutating_conflicts(job.endpoint, exclude_job_id=job.pk)
    if intent.policy_context:
        from .models import AutomationOccurrence
        occurrence = AutomationOccurrence.objects.select_for_update().filter(
            pk=intent.policy_context.get('occurrence_id'), endpoint=job.endpoint,
            revision=intent.policy_context.get('revision'), expires_at=intent.expires_at).first()
        if not occurrence:
            raise ValueError('restart_policy_occurrence_invalid')
        from .execution_policies import revalidate_policy_dispatch
        revalidate_policy_dispatch(job, occurrence)


@transaction.atomic
def process_pending_restart_intents(now=None, limit=20):
    now = now or timezone.now()
    if not getattr(settings, 'NIGHTOWL_JOB_AUTOMATIONS_ENABLED', False):
        return {'processed': 0, 'failed': 0}
    limit = max(1, min(int(limit), 100))
    stale_attempts = EndpointRestartAttempt.objects.select_for_update().select_related('intent', 'job').filter(
        intent__status=EndpointRestartIntent.STATUS_QUEUED,
        job__status=AgentJob.STATUS_QUEUED, job__expires_at__lte=now).order_by('job__expires_at')[:limit]
    for attempt in stale_attempts:
        job = attempt.job
        intent = EndpointRestartIntent.objects.select_for_update().get(pk=attempt.intent_id)
        if job.status != AgentJob.STATUS_QUEUED or intent.status != EndpointRestartIntent.STATUS_QUEUED:
            continue
        job.status, job.error_code, job.finished_at = AgentJob.STATUS_EXPIRED, 'RESTART_JOB_EXPIRED', now
        job.save(update_fields=['status', 'error_code', 'finished_at', 'updated_at'])
        attempt.outcome, attempt.completed_at = 'inconclusive', now
        attempt.evidence = {'job_status': 'expired', 'reconciliation_required': False}
        attempt.save(update_fields=['outcome', 'completed_at', 'evidence'])
        intent.status, intent.status_reason, intent.next_action_at = EndpointRestartIntent.STATUS_EXPIRED, 'restart_job_expired', None
        intent.save(update_fields=['status', 'status_reason', 'next_action_at', 'updated_at'])
        _finish_policy_occurrence(intent, 'expired', intent.status_reason)
        _audit(intent, 'endpoint.restart.expired', None, metadata={'job_id': str(job.pk)})
    awaiting = EndpointRestartIntent.objects.filter(
        status=EndpointRestartIntent.STATUS_AWAITING_RETURN,
        reconciliation_expires_at__isnull=False, reconciliation_expires_at__lte=now)
    for intent in awaiting.select_for_update()[:limit]:
        intent.status = EndpointRestartIntent.STATUS_INCONCLUSIVE
        intent.status_reason = 'restart_return_reconciliation_expired'
        intent.next_action_at = None
        _append_evidence(intent, {'at': now.isoformat(), 'event': 'return_reconciliation_expired',
                                  'reconciliation_required': True})
        intent.save(update_fields=['status', 'status_reason', 'next_action_at', 'evidence', 'updated_at'])
        attempt = intent.attempts.select_for_update().filter(phase='execute').order_by('-sequence').first()
        if attempt and attempt.outcome == 'inconclusive':
            attempt.evidence = {**(attempt.evidence if isinstance(attempt.evidence, dict) else {}),
                                'return_deadline_elapsed': True}
            attempt.save(update_fields=['evidence'])
        _finish_policy_occurrence(intent, 'blocked', intent.status_reason)
        _audit(intent, 'endpoint.restart.reconciliation_expired', None,
               metadata={'job_id': str(attempt.job_id) if attempt else ''})
    query = EndpointRestartIntent.objects.filter(
        status__in=(EndpointRestartIntent.STATUS_DEFERRED, EndpointRestartIntent.STATUS_WAITING_WINDOW),
        next_action_at__lte=now, expires_at__gt=now).order_by('next_action_at', 'created_at')
    if connection.features.has_select_for_update_skip_locked:
        query = query.select_for_update(skip_locked=True)
    else:
        query = query.select_for_update()
    processed = failed = 0
    for intent in query[:limit]:
        if intent.mode == EndpointRestartIntent.MODE_WINDOW and not _notice_fits_window(intent, now):
            intent.next_action_at = _next_window_start(intent, now)
            intent.status_reason = 'outside_authorized_window'
            intent.save(update_fields=['next_action_at', 'status_reason', 'updated_at'])
            continue
        if intent.mode == EndpointRestartIntent.MODE_NOTIFY_DEFER and intent.deferral_count >= intent.max_deferrals:
            intent.status = EndpointRestartIntent.STATUS_PENDING_APPROVAL
            intent.status_reason = 'deferrals_exhausted'
            intent.next_action_at = None
            intent.save(update_fields=['status', 'status_reason', 'next_action_at', 'updated_at'])
            _audit(intent, 'endpoint.restart.intervention_required', None, reason=intent.status_reason)
            processed += 1
            continue
        actor = _actor_for(intent)
        if not actor:
            intent.status = EndpointRestartIntent.STATUS_INCONCLUSIVE
            intent.status_reason = 'restart_actor_not_authorized'
            intent.next_action_at = None
            intent.save(update_fields=['status', 'status_reason', 'next_action_at', 'updated_at'])
            _audit(intent, 'endpoint.restart.blocked', None, reason=intent.status_reason)
            failed += 1
            continue
        try:
            _make_job(intent, 'inspect', None, now=now)
            processed += 1
        except (ValueError, AgentMachine.DoesNotExist) as error:
            intent.status = EndpointRestartIntent.STATUS_INCONCLUSIVE
            intent.status_reason = str(error)[:80]
            intent.next_action_at = None
            intent.save(update_fields=['status', 'status_reason', 'next_action_at', 'updated_at'])
            _audit(intent, 'endpoint.restart.blocked', None, reason=intent.status_reason)
            failed += 1
    # Expiry is terminal and never results in a late reboot.
    expired = EndpointRestartIntent.objects.filter(
        status__in=ACTIVE_INTENTS - {EndpointRestartIntent.STATUS_AWAITING_RETURN}, expires_at__lte=now)
    for intent in expired.select_for_update()[:limit]:
        intent.status = EndpointRestartIntent.STATUS_EXPIRED
        intent.status_reason = 'intent_window_elapsed'
        intent.next_action_at = None
        intent.save(update_fields=['status', 'status_reason', 'next_action_at', 'updated_at'])
        _audit(intent, 'endpoint.restart.expired', None, reason=intent.status_reason)
        _finish_policy_occurrence(intent, 'expired', intent.status_reason)
    return {'processed': processed, 'failed': failed}


@transaction.atomic
def reconcile_restart_boot(endpoint, machine_id, last_boot_time, uptime_seconds, *, observed_at=None):
    """Confirm only a new boot observed on the same bound endpoint identity."""
    observed_at = observed_at or timezone.now()
    if (not machine_id or machine_id != endpoint.machine_id or type(uptime_seconds) is not int
            or uptime_seconds < 0):
        return False
    boot_at = _parse_datetime(last_boot_time)
    if not boot_at:
        return False
    intent = EndpointRestartIntent.objects.select_for_update().filter(
        endpoint=endpoint, machine_id_snapshot=machine_id,
        reboot_requested_at__isnull=False).filter(
            Q(status=EndpointRestartIntent.STATUS_AWAITING_RETURN)
            | Q(status=EndpointRestartIntent.STATUS_INCONCLUSIVE,
                status_reason='restart_return_reconciliation_expired')
        ).order_by('-reboot_requested_at').first()
    if (not intent or boot_at <= intent.reboot_requested_at
            or (intent.baseline_last_boot_at and boot_at <= intent.baseline_last_boot_at)
            or (intent.baseline_uptime_seconds is not None and uptime_seconds >= intent.baseline_uptime_seconds)):
        return False
    intent.status = EndpointRestartIntent.STATUS_CONFIRMED
    intent.status_reason = 'new_boot_confirmed_for_same_identity'
    _append_evidence(intent, {'at': observed_at.isoformat(), 'event': 'reboot_confirmed',
        'machine_id': machine_id, 'last_boot_time': boot_at.isoformat(), 'uptime_seconds': uptime_seconds,
        'source': 'authenticated_inventory_collection'})
    intent.save(update_fields=['status', 'status_reason', 'evidence', 'updated_at'])
    attempt = EndpointRestartAttempt.objects.select_for_update().filter(
        intent=intent, phase='execute').order_by('-sequence').first()
    if attempt:
        attempt.outcome = 'reboot_confirmed'
        attempt.evidence = {**(attempt.evidence if isinstance(attempt.evidence, dict) else {}),
            'boot_confirmation': {'machine_id': machine_id, 'last_boot_time': boot_at.isoformat(),
                                  'uptime_seconds': uptime_seconds, 'observed_at': observed_at.isoformat()}}
        attempt.completed_at = observed_at
        attempt.save(update_fields=['outcome', 'evidence', 'completed_at'])
    intent.reconciliation_expires_at = None
    intent.save(update_fields=['reconciliation_expires_at', 'updated_at'])
    _finish_policy_occurrence(intent, 'succeeded', 'reboot_confirmed')
    _audit(intent, 'endpoint.restart.confirmed', None,
           metadata={'last_boot_time': boot_at.isoformat(), 'uptime_seconds': uptime_seconds})
    return True


@transaction.atomic
def reconcile_restart_job_failure(job):
    context = job.payload.get('restart_context') if isinstance(job.payload, dict) else None
    if not isinstance(context, dict):
        return False
    attempt = EndpointRestartAttempt.objects.select_for_update().select_related('intent').filter(
        job=job, intent_id=context.get('intent_id'), sequence=context.get('sequence')).first()
    if not attempt:
        return False
    intent = EndpointRestartIntent.objects.select_for_update().get(pk=attempt.intent_id)
    attempt.outcome = 'inconclusive'
    attempt.evidence = {'job_status': job.status, 'error_code': str(job.error_code or '')[:64],
                        'reconciliation_required': job.status in {'timed_out', 'interrupted'}}
    attempt.completed_at = timezone.now()
    attempt.save(update_fields=['outcome', 'evidence', 'completed_at'])
    ambiguous_execute = (context.get('phase') == 'execute'
                         and job.status in {AgentJob.STATUS_TIMED_OUT, AgentJob.STATUS_INTERRUPTED})
    intent.status = (EndpointRestartIntent.STATUS_AWAITING_RETURN if ambiguous_execute
                     else EndpointRestartIntent.STATUS_INCONCLUSIVE)
    intent.status_reason = ('restart_execution_result_unknown' if ambiguous_execute
                            else 'restart_job_result_unconfirmed')
    intent.next_action_at = None
    _append_evidence(intent, {'at': attempt.completed_at.isoformat(), 'event': 'job_result_unconfirmed',
        'job_id': str(job.pk), 'job_status': job.status, 'phase': context.get('phase'),
        'error_code': str(job.error_code or '')[:64]})
    intent.save(update_fields=['status', 'status_reason', 'next_action_at', 'evidence', 'updated_at'])
    if ambiguous_execute:
        reconciliation_hours = max(1, min(168, int(getattr(
            settings, 'NIGHTOWL_WINDOWS_RESTART_RECONCILIATION_HOURS', 24))))
        intent.reconciliation_expires_at = timezone.now() + timedelta(hours=reconciliation_hours)
        intent.save(update_fields=['reconciliation_expires_at', 'updated_at'])
        _mark_policy_occurrence_waiting(intent)
    else:
        _finish_policy_occurrence(intent, 'blocked', intent.status_reason)
    _audit(intent, 'endpoint.restart.inconclusive', None,
           metadata={'job_id': str(job.pk), 'job_status': job.status,
                     'error_code': str(job.error_code or '')[:64]})
    return True


@transaction.atomic
def defer_restart_policy_dispatch(job, reason='policy_condition_changed'):
    context = job.payload.get('restart_context') if isinstance(job.payload, dict) else None
    if not isinstance(context, dict):
        return False
    intent = EndpointRestartIntent.objects.select_for_update().filter(
        pk=context.get('intent_id'), endpoint=job.endpoint,
        status=EndpointRestartIntent.STATUS_QUEUED).first()
    if not intent or not intent.policy_context:
        return False
    intent.status = EndpointRestartIntent.STATUS_WAITING_WINDOW
    intent.status_reason = str(reason)[:80]
    intent.next_action_at = min(timezone.now() + timedelta(minutes=5), intent.expires_at)
    _append_evidence(intent, {'at': timezone.now().isoformat(), 'event': 'policy_dispatch_deferred',
        'job_id': str(job.pk), 'reason': intent.status_reason})
    intent.save(update_fields=['status', 'status_reason', 'next_action_at', 'evidence', 'updated_at'])
    _mark_policy_occurrence_waiting(intent)
    _audit(intent, 'endpoint.restart.policy_deferred', None,
           metadata={'job_id': str(job.pk), 'reason': intent.status_reason})
    return True


@transaction.atomic
def block_restart_job(job, reason='restart_dispatch_blocked'):
    context = job.payload.get('restart_context') if isinstance(job.payload, dict) else None
    if not isinstance(context, dict):
        return False
    attempt = EndpointRestartAttempt.objects.select_for_update().filter(
        job=job, intent_id=context.get('intent_id'), sequence=context.get('sequence')).first()
    if not attempt:
        return False
    intent = EndpointRestartIntent.objects.select_for_update().get(pk=attempt.intent_id)
    if intent.status in {EndpointRestartIntent.STATUS_CANCELLED, EndpointRestartIntent.STATUS_CONFIRMED,
                         EndpointRestartIntent.STATUS_REPORTED, EndpointRestartIntent.STATUS_EXPIRED}:
        return False
    attempt.outcome = 'failed'
    attempt.completed_at = timezone.now()
    attempt.evidence = {'job_status': job.status, 'reason': str(reason)[:80]}
    attempt.save(update_fields=['outcome', 'completed_at', 'evidence'])
    intent.status = EndpointRestartIntent.STATUS_FAILED
    intent.status_reason = str(reason)[:80]
    intent.next_action_at = None
    _append_evidence(intent, {'at': timezone.now().isoformat(), 'event': 'dispatch_blocked',
        'job_id': str(job.pk), 'reason': intent.status_reason})
    intent.save(update_fields=['status', 'status_reason', 'next_action_at', 'evidence', 'updated_at'])
    _finish_policy_occurrence(intent, 'blocked', intent.status_reason)
    _audit(intent, 'endpoint.restart.blocked', None,
           metadata={'job_id': str(job.pk), 'reason': intent.status_reason})
    return True


def _validate_agent_output(job, output):
    context = job.payload.get('restart_context') or {}
    if (not isinstance(output, dict) or output.get('schema_version') != 1
            or output.get('action_id') != 'windows_restart' or output.get('action_version') != 1
            or output.get('intent_id') != context.get('intent_id')
            or output.get('machine_id') != job.endpoint.machine_id
            or output.get('phase') != context.get('phase')
            or output.get('state') not in {'observed', 'notified', 'approved', 'deferred',
                                           'no_response', 'reboot_requested', 'blocked', 'failed'}
            or not isinstance(output.get('evidence'), dict)):
        raise ValueError('restart_result_invalid')
    evidence = output['evidence']
    if context.get('phase') == 'inspect':
        if (evidence.get('machine_id') != job.endpoint.machine_id
                or evidence.get('reboot_state') not in {'pending', 'not_pending', 'indeterminate'}
                or evidence.get('session_state') not in {'none', 'users_present', 'indeterminate'}
                or not isinstance(evidence.get('sources'), list)
                or not isinstance(evidence.get('collected_at'), str)):
            raise ValueError('restart_evidence_invalid')
        if not isinstance(evidence.get('sessions'), list) or any(
                not isinstance(row, dict) or type(row.get('session_id')) is not int
                or row.get('state') not in {'active', 'locked', 'connected', 'disconnected', 'no_user'}
                or (row.get('state') != 'no_user' and not isinstance(row.get('user_sid'), str))
                for row in evidence.get('sessions', [])):
            raise ValueError('restart_session_evidence_invalid')
    if context.get('phase') == 'notify':
        if (evidence.get('delivery') not in {'delivered', 'partial', 'failed', 'unknown'}
                or evidence.get('decision') not in {'restart', 'defer', 'no_response', 'not_applicable'}
                or not isinstance(evidence.get('sessions'), list)
                or not isinstance(evidence.get('session_snapshot'), list)
                or any(not isinstance(row, dict) or type(row.get('session_id')) is not int
                       or not isinstance(row.get('user_sid'), str) or not row['user_sid']
                       or row.get('state') != 'active' for row in evidence['session_snapshot'])):
            raise ValueError('restart_notification_evidence_invalid')
        response_sessions = evidence['sessions']
        snapshot_ids = {row['session_id'] for row in evidence['session_snapshot']}
        if (len(snapshot_ids) != len(evidence['session_snapshot'])
                or {row.get('session_id') for row in response_sessions if isinstance(row, dict)} != snapshot_ids
                or any(not isinstance(row, dict) or row.get('delivery') not in {'delivered', 'failed', 'unknown'}
                       for row in response_sessions)
                or (output['state'] in {'approved', 'deferred'}
                    and any(row.get('delivery') != 'delivered' for row in response_sessions))):
            raise ValueError('restart_notification_session_binding_invalid')
    if context.get('phase') == 'execute':
        if output['state'] == 'reboot_requested':
            expected_sessions = context.get('session_snapshot')
            actual_sessions = evidence.get('sessions')
            if (not isinstance(expected_sessions, list) or not isinstance(actual_sessions, list)
                    or _session_identity_set(expected_sessions) != _session_identity_set(actual_sessions)
                    or any(row.get('state') not in {'active', 'locked', 'connected', 'disconnected'}
                           for row in actual_sessions if isinstance(row, dict))):
                raise ValueError('restart_session_set_changed')
        if output['state'] == 'reboot_requested' and (
                evidence.get('force_apps_closed') is not False
                or evidence.get('machine_id') != job.endpoint.machine_id
                or not isinstance(evidence.get('requested_at'), str)
                or not isinstance(evidence.get('last_boot_time_before'), str)
                or type(evidence.get('uptime_seconds_before')) is not int):
            raise ValueError('restart_execution_evidence_invalid')
    return output


def _session_identity_set(rows):
    return {(row.get('session_id'), row.get('user_sid'), row.get('state'))
            for row in rows if isinstance(row, dict)}


@transaction.atomic
def reconcile_restart_job(job, result):
    context = job.payload.get('restart_context') if isinstance(job.payload, dict) else None
    if not isinstance(context, dict):
        return False
    attempt = EndpointRestartAttempt.objects.select_for_update().select_related('intent').filter(
        job=job, intent_id=context.get('intent_id'), sequence=context.get('sequence')).first()
    if not attempt:
        raise ValueError('restart_attempt_binding_invalid')
    output = _validate_agent_output(job, result.get('output') if isinstance(result, dict) else None)
    intent = EndpointRestartIntent.objects.select_for_update().get(pk=attempt.intent_id)
    evidence = output['evidence']
    attempt.outcome = output['state']
    attempt.evidence = evidence
    attempt.completed_at = timezone.now()
    attempt.save(update_fields=['outcome', 'evidence', 'completed_at'])
    _append_evidence(intent, {'at': attempt.completed_at.isoformat(), 'event': 'agent_result',
        'job_id': str(job.pk), 'phase': attempt.phase, 'state': output['state'], 'evidence': evidence})
    phase = attempt.phase
    local_condition = evidence.get('policy_condition') if isinstance(evidence.get('policy_condition'), dict) else None
    if (attempt.phase == 'execute' and local_condition
            and local_condition.get('state') in {'not_met', 'indeterminate'}):
        handling = (job.payload.get('policy_context') or {}).get('condition_handling')
        intent.status = (EndpointRestartIntent.STATUS_WAITING_WINDOW
                         if handling == 'wait' and intent.expires_at > timezone.now()
                         else EndpointRestartIntent.STATUS_FAILED)
        intent.status_reason = 'local_condition_' + local_condition['state']
        intent.next_action_at = (min(timezone.now() + timedelta(minutes=5), intent.expires_at)
                                 if intent.status == EndpointRestartIntent.STATUS_WAITING_WINDOW else None)
        if intent.status == EndpointRestartIntent.STATUS_WAITING_WINDOW:
            _mark_policy_occurrence_waiting(intent)
        else:
            _finish_policy_occurrence(intent, 'skipped', intent.status_reason)
    elif output['state'] in {'blocked', 'failed', 'no_response'}:
        intent.status = (EndpointRestartIntent.STATUS_INCONCLUSIVE if output['state'] != 'failed'
                         else EndpointRestartIntent.STATUS_FAILED)
        intent.status_reason = str(evidence.get('reason') or output['state'])[:80]
        intent.next_action_at = None
    elif phase == 'inspect':
        intent.baseline_last_boot_at = _parse_datetime(evidence.get('last_boot_time'))
        intent.baseline_uptime_seconds = evidence.get('uptime_seconds') if type(evidence.get('uptime_seconds')) is int else None
        intent.evidence = {**(intent.evidence or {}), 'latest_reboot_state': evidence['reboot_state'],
                           'latest_session_state': evidence['session_state'],
                           'latest_sessions': evidence.get('sessions', [])}
        if intent.mode == EndpointRestartIntent.MODE_INFORM:
            intent.status = EndpointRestartIntent.STATUS_REPORTED
            intent.status_reason = 'information_only'
            _finish_policy_occurrence(intent, 'succeeded', 'restart_state_reported')
        elif intent.mode == EndpointRestartIntent.MODE_APPROVAL:
            intent.status = EndpointRestartIntent.STATUS_PENDING_APPROVAL
            intent.status_reason = 'waiting_for_technician_approval'
            if intent.policy_context:
                _finish_policy_occurrence(intent, 'blocked', 'technician_approval_not_supported_for_policy')
        elif evidence['reboot_state'] != 'pending' and not intent.maintenance_authorized:
            intent.status = EndpointRestartIntent.STATUS_INCONCLUSIVE
            intent.status_reason = 'reboot_not_confirmed'
        elif intent.mode == EndpointRestartIntent.MODE_NO_USERS and evidence['session_state'] == 'none':
            _make_job(intent, 'execute', None)
        elif intent.mode == EndpointRestartIntent.MODE_NO_USERS and evidence['session_state'] == 'users_present':
            intent.status = EndpointRestartIntent.STATUS_WAITING_WINDOW
            intent.status_reason = 'interactive_user_present'
            intent.next_action_at = timezone.now() + timedelta(minutes=intent.defer_minutes)
            _mark_policy_occurrence_waiting(intent)
        elif intent.mode == EndpointRestartIntent.MODE_NO_USERS:
            intent.status = EndpointRestartIntent.STATUS_INCONCLUSIVE
            intent.status_reason = 'interactive_session_state_indeterminate'
            _finish_policy_occurrence(intent, 'blocked', intent.status_reason)
        elif intent.mode == EndpointRestartIntent.MODE_WINDOW and not _notice_fits_window(intent, timezone.now()):
            intent.status = EndpointRestartIntent.STATUS_WAITING_WINDOW
            intent.status_reason = 'notice_exceeds_authorized_window'
            intent.next_action_at = _next_window_start(intent, timezone.now())
            _mark_policy_occurrence_waiting(intent)
        elif intent.mode == EndpointRestartIntent.MODE_WINDOW:
            _make_job(intent, 'execute', None)
        elif intent.mode == EndpointRestartIntent.MODE_NOTIFY_DEFER:
            _make_job(intent, 'notify', None)
        else:
            intent.status = EndpointRestartIntent.STATUS_INCONCLUSIVE
            intent.status_reason = 'restart_mode_unhandled'
    elif phase == 'notify':
        intent.evidence = {**(intent.evidence if isinstance(intent.evidence, dict) else {}),
                           'latest_sessions': evidence.get('session_snapshot', [])}
        decision = evidence['decision']
        if output['state'] == 'deferred' or decision == 'defer':
            intent.deferral_count += 1
            intent.status = (EndpointRestartIntent.STATUS_DEFERRED if intent.deferral_count < intent.max_deferrals
                             else EndpointRestartIntent.STATUS_PENDING_APPROVAL)
            intent.status_reason = 'user_deferred' if intent.deferral_count < intent.max_deferrals else 'deferrals_exhausted'
            intent.next_action_at = (timezone.now() + timedelta(minutes=intent.defer_minutes)
                                     if intent.status == EndpointRestartIntent.STATUS_DEFERRED else None)
            if intent.status == EndpointRestartIntent.STATUS_DEFERRED:
                _mark_policy_occurrence_waiting(intent)
            if intent.status == EndpointRestartIntent.STATUS_PENDING_APPROVAL:
                _audit(intent, 'endpoint.restart.intervention_required', None, reason=intent.status_reason)
        elif output['state'] == 'approved' or decision == 'restart':
            intent.status = EndpointRestartIntent.STATUS_APPROVED
            intent.status_reason = 'user_acknowledged'
            _make_job(intent, 'execute', None)
        else:
            intent.status = EndpointRestartIntent.STATUS_INCONCLUSIVE
            intent.status_reason = 'notification_not_acknowledged'
            intent.next_action_at = None
    elif phase == 'execute':
        if output['state'] == 'reboot_requested':
            intent.status = EndpointRestartIntent.STATUS_AWAITING_RETURN
            intent.status_reason = 'awaiting_new_boot_evidence'
            intent.reboot_requested_at = _parse_datetime(evidence.get('requested_at')) or timezone.now()
            intent.baseline_last_boot_at = _parse_datetime(evidence.get('last_boot_time_before')) or intent.baseline_last_boot_at
            execution_uptime = evidence.get('uptime_seconds_before')
            if type(execution_uptime) is int:
                intent.baseline_uptime_seconds = execution_uptime
            intent.next_action_at = None
            reconciliation_hours = max(1, min(168, int(getattr(
                settings, 'NIGHTOWL_WINDOWS_RESTART_RECONCILIATION_HOURS', 24))))
            intent.reconciliation_expires_at = timezone.now() + timedelta(hours=reconciliation_hours)
        else:
            intent.status = EndpointRestartIntent.STATUS_INCONCLUSIVE
            intent.status_reason = str(evidence.get('reason') or 'restart_result_unknown')[:80]
            intent.next_action_at = None
    intent.save()
    if intent.status in {EndpointRestartIntent.STATUS_FAILED, EndpointRestartIntent.STATUS_INCONCLUSIVE,
                         EndpointRestartIntent.STATUS_EXPIRED}:
        _finish_policy_occurrence(intent, 'blocked', intent.status_reason)
    elif intent.status == EndpointRestartIntent.STATUS_AWAITING_RETURN:
        _mark_policy_occurrence_waiting(intent)
    _audit(intent, 'endpoint.restart.reconciled', None,
           metadata={'job_id': str(job.pk), 'phase': phase, 'state': output['state'],
                     'deferral_count': intent.deferral_count})
    return True


def _parse_datetime(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return timezone.make_aware(parsed) if timezone.is_naive(parsed) else parsed
    except (TypeError, ValueError):
        return None


def _mark_policy_occurrence_waiting(intent):
    if not intent.policy_context:
        return
    from .models import AutomationOccurrence
    occurrence = AutomationOccurrence.objects.select_for_update().filter(
        pk=intent.policy_context.get('occurrence_id'), endpoint=intent.endpoint,
        revision=intent.policy_context.get('revision')).first()
    if occurrence and occurrence.status not in {'succeeded', 'failed', 'skipped', 'expired', 'cancelled', 'blocked'}:
        occurrence.status = 'enqueued'
        occurrence.reason = intent.status_reason
        occurrence.save(update_fields=['status', 'reason'])


def _finish_policy_occurrence(intent, status, reason):
    if not intent.policy_context:
        return
    from .models import AutomationOccurrence
    occurrence = AutomationOccurrence.objects.select_for_update().filter(
        pk=intent.policy_context.get('occurrence_id'), endpoint=intent.endpoint,
        revision=intent.policy_context.get('revision')).first()
    if occurrence and occurrence.status not in {'succeeded', 'failed', 'skipped', 'expired', 'cancelled'}:
        occurrence.status = status
        occurrence.reason = reason[:80]
        snapshot = occurrence.snapshot if isinstance(occurrence.snapshot, dict) else {}
        snapshot['restart_result'] = {'intent_id': str(intent.pk), 'status': intent.status,
                                      'reason': reason[:80], 'recorded_at': timezone.now().isoformat()}
        occurrence.snapshot = snapshot
        occurrence.save(update_fields=['status', 'reason', 'snapshot'])
        from .execution_policies import IntelligentExecutionPolicy, IntelligentExecutionPolicyRevision, _audit_policy
        policy = IntelligentExecutionPolicy.objects.filter(automation_definition=occurrence.definition).first()
        revision = IntelligentExecutionPolicyRevision.objects.filter(
            policy=policy, revision=occurrence.revision).first() if policy else None
        if revision:
            _audit_policy(policy, 'occurrence', None, revision, occurrence_id=str(occurrence.pk),
                          endpoint_id=str(occurrence.endpoint_id), status=status, reason=reason,
                          restart_intent_id=str(intent.pk))
@transaction.atomic
def approve_restart_intent(user, intent_id, reason):
    _authorize(user, 'agents.approve_endpoint_restart')
    if not isinstance(reason, str) or not 5 <= len(reason.strip()) <= 500:
        raise ValueError('restart_approval_reason_required')
    intent = EndpointRestartIntent.objects.select_for_update().select_related('endpoint').filter(pk=intent_id).first()
    if not intent:
        raise EndpointRestartIntent.DoesNotExist
    if intent.status != EndpointRestartIntent.STATUS_PENDING_APPROVAL or intent.expires_at <= timezone.now():
        raise ValueError('restart_approval_not_available')
    allowed, error = endpoint_allowed(intent.endpoint, manual=not bool(intent.policy_context))
    if not allowed:
        raise ValueError(error)
    intent.approved_by = user
    intent.approved_by_snapshot = user.get_username()
    intent.approved_at = timezone.now()
    intent.status = EndpointRestartIntent.STATUS_APPROVED
    intent.status_reason = reason.strip()
    intent.save(update_fields=['approved_by', 'approved_by_snapshot', 'approved_at', 'status', 'status_reason', 'updated_at'])
    job = _make_job(intent, 'execute', user)
    _audit(intent, 'endpoint.restart.approved', user, reason=reason.strip(), metadata={'job_id': str(job.pk)})
    return intent, job


class RestartManagementView(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request, endpoint_id):
        body = request.data if isinstance(request.data, dict) else {}
        if set(body) != {'request_id', 'parameters'}:
            return Response({'error': 'restart_request_invalid'}, status=400)
        try:
            intent, job = create_restart_intent(request.user, endpoint_id, body['parameters'],
                                                body['request_id'], request=request)
        except PermissionError:
            return Response({'error': 'restart_forbidden'}, status=403)
        except AgentMachine.DoesNotExist:
            return Response({'error': 'endpoint_not_found'}, status=404)
        except ValueError as error:
            return Response({'error': str(error)}, status=409)
        return Response({'intent_id': str(intent.pk), 'job_id': str(job.pk) if job else None,
                         'status': intent.status, 'expires_at': intent.expires_at.isoformat()}, status=201)

    def get(self, request, endpoint_id):
        if not (request.user.is_active and is_nightowl_operator(request.user)
                and request.user.has_perm('agents.view_agentmachine')):
            return Response({'error': 'restart_forbidden'}, status=403)
        endpoint = AgentMachine.objects.filter(pk=endpoint_id).first()
        if not endpoint:
            return Response({'error': 'endpoint_not_found'}, status=404)
        rows = EndpointRestartIntent.objects.filter(endpoint=endpoint).select_related(
            'approved_by').prefetch_related('attempts__job').order_by('-created_at')[:50]
        def safe_evidence(value):
            if not isinstance(value, dict):
                return {}
            allowed = {'event', 'at', 'phase', 'state', 'job_id', 'reason', 'decision',
                       'delivery', 'error_code', 'reconciliation_required', 'return_deadline_elapsed',
                       'source', 'last_boot_time', 'uptime_seconds', 'observed_at'}
            return {key: item for key, item in value.items() if key in allowed
                    and isinstance(item, (str, int, bool, type(None)))}
        return Response({'endpoint_id': str(endpoint.pk), 'machine_id': endpoint.machine_id,
            'can_approve': request.user.is_active and request.user.has_perm('agents.approve_endpoint_restart'),
            'can_cancel': request.user.is_active and request.user.has_perm('agents.control_endpoint_restart'),
            'intents': [{'intent_id': str(item.pk), 'request_id': str(item.request_id), 'mode': item.mode,
                         'status': item.status, 'reason': item.reason, 'status_reason': item.status_reason,
                         'deferral_count': item.deferral_count, 'max_deferrals': item.max_deferrals,
                         'next_action_at': item.next_action_at.isoformat() if item.next_action_at else None,
                         'expires_at': item.expires_at.isoformat(),
                         'approved_by': item.approved_by_snapshot,
                         'attempts': [{'sequence': attempt.sequence, 'phase': attempt.phase,
                             'outcome': attempt.outcome, 'created_at': attempt.created_at.isoformat(),
                             'completed_at': attempt.completed_at.isoformat() if attempt.completed_at else None,
                             'job_id': str(attempt.job_id), 'evidence': safe_evidence(attempt.evidence)}
                             for attempt in item.attempts.all()]}
                        for item in rows]})


class RestartApprovalView(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request, intent_id):
        body = request.data if isinstance(request.data, dict) else {}
        try:
            intent, job = approve_restart_intent(request.user, intent_id, body.get('reason', ''))
        except PermissionError:
            return Response({'error': 'restart_forbidden'}, status=403)
        except EndpointRestartIntent.DoesNotExist:
            return Response({'error': 'restart_intent_not_found'}, status=404)
        except ValueError as error:
            return Response({'error': str(error)}, status=409)
        return Response({'intent_id': str(intent.pk), 'job_id': str(job.pk),
                         'status': intent.status}, status=201)


@transaction.atomic
def cancel_restart_intent(user, intent_id, reason):
    _authorize(user, 'agents.control_endpoint_restart')
    if not isinstance(reason, str) or not 5 <= len(reason.strip()) <= 500:
        raise ValueError('restart_cancel_reason_required')
    intent = EndpointRestartIntent.objects.select_for_update().select_related('endpoint').filter(pk=intent_id).first()
    if not intent:
        raise EndpointRestartIntent.DoesNotExist
    if intent.status not in ACTIVE_INTENTS:
        raise ValueError('restart_cancel_not_available')
    if intent.status in {EndpointRestartIntent.STATUS_REBOOT_REQUESTED,
                         EndpointRestartIntent.STATUS_AWAITING_RETURN}:
        raise ValueError('restart_already_requested')
    latest = intent.attempts.select_for_update().select_related('job').order_by('-sequence').first()
    if latest and latest.job.status in {AgentJob.STATUS_SENT, AgentJob.STATUS_RUNNING}:
        raise ValueError('restart_job_already_dispatched')
    if latest and latest.job.status == AgentJob.STATUS_QUEUED:
        job = latest.job
        job.status = AgentJob.STATUS_CANCELLED
        job.error_code = 'RESTART_CANCELLED_BY_OPERATOR'
        job.finished_at = timezone.now()
        job.save(update_fields=['status', 'error_code', 'finished_at', 'updated_at'])
        latest.outcome = 'cancelled'
        latest.completed_at = timezone.now()
        latest.save(update_fields=['outcome', 'completed_at'])
    intent.status = EndpointRestartIntent.STATUS_CANCELLED
    intent.status_reason = 'operator_cancelled'
    intent.next_action_at = None
    _append_evidence(intent, {'at': timezone.now().isoformat(), 'event': 'cancelled',
                              'actor': user.get_username(), 'reason': reason.strip()})
    intent.save(update_fields=['status', 'status_reason', 'next_action_at', 'evidence', 'updated_at'])
    _finish_policy_occurrence(intent, 'cancelled', 'operator_cancelled')
    _audit(intent, 'endpoint.restart.cancelled', user, reason=reason.strip())
    return intent


class RestartIntentControlView(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request, intent_id):
        try:
            intent = cancel_restart_intent(request.user, intent_id,
                                           request.data.get('reason', '') if isinstance(request.data, dict) else '')
        except PermissionError:
            return Response({'error': 'restart_forbidden'}, status=403)
        except EndpointRestartIntent.DoesNotExist:
            return Response({'error': 'restart_intent_not_found'}, status=404)
        except ValueError as error:
            return Response({'error': str(error)}, status=409)
        return Response({'intent_id': str(intent.pk), 'status': intent.status}, status=200)
