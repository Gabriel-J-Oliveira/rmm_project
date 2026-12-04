"""Bounded printer campaigns over the existing 08C AgentJob executor."""
import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.db import connection, transaction
from django.db.models import Count, F, Q, Window
from django.db.models.functions import Lower, RowNumber
from django.utils import timezone

from config.authz import is_nightowl_technical_user
from .models import (AgentJob, AgentJobResultReceipt, AgentMachine, AuditEvent,
    PrinterOperationCampaign, PrinterOperationCampaignAttempt, PrinterOperationCampaignSchedulerState,
    PrinterOperationCampaignTarget)
from .printer_operations import (_authorized_operator, _endpoint_allowed, _snapshot,
    assert_no_unreconciled_printer_operation, create_printer_operation_job,
    validate_printer_completion, _valid_result)

MAX_TARGETS = 1000
ACTIVE_JOB_STATES = (AgentJob.STATUS_QUEUED, AgentJob.STATUS_SENT, AgentJob.STATUS_RUNNING)
MUTATING_OPERATIONS = {'install', 'update', 'repair', 'remove'}
PRE_DISPATCH_REMATERIALIZATION_REASONS = {
    'campaign_paused_before_dispatch', 'execution_policy_paused',
    'condition_not_met', 'condition_indeterminate',
}
RETRY_BACKOFF = (900, 3600, 14400)
PREFLIGHTABLE_STATES = {PrinterOperationCampaignTarget.STATE_READY,
    PrinterOperationCampaignTarget.STATE_WAITING_ONLINE,
    PrinterOperationCampaignTarget.STATE_WAITING_CONFLICT}


class PrinterCampaignError(ValueError):
    def __init__(self, code, status=400):
        self.code = code
        self.status = status
        super().__init__(code)


def printer_campaign_limits():
    try:
        values = {
            'global_concurrency': int(settings.NIGHTOWL_PRINTER_CAMPAIGNS_GLOBAL_CONCURRENCY),
            'verification_concurrency': int(settings.NIGHTOWL_PRINTER_CAMPAIGNS_VERIFICATION_CONCURRENCY),
            'default_concurrency': int(settings.NIGHTOWL_PRINTER_CAMPAIGNS_DEFAULT_CONCURRENCY),
            'admission_per_round': int(settings.NIGHTOWL_PRINTER_CAMPAIGNS_ADMISSION_PER_ROUND),
            'offline_days': int(settings.NIGHTOWL_PRINTER_CAMPAIGNS_OFFLINE_DAYS),
            'max_retries': int(settings.NIGHTOWL_PRINTER_CAMPAIGNS_MAX_ADDITIONAL_RETRIES),
            'retry_delays_seconds': [int(value) for value in settings.NIGHTOWL_PRINTER_CAMPAIGNS_RETRY_DELAYS_SECONDS],
            'timezone': str(settings.NIGHTOWL_PRINTER_CAMPAIGNS_TIMEZONE),
        }
        ZoneInfo(values['timezone'])
    except (AttributeError, TypeError, ValueError, ZoneInfoNotFoundError):
        raise ImproperlyConfigured('Invalid printer campaign limits.') from None
    if (not 1 <= values['global_concurrency'] <= 25
            or not 1 <= values['verification_concurrency'] <= 25
            or not 1 <= values['default_concurrency'] <= values['global_concurrency']
            or not 1 <= values['admission_per_round'] <= 25
            or not 1 <= values['offline_days'] <= 30
            or not 0 <= values['max_retries'] <= 3
            or len(values['retry_delays_seconds']) < values['max_retries']
            or any(delay < 60 or delay > 86400 for delay in values['retry_delays_seconds'][:values['max_retries']])):
        raise ImproperlyConfigured('Printer campaign limits are outside their supported bounds.')
    return values


def printer_campaigns_enabled():
    return bool(getattr(settings, 'NIGHTOWL_PRINTER_CAMPAIGNS_ENABLED', False))


def printer_campaign_dispatch_enabled():
    return bool(printer_campaigns_enabled()
        and getattr(settings, 'NIGHTOWL_PRINTER_CAMPAIGNS_DISPATCH_ENABLED', False)
        and not getattr(settings, 'NIGHTOWL_PRINTER_CAMPAIGNS_DRY_RUN', True)
        and getattr(settings, 'NIGHTOWL_PRINTER_OPERATIONS_ENABLED', False)
        and getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED', False))


def printer_policy_campaigns_enabled():
    return bool(getattr(settings, 'NIGHTOWL_PRINTER_POLICY_CAMPAIGNS_ENABLED', False)
        and printer_campaigns_enabled())


@transaction.atomic
def sync_policy_printer_campaign(occurrence, revision, actor, *, target_state, reason='', now=None):
    """Bind one policy occurrence to the shared 08D campaign machinery.

    This creates no AgentJob. The existing printer campaign processor remains
    the sole path that materializes and dispatches printer operations.
    """
    from .models import AutomationOccurrence
    now = now or timezone.now()
    if not printer_policy_campaigns_enabled():
        raise PrinterCampaignError('printer_policy_campaigns_disabled', 503)
    if not actor or not _actor_can_campaign(actor):
        raise PermissionDenied('printer_policy_campaign_operator_authorization_revoked')
    from .models import IntelligentExecutionPolicyRevision
    revision = IntelligentExecutionPolicyRevision.objects.select_for_update().select_related(
        'policy__automation_definition').get(pk=revision.pk)
    parameters = revision.parameters if isinstance(revision.parameters, dict) else {}
    profile_id, profile_revision = parameters.get('profile_id'), parameters.get('profile_revision')
    operation = parameters.get('operation')
    if operation not in MUTATING_OPERATIONS:
        raise PrinterCampaignError('printer_policy_operation_invalid')
    profile_snapshot = _profile_snapshot(profile_id, profile_revision)
    limits = printer_campaign_limits()
    window_start = occurrence.scheduled_for
    deterministic_request = uuid.uuid5(revision.pk, 'printer-policy-window:' + window_start.isoformat())
    campaign = PrinterOperationCampaign.objects.select_for_update().filter(
        source_policy_revision=revision, source_window_start=window_start).first()
    if campaign is None:
        # All occurrences for a scheduled window are materialized atomically.
        # Resolve the cohort once and freeze both its endpoint and optional AD
        # identity proofs into the campaign; later occurrences can only bind to
        # an existing target and can never expand this selection.
        window_occurrences = AutomationOccurrence.objects.filter(definition_id=revision.policy.automation_definition_id,
            revision=revision.revision, scheduled_for=window_start).only('endpoint_id', 'snapshot')
        try:
            from .execution_policies import resolve_policy_target_scope
            resolved_scope = resolve_policy_target_scope(revision, occurrences=window_occurrences)
        except ValueError:
            raise PrinterCampaignError('printer_policy_scope_invalid') from None
        endpoint_ids = [item['id'] for item in resolved_scope['targets']]
        source_snapshot = {'policy_id': str(revision.policy_id), 'policy_revision_id': str(revision.pk),
            'revision': revision.revision, 'snapshot_sha256': revision.snapshot_sha256,
            'window_start': window_start.isoformat(), 'occurrence_expires_at': occurrence.expires_at.isoformat(),
            'conditions': revision.conditions, 'scope_sha256': resolved_scope['cohort_sha256'],
            'resolved_scope_source': resolved_scope['source'],
            'resolved_scope_snapshot_id': resolved_scope.get('snapshot_id')}
        request_hash = hashlib.sha256(json.dumps({'request_id': str(deterministic_request),
            'source': source_snapshot, 'profile': profile_snapshot, 'operation': operation},
            sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        preview = preview_printer_campaign(actor, profile_id=profile_id, revision=profile_revision,
            operation=operation, endpoint_ids=endpoint_ids, scheduled_at='immediate',
            timezone_name=revision.timezone_name,
            concurrency_limit=min(revision.concurrency_limit, limits['global_concurrency']), now=now)
        if preview['profile'] != profile_snapshot:
            raise PrinterCampaignError('printer_policy_profile_snapshot_changed', 409)
        selection_hash = hashlib.sha256(json.dumps(sorted(preview['targets'],
            key=lambda item: item['endpoint_uuid']), sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        from .models import IntelligentExecutionPolicy, PrinterProfile, PrinterProfileRevision
        policy = IntelligentExecutionPolicy.objects.select_related('automation_definition').get(pk=revision.policy_id)
        profile_row = PrinterProfile.objects.select_for_update().filter(pk=profile_id).first()
        revision_row = PrinterProfileRevision.objects.select_for_update().filter(
            profile_id=profile_id, revision=profile_revision).first()
        if not profile_row or not revision_row or _profile_snapshot(profile_id, profile_revision) != profile_snapshot:
            raise PrinterCampaignError('printer_policy_profile_snapshot_changed', 409)
        campaign = PrinterOperationCampaign.objects.create(request_id=deterministic_request,
            request_sha256=request_hash, state=PrinterOperationCampaign.STATE_RUNNING,
            profile=profile_row, profile_revision=revision_row,
            profile_snapshot=profile_snapshot, operation=operation,
            operator=actor, operator_snapshot={'id': str(actor.pk), 'username': actor.get_username()},
            authorization='agents.execute_policy + agents.execute_printeroperationcampaign',
            target_selection_sha256=selection_hash, preflight_summary=preview['summary'],
            scheduled_at=now, offline_deadline_at=min(now + timedelta(days=limits['offline_days']), occurrence.expires_at),
            timezone_name=revision.timezone_name,
            concurrency_limit=min(revision.concurrency_limit, limits['global_concurrency']),
            admission_limit=limits['admission_per_round'], max_additional_retries=limits['max_retries'],
            retry_delays_seconds=limits['retry_delays_seconds'], source_policy_revision=revision,
            source_window_start=window_start, source_policy_snapshot=source_snapshot)
        resolved_by_id = {item['id']: item for item in resolved_scope['targets']}
        endpoint_map = {str(row.pk): row for row in AgentMachine.objects.filter(
            pk__in=[item['endpoint_uuid'] for item in preview['targets']])}
        target_rows = []
        for item in preview['targets']:
            endpoint = endpoint_map.get(item['endpoint_uuid'])
            initial = item['state']
            if initial == PrinterOperationCampaignTarget.STATE_READY:
                initial = PrinterOperationCampaignTarget.STATE_WAITING_CONDITION
            frozen_scope_identity = resolved_by_id.get(item['endpoint_uuid'], {})
            identity_snapshot = {'endpoint_uuid': item['endpoint_uuid'],
                'machine_id': item['machine_id'], 'hostname': item['hostname'],
                'domain': frozen_scope_identity.get('domain', ''),
                'agent_version': item['agent_version']}
            if frozen_scope_identity.get('ad_identity') is not None:
                identity_snapshot['ad_identity'] = frozen_scope_identity['ad_identity']
            target_rows.append(PrinterOperationCampaignTarget(campaign=campaign, endpoint=endpoint,
                endpoint_uuid_snapshot=item['endpoint_uuid'], machine_id_snapshot=item['machine_id'],
                hostname_snapshot=item['hostname'], identity_snapshot=identity_snapshot,
                eligibility_snapshot={'policy_revision': revision.revision,
                    'policy_snapshot_sha256': revision.snapshot_sha256,
                    'state_at_campaign_creation': item['state'], 'reason_code': item['reason_code'],
                    'profile_configuration_sha256': profile_snapshot['configuration_sha256']},
                state=initial, reason_code=item['reason_code'],
                reason_message=item['reason_code'].replace('_', ' ')[:300]))
        PrinterOperationCampaignTarget.objects.bulk_create(target_rows, batch_size=250)
        _audit(campaign, actor.get_username(), 'created_by_policy',
            'Campanha originada por ocorrência aprovada de política.',
            {'policy_id': str(revision.policy_id), 'policy_revision': revision.revision,
             'occurrence_id': str(occurrence.pk), 'window_start': window_start.isoformat(),
             'definition_id': str(policy.automation_definition_id)})
    target = PrinterOperationCampaignTarget.objects.select_for_update().filter(
        campaign=campaign, endpoint_uuid_snapshot=occurrence.endpoint_id).first()
    if target is None:
        raise PrinterCampaignError('printer_policy_target_outside_frozen_scope', 409)
    if target.automation_occurrence_id not in (None, occurrence.pk):
        raise PrinterCampaignError('printer_policy_occurrence_conflict', 409)
    if target.machine_id_snapshot != ((occurrence.snapshot or {}).get('target') or {}).get('machine_id'):
        raise PrinterCampaignError('printer_policy_target_identity_changed', 409)
    target.automation_occurrence = occurrence
    if target_state:
        target.state, target.reason_code = target_state, reason
        target.reason_message = reason.replace('_', ' ')[:300]
        target.finished_at = now if target_state in {PrinterOperationCampaignTarget.STATE_EXCLUDED,
            PrinterOperationCampaignTarget.STATE_BLOCKED, PrinterOperationCampaignTarget.STATE_EXPIRED} else None
    target.save(update_fields=['automation_occurrence', 'state', 'reason_code', 'reason_message',
        'finished_at', 'updated_at'])
    snapshot = occurrence.snapshot if isinstance(occurrence.snapshot, dict) else {}
    snapshot['printer_campaign'] = {'campaign_id': str(campaign.pk), 'target_id': str(target.pk),
        'source_policy_revision_id': str(revision.pk), 'window_start': window_start.isoformat()}
    occurrence.snapshot = snapshot
    if target_state == PrinterOperationCampaignTarget.STATE_READY:
        occurrence.status, occurrence.reason = 'campaign_enqueued', ''
    occurrence.save(update_fields=['status', 'reason', 'snapshot'])
    return campaign, target


def lock_printer_scheduler_state():
    PrinterOperationCampaignSchedulerState.objects.get_or_create(key='fleet')
    return PrinterOperationCampaignSchedulerState.objects.select_for_update().get(key='fleet')


def _lock_request(request_uuid):
    if connection.vendor != 'postgresql':
        return
    key = request_uuid.int & ((1 << 64) - 1)
    if key >= (1 << 63):
        key -= 1 << 64
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_advisory_xact_lock(%s)', [key])


def _actor_can_campaign(actor, *, read=False):
    if read:
        return bool(actor and actor.is_active and is_nightowl_technical_user(actor)
            and actor.has_perm('agents.view_printerprofile')
            and actor.has_perm('agents.view_agentmachine') and actor.has_perm('agents.view_agentjob'))
    return bool(actor and actor.is_active and is_nightowl_technical_user(actor)
        and (actor.is_superuser or actor.has_perm('agents.execute_printeroperationcampaign'))
        and actor.has_perm('agents.add_agentjob') and actor.has_perm('agents.change_agentmachine')
        and actor.has_perm('agents.view_printerprofile'))


def _uuid(value, code):
    try:
        parsed = uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        raise PrinterCampaignError(code) from None
    if str(parsed) != str(value).lower():
        raise PrinterCampaignError(code)
    return parsed


def _endpoint_ids(values):
    if not isinstance(values, (list, tuple)) or not values or len(values) > MAX_TARGETS:
        raise PrinterCampaignError('printer_campaign_endpoint_selection_invalid')
    ids = [_uuid(value, 'printer_campaign_endpoint_identity_invalid') for value in values]
    if len(set(ids)) != len(ids):
        raise PrinterCampaignError('printer_campaign_duplicate_endpoint')
    return ids


def _schedule(value, zone_name, *, now=None):
    now = now or timezone.now()
    try:
        zone = ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, TypeError):
        raise PrinterCampaignError('printer_campaign_timezone_invalid') from None
    if value in (None, '', 'immediate'):
        return now, zone_name
    from django.utils.dateparse import parse_datetime
    parsed = parse_datetime(str(value))
    if parsed is None:
        raise PrinterCampaignError('printer_campaign_schedule_invalid')
    if timezone.is_naive(parsed):
        first, second = parsed.replace(tzinfo=zone, fold=0), parsed.replace(tzinfo=zone, fold=1)
        if (first.astimezone(dt_timezone.utc).astimezone(zone).replace(tzinfo=None) != parsed
                or second.astimezone(dt_timezone.utc).astimezone(zone).replace(tzinfo=None) != parsed
                or first.utcoffset() != second.utcoffset()):
            raise PrinterCampaignError('printer_campaign_schedule_ambiguous_or_nonexistent')
        parsed = first
    return parsed.astimezone(dt_timezone.utc), zone_name


def _profile_snapshot(profile_id, revision):
    try:
        return _snapshot(profile_id, revision)
    except (TypeError, ValueError) as exc:
        raise PrinterCampaignError(str(exc), 409) from None


def _profile_is_current(campaign):
    try:
        return _profile_snapshot(campaign.profile_id, campaign.profile_revision.revision) == campaign.profile_snapshot
    except (PrinterCampaignError, AttributeError):
        return False


def _static_endpoint_gate(endpoint, *, allowed_ids=None, duplicate_identity=False):
    if not getattr(settings, 'NIGHTOWL_PRINTER_OPERATIONS_ENABLED', False):
        return False, 'printer_operations_disabled'
    if allowed_ids is None:
        try:
            allowed_ids = {str(uuid.UUID(str(item))) for item in
                           getattr(settings, 'NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS', ())}
        except (ValueError, TypeError, AttributeError):
            return False, 'printer_operations_configuration_invalid'
    if not allowed_ids or str(endpoint.pk) not in allowed_ids:
        return False, 'printer_endpoint_not_allowed'
    if not getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED', False):
        return False, 'operational_actions_disabled'
    if not endpoint.machine_id or duplicate_identity:
        return False, 'printer_identity_ambiguous'
    if not endpoint.is_active or endpoint.has_terminal_lifecycle:
        return False, 'printer_endpoint_inactive'
    return True, ''


def _preflight_conflict_ids(endpoint_ids):
    ids = set(endpoint_ids)
    conflict = set(AgentJob.objects.filter(endpoint_id__in=ids, status__in=ACTIVE_JOB_STATES)
                   .values_list('endpoint_id', flat=True))
    printer_jobs = AgentJob.objects.filter(endpoint_id__in=ids, job_type=AgentJob.TYPE_OPERATIONAL_ACTION,
        payload__action_id='printer_profile_operation')
    for job in printer_jobs.only('pk', 'endpoint_id', 'status', 'dispatched_at', 'started_at', 'result'):
        if job.status in {'timed_out', 'interrupted', 'expired', 'failed', 'cancelled'} and (job.dispatched_at or job.started_at):
            if not _valid_result(job, job.result):
                conflict.add(job.endpoint_id)
    return conflict


def _endpoint_preflight(actor, endpoint, *, conflicts, duplicates, capabilities, allowed_ids, now):
    if endpoint is None:
        return {'state': PrinterOperationCampaignTarget.STATE_EXCLUDED, 'reason': 'endpoint_not_found',
                'identity': {'machine_id': '', 'hostname': ''}}
    static_ok, reason = _static_endpoint_gate(endpoint, allowed_ids=allowed_ids,
        duplicate_identity=str(endpoint.machine_id or '').casefold() in duplicates)
    identity = {'endpoint_uuid': str(endpoint.pk), 'machine_id': endpoint.machine_id or '',
                'hostname': endpoint.hostname or '', 'agent_version': endpoint.agent_version or ''}
    if not static_ok:
        return {'state': PrinterOperationCampaignTarget.STATE_BLOCKED, 'reason': reason, 'identity': identity}
    if endpoint.status != AgentMachine.STATUS_ONLINE or not endpoint.last_seen_at or endpoint.last_seen_at < now - timedelta(minutes=15):
        return {'state': PrinterOperationCampaignTarget.STATE_WAITING_ONLINE, 'reason': 'endpoint_offline', 'identity': identity}
    capability_state = capabilities.get(endpoint.pk, {})
    if not capability_state.get('action'):
        return {'state': PrinterOperationCampaignTarget.STATE_BLOCKED,
                'reason': 'printer_operation_capability_unconfirmed', 'identity': identity}
    if not capability_state.get('jobs_v2'):
        return {'state': PrinterOperationCampaignTarget.STATE_BLOCKED,
                'reason': 'printer_operation_jobs_v2_unconfirmed', 'identity': identity}
    if endpoint.pk in conflicts:
        return {'state': PrinterOperationCampaignTarget.STATE_WAITING_CONFLICT,
                'reason': 'endpoint_job_or_printer_reconciliation_conflict', 'identity': identity}
    from .operational_actions import authorize_scope
    try:
        authorize_scope(actor, endpoint, 'printer_profile_operation', {'operation': 'campaign'})
    except (PermissionError, ValueError):
        return {'state': PrinterOperationCampaignTarget.STATE_BLOCKED,
                'reason': 'action_scope_forbidden', 'identity': identity}
    return {'state': PrinterOperationCampaignTarget.STATE_READY, 'reason': '', 'identity': identity}


def _bulk_identity_and_capability(endpoint_map, now):
    endpoint_ids = list(endpoint_map)
    machine_ids = [str(item.machine_id) for item in endpoint_map.values() if item.machine_id]
    duplicates = set(AgentMachine.objects.annotate(_normalized=Lower('machine_id'))
        .values('_normalized').annotate(_count=Count('pk')).filter(_count__gt=1)
        .values_list('_normalized', flat=True))
    from .models import InventorySnapshot
    heartbeat_rows = (InventorySnapshot.objects.filter(machine_id__in=endpoint_ids,
        raw_payload__snapshot_source='heartbeat', received_at__gte=now - timedelta(minutes=15))
        .annotate(_row=Window(RowNumber(), partition_by=[F('machine_id')],
            order_by=[F('received_at').desc(), F('created_at').desc(), F('pk').desc()]))
        .filter(_row=1).only('machine_id', 'raw_payload', 'received_at', 'created_at'))
    capabilities = {}
    for snapshot in heartbeat_rows:
        endpoint = endpoint_map.get(snapshot.machine_id)
        if not endpoint or endpoint.has_terminal_lifecycle:
            continue
        raw = snapshot.raw_payload if isinstance(snapshot.raw_payload, dict) else {}
        agent = raw.get('agent') if isinstance(raw.get('agent'), dict) else {}
        reported = agent.get('capabilities') if isinstance(agent.get('capabilities'), list) else []
        identity_current = (raw.get('machine_id') == endpoint.machine_id
            and raw.get('agent_version') == endpoint.agent_version)
        capabilities[endpoint.pk] = {'action': bool(identity_current and
            'operational_action:printer_profile_operation:2' in reported),
            'jobs_v2': bool(identity_current and ('jobs_protocol_v2' in reported or 'job_protocol_v2' in reported))}
    return {value.casefold() for value in duplicates if value}, capabilities


@transaction.atomic
def preview_printer_campaign(actor, *, profile_id, revision, operation, endpoint_ids,
                             scheduled_at=None, timezone_name=None, concurrency_limit=None, now=None):
    if not printer_campaigns_enabled():
        raise PrinterCampaignError('printer_campaigns_disabled', 503)
    if not _actor_can_campaign(actor):
        raise PermissionDenied('agents.execute_printeroperationcampaign')
    if operation not in MUTATING_OPERATIONS:
        raise PrinterCampaignError('printer_campaign_operation_invalid')
    limits = printer_campaign_limits()
    now = now or timezone.now()
    ids = _endpoint_ids(endpoint_ids)
    profile = _profile_snapshot(profile_id, revision)
    zone = timezone_name or limits['timezone']
    scheduled, zone = _schedule(scheduled_at, zone, now=now)
    try:
        concurrency = int(concurrency_limit if concurrency_limit is not None else limits['default_concurrency'])
    except (TypeError, ValueError):
        raise PrinterCampaignError('printer_campaign_concurrency_invalid') from None
    if not 1 <= concurrency <= limits['global_concurrency']:
        raise PrinterCampaignError('printer_campaign_concurrency_invalid')
    endpoint_map = {row.pk: row for row in AgentMachine.objects.filter(pk__in=ids).order_by('pk')}
    duplicates, capabilities = _bulk_identity_and_capability(endpoint_map, now)
    try:
        allowed_ids = {str(uuid.UUID(str(item))) for item in
                       getattr(settings, 'NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS', ())}
    except (ValueError, TypeError, AttributeError):
        allowed_ids = set()
    conflicts = _preflight_conflict_ids(endpoint_map)
    targets = []
    for endpoint_id in ids:
        result = _endpoint_preflight(actor, endpoint_map.get(endpoint_id), conflicts=conflicts,
            duplicates=duplicates, capabilities=capabilities, allowed_ids=allowed_ids, now=now)
        ident = result['identity']
        targets.append({'endpoint_uuid': str(endpoint_id), 'machine_id': ident.get('machine_id', ''),
            'hostname': ident.get('hostname', ''), 'agent_version': ident.get('agent_version', ''),
            'state': result['state'], 'reason_code': result['reason'],
            'capability_checked': result['state'] == PrinterOperationCampaignTarget.STATE_READY})
    summary = {}
    for item in targets:
        summary[item['state']] = summary.get(item['state'], 0) + 1
    return {'profile': profile, 'operation': operation, 'scheduled_at': scheduled.isoformat(),
        'timezone': zone, 'concurrency_limit': concurrency,
        'admission_limit': min(limits['admission_per_round'], 25),
        'offline_deadline_at': (scheduled + timedelta(days=limits['offline_days'])).isoformat(),
        'targets': targets, 'summary': summary, 'dispatch_enabled': printer_campaign_dispatch_enabled(),
        'dry_run': bool(getattr(settings, 'NIGHTOWL_PRINTER_CAMPAIGNS_DRY_RUN', True))}


def preflight_snapshot_sha256(preview):
    body = {key: value for key, value in preview.items() if key not in {'scheduled_at', 'offline_deadline_at'}}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _audit(campaign, actor_name, action, reason='', metadata=None):
    AuditEvent.objects.create(event_type=f'printer.campaign.{action}', title='Campanha de impressão',
        description=reason, severity=(AuditEvent.SEVERITY_WARNING if action in {'cancel_requested', 'target_blocked'}
                                      else AuditEvent.SEVERITY_INFO),
        actor_type=AuditEvent.ACTOR_USER if actor_name != 'printer-campaign-scheduler' else AuditEvent.ACTOR_SCHEDULER,
        actor_name=actor_name, metadata={'campaign_id': str(campaign.pk), 'operation': campaign.operation,
            'profile_id': str(campaign.profile_id), 'revision': campaign.profile_revision.revision,
            **(metadata or {})})


def _audit_target(target, event, metadata=None):
    AuditEvent.objects.create(event_type=f'printer.campaign.target.{event}', title='Alvo de campanha de impressão',
        description=target.reason_code.replace('_', ' '),
        severity=AuditEvent.SEVERITY_WARNING if target.reason_code else AuditEvent.SEVERITY_INFO,
        actor_type=AuditEvent.ACTOR_SCHEDULER, actor_name='printer-campaign-scheduler', endpoint=target.endpoint,
        metadata={'campaign_id': str(target.campaign_id), 'target_id': str(target.pk),
            'endpoint_uuid': str(target.endpoint_uuid_snapshot), 'machine_id': target.machine_id_snapshot,
            'state': target.state, 'reason_code': target.reason_code, **(metadata or {})})


def _set_target(target, state, reason='', *, finish=False, now=None):
    now = now or timezone.now()
    changed = target.state != state or target.reason_code != reason
    target.state, target.reason_code = state, reason
    target.reason_message = reason.replace('_', ' ')[:300]
    target.updated_at = now
    if finish:
        target.finished_at = now
    elif state in PrinterOperationCampaignTarget.ACTIVE_STATES or state in {
            PrinterOperationCampaignTarget.STATE_PENDING_INSTALL, PrinterOperationCampaignTarget.STATE_PENDING_REMOVE}:
        target.finished_at = None
    target.save(update_fields=['state', 'reason_code', 'reason_message', 'updated_at', 'finished_at'])
    if changed:
        _audit_target(target, 'state_changed')


@transaction.atomic
def create_printer_campaign(actor, *, request_id, profile_id, revision, operation, endpoint_ids,
        scheduled_at=None, timezone_name=None, concurrency_limit=None, confirmation=False, reason='',
        expected_preflight_sha256=''):
    if not _actor_can_campaign(actor):
        raise PermissionDenied('agents.execute_printeroperationcampaign')
    if confirmation is not True:
        raise PrinterCampaignError('explicit_campaign_confirmation_required')
    reason = str(reason or '').strip()
    if not reason or len(reason) > 500:
        raise PrinterCampaignError('campaign_reason_required')
    request_uuid = _uuid(request_id, 'printer_campaign_request_id_invalid')
    _lock_request(request_uuid)
    lock_printer_scheduler_state()
    existing = PrinterOperationCampaign.objects.filter(request_id=request_uuid).first()
    ids = _endpoint_ids(endpoint_ids)
    limits = printer_campaign_limits()
    zone = timezone_name or limits['timezone']
    try:
        requested_concurrency = int(concurrency_limit if concurrency_limit is not None else limits['default_concurrency'])
        profile_uuid = str(uuid.UUID(str(profile_id)))
    except (TypeError, ValueError, AttributeError):
        raise PrinterCampaignError('printer_campaign_request_invalid') from None
    intent = {'operator_id': str(actor.pk), 'profile_id': profile_uuid, 'revision': revision,
        'operation': operation, 'endpoint_ids': sorted(str(item) for item in ids),
        'scheduled_at': ('immediate' if scheduled_at in (None, '', 'immediate') else str(scheduled_at)),
        'timezone': zone, 'concurrency_limit': requested_concurrency}
    request_sha256 = hashlib.sha256(json.dumps(intent, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    if existing:
        if existing.request_sha256 != request_sha256:
            raise PrinterCampaignError('printer_campaign_request_id_conflict', 409)
        return existing, False
    preview = preview_printer_campaign(actor, profile_id=profile_id, revision=revision, operation=operation,
        endpoint_ids=ids, scheduled_at=scheduled_at, timezone_name=timezone_name,
        concurrency_limit=concurrency_limit)
    digest = preflight_snapshot_sha256(preview)
    if expected_preflight_sha256 and (len(expected_preflight_sha256) != 64 or digest != expected_preflight_sha256):
        raise PrinterCampaignError('printer_campaign_preflight_changed', 409)
    if not any(item['state'] in PREFLIGHTABLE_STATES for item in preview['targets']):
        raise PrinterCampaignError('printer_campaign_has_no_actionable_targets', 409)
    profile_uuid = uuid.UUID(preview['profile']['profile_id'])
    from .models import PrinterProfile, PrinterProfileRevision
    profile_obj = PrinterProfile.objects.select_for_update().filter(pk=profile_uuid).first()
    revision_obj = PrinterProfileRevision.objects.select_for_update().filter(
        profile_id=profile_uuid, revision=revision).first()
    if not profile_obj or not revision_obj or _profile_snapshot(profile_uuid, revision) != preview['profile']:
        raise PrinterCampaignError('printer_profile_changed_during_confirmation', 409)
    scheduled = datetime.fromisoformat(preview['scheduled_at']).astimezone(dt_timezone.utc)
    deadline = datetime.fromisoformat(preview['offline_deadline_at']).astimezone(dt_timezone.utc)
    selection_hash = hashlib.sha256(json.dumps(sorted(preview['targets'], key=lambda item: item['endpoint_uuid']),
        sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    campaign = PrinterOperationCampaign.objects.create(request_id=request_uuid, request_sha256=request_sha256,
        state=PrinterOperationCampaign.STATE_SCHEDULED if scheduled > timezone.now() else PrinterOperationCampaign.STATE_RUNNING,
        profile=profile_obj, profile_revision=revision_obj, profile_snapshot=preview['profile'], operation=operation,
        operator=actor, operator_snapshot={'id': str(actor.pk), 'username': actor.get_username()},
        target_selection_sha256=selection_hash, preflight_summary=preview['summary'], scheduled_at=scheduled,
        offline_deadline_at=deadline, timezone_name=preview['timezone'], concurrency_limit=preview['concurrency_limit'],
        admission_limit=preview['admission_limit'], max_additional_retries=limits['max_retries'],
        retry_delays_seconds=limits['retry_delays_seconds'])
    for item in preview['targets']:
        endpoint = AgentMachine.objects.filter(pk=item['endpoint_uuid']).first()
        state = item['state']
        PrinterOperationCampaignTarget.objects.create(campaign=campaign, endpoint=endpoint,
            endpoint_uuid_snapshot=item['endpoint_uuid'], machine_id_snapshot=item['machine_id'],
            hostname_snapshot=item['hostname'], identity_snapshot={'endpoint_uuid': item['endpoint_uuid'],
                'machine_id': item['machine_id'], 'hostname': item['hostname'], 'agent_version': item['agent_version']},
            eligibility_snapshot={'state_at_confirmation': state, 'reason_code': item['reason_code'],
                'profile_snapshot_sha256': preview['profile']['configuration_sha256'],
                'capability_checked': item['capability_checked']},
            state=state, reason_code=item['reason_code'], reason_message=item['reason_code'].replace('_', ' ')[:300],
            finished_at=timezone.now() if state in {PrinterOperationCampaignTarget.STATE_EXCLUDED,
                PrinterOperationCampaignTarget.STATE_BLOCKED} else None)
    _audit(campaign, actor.get_username(), 'created', reason, {'request_id': str(request_uuid),
        'target_count': len(preview['targets']), 'summary': preview['summary'], 'selection_sha256': selection_hash})
    return campaign, True


def _target_identity_current(target, endpoint):
    if (endpoint is None or endpoint.pk != target.endpoint_uuid_snapshot or not endpoint.machine_id
            or endpoint.machine_id != target.machine_id_snapshot or not endpoint.is_active or endpoint.has_terminal_lifecycle):
        return False
    return not AgentMachine.objects.filter(machine_id__iexact=endpoint.machine_id).exclude(pk=endpoint.pk).exists()


def _campaign_authorized(campaign, target, endpoint):
    actor = campaign.operator
    if not _actor_can_campaign(actor) or campaign.operator_snapshot.get('username') != actor.get_username():
        return False
    if not _target_identity_current(target, endpoint) or not _profile_is_current(campaign):
        return False
    # Authorization and connectivity are separate: offline campaign targets must
    # stay pending without consuming slots, not become permanently blocked.
    static_ok, _ = _static_endpoint_gate(endpoint)
    if not static_ok:
        return False
    is_online = (endpoint.status == AgentMachine.STATUS_ONLINE and endpoint.last_seen_at
                 and endpoint.last_seen_at >= timezone.now() - timedelta(minutes=15))
    if not is_online:
        # Capability freshness is rechecked when the endpoint returns. Offline
        # targets remain queued by policy and never materialize or hold a slot.
        try:
            from .operational_actions import authorize_scope
            job = target.current_job
            action_operation = ((job.payload.get('parameters') or {}).get('operation')
                                if job and isinstance(job.payload, dict) else campaign.operation)
            authorize_scope(actor, endpoint, 'printer_profile_operation', {'operation': action_operation})
        except (PermissionError, ValueError):
            return False
        return True
    from .internal_jobs import internal_capability
    from .printer_operations import ACTION_ID, ACTION_VERSION
    if not internal_capability(endpoint, f'operational_action:{ACTION_ID}:{ACTION_VERSION}'):
        return False
    if not (internal_capability(endpoint, 'jobs_protocol_v2')
            or internal_capability(endpoint, 'job_protocol_v2')):
        return False
    try:
        from .operational_actions import authorize_scope
        job = target.current_job
        action_operation = ((job.payload.get('parameters') or {}).get('operation')
                            if job and isinstance(job.payload, dict) else campaign.operation)
        authorize_scope(actor, endpoint, 'printer_profile_operation', {'operation': action_operation})
    except (PermissionError, ValueError):
        return False
    return True


def _campaign_verification_authorized(campaign, target, endpoint):
    """Authorize a read-only historical verification without mutation grants."""
    if not _target_identity_current(target, endpoint) or not _profile_is_current(campaign):
        return False
    allowed, _reason = _static_endpoint_gate(endpoint)
    if not allowed or endpoint.status != AgentMachine.STATUS_ONLINE:
        return False
    if not endpoint.last_seen_at or endpoint.last_seen_at < timezone.now() - timedelta(minutes=15):
        return False
    from .internal_jobs import internal_capability
    from .printer_operations import ACTION_ID, ACTION_VERSION
    return bool(internal_capability(endpoint, f'operational_action:{ACTION_ID}:{ACTION_VERSION}')
        and (internal_capability(endpoint, 'jobs_protocol_v2')
            or internal_capability(endpoint, 'job_protocol_v2')))


def _policy_campaign_gate(campaign, target, endpoint, now=None):
    """Revalidate a policy occurrence without trusting its prior eligibility."""
    revision = campaign.source_policy_revision
    if not revision:
        return 'ready', ''
    from .models import IntelligentExecutionPolicyRevision
    from .automation import endpoint_identity
    from .execution_policies import (_policy_action_reason, evaluate_conditions,
        record_occurrence_evaluation)
    from .native_actions import get_action
    now = now or timezone.now()
    policy = revision.policy
    definition = policy.automation_definition
    occurrence = target.automation_occurrence
    if not printer_policy_campaigns_enabled():
        return 'blocked', 'printer_policy_campaigns_disabled'
    if definition.state == 'paused':
        return 'paused', 'execution_policy_paused'
    if definition.state == 'cancelled':
        return 'blocked', 'execution_policy_cancelled'
    if definition.state not in {'active', 'finished'}:
        return 'blocked', 'execution_policy_not_active'
    latest = IntelligentExecutionPolicyRevision.objects.filter(policy=policy).order_by('-revision').first()
    if (latest is None or latest.pk != revision.pk or latest.snapshot_sha256 != campaign.source_policy_snapshot.get(
            'snapshot_sha256') or definition.owner_id != campaign.operator_id
            or not occurrence or occurrence.definition_id != definition.pk
            or occurrence.revision != revision.revision or occurrence.endpoint_id != target.endpoint_uuid_snapshot):
        return 'blocked', 'execution_policy_revision_identity_or_window_changed'
    if occurrence.expires_at <= now:
        return 'expired', 'original_occurrence_window_expired'
    source = campaign.source_policy_snapshot if isinstance(campaign.source_policy_snapshot, dict) else {}
    expected_window = source.get('window_start')
    if (occurrence.scheduled_for != campaign.source_window_start
            or not expected_window or occurrence.scheduled_for.isoformat() != expected_window):
        return 'blocked', 'execution_policy_occurrence_window_changed'
    try:
        frozen_identity = target.identity_snapshot if isinstance(target.identity_snapshot, dict) else {}
        if frozen_identity.get('endpoint_uuid') != str(endpoint.pk):
            return 'blocked', 'execution_policy_scope_changed'
        expected_identity = {'id': frozen_identity.get('endpoint_uuid'),
            'machine_id': frozen_identity.get('machine_id'),
            'hostname': frozen_identity.get('hostname'),
            'domain': frozen_identity.get('domain', '')}
        endpoint_identity(endpoint, expected_identity)
        occurrence_snapshot = occurrence.snapshot if isinstance(occurrence.snapshot, dict) else {}
        occurrence_ad = occurrence_snapshot.get('ad_scope_identity')
        frozen_ad = frozen_identity.get('ad_identity')
        if occurrence_ad != frozen_ad:
            return 'blocked', 'execution_policy_ad_identity_changed'
        frozen_scope_snapshot_id = source.get('resolved_scope_snapshot_id')
        if (frozen_scope_snapshot_id is not None
                and occurrence_snapshot.get('ad_scope_snapshot_id') != frozen_scope_snapshot_id):
            return 'blocked', 'execution_policy_ad_scope_snapshot_changed'
        if revision.scope_spec:
            from .ad_policy_scopes import endpoint_scope_authorized
            if not endpoint_scope_authorized(revision, endpoint, occurrence_ad, now):
                return 'blocked', 'execution_policy_ad_identity_changed'
    except ValueError:
        return 'blocked', 'endpoint_identity_changed'
    from .restart_management import has_active_restart
    if has_active_restart(endpoint):
        return 'waiting_conflict', 'restart_operation_conflict'
    actor = campaign.operator
    action = get_action(revision.action_id, revision.action_version)
    if (not actor.is_active or not actor.has_perm('agents.execute_policy') or action is None
            or _policy_action_reason(actor, endpoint, action)):
        return 'blocked', 'execution_policy_authorization_changed'
    if (str(campaign.profile_id) != str(revision.parameters.get('profile_id', ''))
            or campaign.profile_revision.revision != revision.parameters.get('profile_revision')
            or campaign.operation != revision.parameters.get('operation') or not _profile_is_current(campaign)):
        return 'blocked', 'printer_profile_authorization_changed'
    if not occurrence.expires_at > now:
        return 'expired', 'original_occurrence_window_expired'
    if endpoint.status != AgentMachine.STATUS_ONLINE or not endpoint.last_seen_at \
            or endpoint.last_seen_at < now - timedelta(minutes=15):
        return 'waiting_online', 'endpoint_offline'
    evaluation = evaluate_conditions(endpoint, revision.conditions, now)
    if evaluation['state'] != 'met':
        decision = ('waiting_condition' if revision.condition_handling == 'wait' else 'excluded')
        status = 'waiting_condition' if decision == 'waiting_condition' else 'skipped'
        reason = 'condition_' + evaluation['state']
        occurrence.status, occurrence.reason = status, reason
        record_occurrence_evaluation(occurrence, revision, evaluation, status, reason, actor)
        occurrence.save(update_fields=['status', 'reason', 'snapshot'])
        return decision, reason
    occurrence.status, occurrence.reason = 'campaign_enqueued', ''
    record_occurrence_evaluation(occurrence, revision, evaluation, 'eligible', '', actor)
    satisfaction = _recent_policy_satisfaction(campaign, target, endpoint, now)
    if satisfaction:
        snapshot = occurrence.snapshot if isinstance(occurrence.snapshot, dict) else {}
        snapshot['printer_satisfaction_reused'] = satisfaction
        occurrence.snapshot = snapshot
        occurrence.status, occurrence.reason = 'campaign_satisfied', 'recent_verified_printer_state'
        occurrence.save(update_fields=['status', 'reason', 'snapshot'])
        target.last_result_snapshot = {'satisfied_by_prior_operation': satisfaction,
            'observed_at': satisfaction['observed_at']}
        target.save(update_fields=['last_result_snapshot', 'updated_at'])
        _audit_target(target, 'satisfied_from_recent_evidence', satisfaction)
        return 'satisfied', 'recent_verified_printer_state'
    occurrence.save(update_fields=['status', 'reason', 'snapshot'])
    return 'ready', ''


def _recent_policy_satisfaction(campaign, target, endpoint, now):
    """Reuse only a fresh, validated 08C result for the exact identity/profile.

    A pending logon, old result, changed endpoint identity, conflicting receipt,
    newer printer operation or newer printer inventory never satisfies policy.
    Shared UNC results remain pending-logon and are rejected by the state check.
    """
    if campaign.operation == 'repair':
        return None
    expected_states = ({'removed', 'not_present'} if campaign.operation == 'remove' else {'verified'})
    prior_operations = ({'remove'} if campaign.operation == 'remove' else {'install', 'update', 'repair'})
    candidates = (PrinterOperationCampaignTarget.objects.filter(
        endpoint_uuid_snapshot=target.endpoint_uuid_snapshot,
        machine_id_snapshot=target.machine_id_snapshot,
        campaign__profile_id=campaign.profile_id,
        campaign__profile_revision_id=campaign.profile_revision_id,
        campaign__operation__in=prior_operations,
        state=PrinterOperationCampaignTarget.STATE_SUCCEEDED)
        .exclude(pk=target.pk).order_by('-updated_at'))
    from django.utils.dateparse import parse_datetime
    from .models import AgentJobResultReceipt, InventorySnapshot
    for previous in candidates[:10]:
        snapshot = previous.last_result_snapshot if isinstance(previous.last_result_snapshot, dict) else {}
        result = snapshot.get('result')
        job_id = snapshot.get('job_id')
        observed_at = parse_datetime(snapshot.get('observed_at', '')) if isinstance(snapshot.get('observed_at'), str) else None
        if (not observed_at or not timezone.is_aware(observed_at)
                or observed_at > now + timedelta(minutes=1)
                or now - observed_at > timedelta(minutes=15)
                or previous.endpoint_uuid_snapshot != endpoint.pk
                or previous.machine_id_snapshot != endpoint.machine_id
                or not isinstance(result, dict)):
            continue
        job = AgentJob.objects.filter(pk=job_id, endpoint=endpoint,
            job_type=AgentJob.TYPE_OPERATIONAL_ACTION, status=AgentJob.STATUS_COMPLETED,
            created_at__lte=observed_at).first()
        if (not job or not job.dispatched_at or not _valid_result(job, result)
                or job.result != result or AgentJobResultReceipt.objects.filter(job=job).filter(
                    Q(conflict_count__gt=0) | Q(last_conflict_at__isnull=False)).exists()):
            continue
        output = (result.get('output') if isinstance(result.get('output'), dict) else {})
        if (output.get('state') not in expected_states
                or output.get('profile_id') != str(campaign.profile_id)
                or output.get('revision') != campaign.profile_revision.revision
                or output.get('configuration_sha256') != campaign.profile_snapshot.get('configuration_sha256')):
            continue
        if AgentJob.objects.filter(endpoint=endpoint, job_type=AgentJob.TYPE_OPERATIONAL_ACTION,
                payload__action_id='printer_profile_operation', created_at__gt=job.created_at).exists():
            continue
        if InventorySnapshot.objects.filter(machine=endpoint,
                raw_payload__collections__printer_inventory__isnull=False,
                received_at__gt=observed_at).exists():
            continue
        return {'campaign_id': str(previous.campaign_id), 'target_id': str(previous.pk),
            'job_id': str(job.pk), 'observed_at': observed_at.isoformat(),
            'state': output['state'], 'profile_id': str(campaign.profile_id),
            'profile_revision': campaign.profile_revision.revision,
            'configuration_sha256': campaign.profile_snapshot['configuration_sha256']}
    return None


def _apply_policy_gate_to_target(target, gate_state, reason, now):
    occurrence = target.automation_occurrence
    if gate_state == 'paused':
        gate_state = PrinterOperationCampaignTarget.STATE_WAITING_CONDITION
    mapping = {'ready': PrinterOperationCampaignTarget.STATE_READY,
        'satisfied': PrinterOperationCampaignTarget.STATE_SUCCEEDED,
        'waiting_condition': PrinterOperationCampaignTarget.STATE_WAITING_CONDITION,
        'waiting_conflict': PrinterOperationCampaignTarget.STATE_WAITING_CONFLICT,
        'waiting_online': PrinterOperationCampaignTarget.STATE_WAITING_ONLINE,
        'excluded': PrinterOperationCampaignTarget.STATE_EXCLUDED,
        'expired': PrinterOperationCampaignTarget.STATE_EXPIRED,
        'blocked': PrinterOperationCampaignTarget.STATE_BLOCKED}
    target_state = mapping.get(gate_state, PrinterOperationCampaignTarget.STATE_BLOCKED)
    if occurrence:
        occurrence_states = {'ready': ('campaign_enqueued', ''),
            'satisfied': ('campaign_satisfied', reason or 'recent_verified_printer_state'),
            'waiting_condition': ('waiting_condition', reason or 'condition_pending'),
            'waiting_conflict': ('waiting_condition', reason or 'endpoint_conflict'),
            'waiting_online': ('waiting_online', reason or 'endpoint_offline'),
            'excluded': ('skipped', reason or 'condition_not_met'),
            'expired': ('expired', reason or 'original_occurrence_window_expired'),
            'blocked': ('blocked', reason or 'execution_policy_authorization_changed')}
        occurrence.status, occurrence.reason = occurrence_states.get(gate_state, ('blocked', reason))
        occurrence.save(update_fields=['status', 'reason'])
    _set_target(target, target_state, reason, finish=target_state in {
        PrinterOperationCampaignTarget.STATE_EXCLUDED, PrinterOperationCampaignTarget.STATE_EXPIRED,
        PrinterOperationCampaignTarget.STATE_BLOCKED}, now=now)


def _retry_proof_valid(attempt):
    proof = attempt.retry_proof if isinstance(attempt.retry_proof, dict) else {}
    try:
        prior_id = uuid.UUID(str(proof['prior_job_id']))
    except (KeyError, ValueError, TypeError):
        return False
    prior = AgentJob.objects.select_for_update().filter(pk=prior_id).first()
    expected_job_id = (attempt.job_uuid_snapshot if attempt.outcome == 'retry_scheduled'
        else attempt.target.attempts.filter(ordinal=attempt.ordinal-1).values_list('job_uuid_snapshot', flat=True).first())
    if (not prior or str(prior.pk) != str(expected_job_id or '')
            or prior.endpoint_id != attempt.target.endpoint_uuid_snapshot
            or prior.status != AgentJob.STATUS_EXPIRED or prior.dispatched_at or prior.started_at
            or prior.expires_at is None or prior.expires_at.isoformat() != proof.get('expires_at')):
        return False
    receipts = AgentJobResultReceipt.objects.select_for_update().filter(job=prior)
    return not receipts.exists() and proof.get('receipt_count') == 0


def printer_campaign_retry_dispatch_authorized(attempt, now=None):
    now = now or timezone.now()
    if attempt.ordinal <= 1:
        return True
    target = attempt.target
    previous = target.attempts.filter(ordinal=attempt.ordinal - 1).first()
    if previous and previous.outcome == 'retry_scheduled' and previous.retry_after:
        return previous.retry_after <= now and _retry_proof_valid(attempt)
    if (previous and _pre_dispatch_cancellation_is_transient(previous)
            and (attempt.result_snapshot or {}).get('rematerialization') is True):
        job = previous.job
        return bool(job and str(job.pk) == str(previous.job_uuid_snapshot)
            and job.status == AgentJob.STATUS_CANCELLED and not job.dispatched_at and not job.started_at
            and not previous.dispatched_at
            and not AgentJobResultReceipt.objects.filter(job=job).exists()
            and (attempt.result_snapshot or {}).get('previous_job_id') == str(job.pk))
    return False


def _pre_dispatch_cancellation_is_transient(attempt):
    if (not attempt or attempt.outcome != 'cancelled'
            or attempt.reason_code not in PRE_DISPATCH_REMATERIALIZATION_REASONS):
        return False
    job = attempt.job
    return bool(job and str(job.pk) == str(attempt.job_uuid_snapshot)
        and job.status == AgentJob.STATUS_CANCELLED and not job.dispatched_at and not job.started_at
        and not attempt.dispatched_at
        and not AgentJobResultReceipt.objects.filter(job=job).exists())


def validate_printer_campaign_job_for_dispatch(job, now=None):
    target = PrinterOperationCampaignTarget.objects.select_related('campaign', 'campaign__operator',
        'campaign__profile_revision', 'endpoint').filter(current_job=job).first()
    if target is None:
        return True  # Individually-created 08C job.
    campaign = target.campaign
    params = (job.payload.get('parameters') if isinstance(job.payload, dict) else {}) or {}
    read_only_verify = params.get('operation') == 'verify'
    if (campaign.state != PrinterOperationCampaign.STATE_RUNNING
            and not (read_only_verify and target.state in {PrinterOperationCampaignTarget.STATE_PENDING_INSTALL,
                PrinterOperationCampaignTarget.STATE_PENDING_REMOVE, PrinterOperationCampaignTarget.STATE_INCONCLUSIVE,
                PrinterOperationCampaignTarget.STATE_EXPIRED})):
        raise ValueError('printer_campaign_not_dispatchable')
    if not printer_campaign_dispatch_enabled():
        raise ValueError('printer_campaign_dispatch_disabled')
    if not (_campaign_verification_authorized(campaign, target, job.endpoint) if read_only_verify
            else _campaign_authorized(campaign, target, job.endpoint)):
        raise ValueError('printer_campaign_authorization_revoked')
    if campaign.source_policy_revision_id and not read_only_verify:
        gate, reason = _policy_campaign_gate(campaign, target, job.endpoint, now)
        if gate != 'ready':
            # The scheduler and pull share the same fleet lock. Close an
            # un-dispatched queued mutation and return the linked occurrence
            # to a non-dispatchable state; no retry budget is consumed.
            if job.status == AgentJob.STATUS_QUEUED and not job.dispatched_at and not job.started_at:
                job.status = AgentJob.STATUS_CANCELLED
                job.error_code = 'PRINTER_POLICY_' + (reason or gate).upper()[:64]
                job.finished_at = now or timezone.now()
                job.save(update_fields=['status', 'error_code', 'finished_at', 'updated_at'])
                attempt = PrinterOperationCampaignAttempt.objects.select_for_update().filter(job=job).first()
                if attempt:
                    attempt.outcome, attempt.reason_code, attempt.reconciled_at = 'cancelled', reason or gate, job.finished_at
                    attempt.save(update_fields=['outcome', 'reason_code', 'reconciled_at'])
                target.current_job = None
                target.save(update_fields=['current_job', 'updated_at'])
                _apply_policy_gate_to_target(target, gate, reason, job.finished_at)
            raise ValueError('printer_policy_dispatch_' + (reason or gate))
    attempt = PrinterOperationCampaignAttempt.objects.select_for_update().filter(job=job).first()
    if not attempt or (not read_only_verify and not printer_campaign_retry_dispatch_authorized(attempt, now)):
        raise ValueError('printer_campaign_retry_evidence_invalid')
    return True


def _campaign_job_conflict(endpoint, exclude_job):
    if endpoint.jobs.filter(status__in=ACTIVE_JOB_STATES).exclude(pk=exclude_job.pk).exists():
        return 'endpoint_job_conflict'
    try:
        assert_no_unreconciled_printer_operation(endpoint, exclude_job_id=exclude_job.pk)
    except ValueError:
        return 'printer_operation_reconciliation_required'
    return ''


def _mark_dispatched(target, attempt, job, now):
    if not attempt.dispatched_at and job.dispatched_at:
        attempt.dispatched_at = job.dispatched_at
        attempt.outcome = 'sent'
        attempt.save(update_fields=['dispatched_at', 'outcome'])
        target.dispatched_count += 1
        target.save(update_fields=['dispatched_count', 'updated_at'])


def _schedule_safe_retry(target, attempt, job, now):
    if (job.status != AgentJob.STATUS_EXPIRED or job.dispatched_at or job.started_at
            or not job.expires_at or now < job.expires_at or attempt.dispatched_at
            or AgentJobResultReceipt.objects.filter(job=job).exists()
            or target.retry_count >= target.campaign.max_additional_retries):
        return False
    delays = target.campaign.retry_delays_seconds or list(RETRY_BACKOFF)
    if target.retry_count >= len(delays):
        return False
    retry_at = now + timedelta(seconds=int(delays[target.retry_count]))
    proof = {'prior_job_id': str(job.pk), 'expires_at': job.expires_at.isoformat(), 'receipt_count': 0,
        'endpoint_uuid': str(target.endpoint_uuid_snapshot), 'machine_id': target.machine_id_snapshot,
        'campaign_id': str(target.campaign_id), 'attempt_id': str(attempt.pk)}
    attempt.outcome, attempt.reason_code, attempt.retry_after = 'retry_scheduled', 'job_expired_before_dispatch', retry_at
    attempt.retry_proof, attempt.reconciled_at = proof, now
    attempt.save(update_fields=['outcome', 'reason_code', 'retry_after', 'retry_proof', 'reconciled_at'])
    target.retry_count += 1
    target.next_retry_at = retry_at
    target.current_job = None
    target.save(update_fields=['retry_count', 'next_retry_at', 'current_job', 'updated_at'])
    _set_target(target, PrinterOperationCampaignTarget.STATE_RETRY_WAIT, 'job_expired_before_dispatch', now=now)
    _audit_target(target, 'retry_scheduled', {'attempt_id': str(attempt.pk), 'retry_at': retry_at.isoformat(),
        'proof': proof})
    return True


def _attempt_result_snapshot(attempt, snapshot, *, read_only_verify=False):
    result = dict(snapshot) if isinstance(snapshot, dict) else {}
    previous = attempt.result_snapshot if isinstance(attempt.result_snapshot, dict) else {}
    if read_only_verify:
        for key in ('verification_only', 'campaign_operation'):
            if key in previous:
                result[key] = previous[key]
    return result


def _reconcile_target(target, now):
    job = target.current_job
    if not job:
        return
    attempt = target.attempts.filter(job=job).first()
    if not attempt:
        _set_target(target, PrinterOperationCampaignTarget.STATE_INCONCLUSIVE, 'campaign_attempt_missing', finish=True, now=now)
        return
    job.refresh_from_db()
    payload = job.payload if isinstance(job.payload, dict) else {}
    parameters = payload.get('parameters') if isinstance(payload.get('parameters'), dict) else {}
    read_only_verify = parameters.get('operation') == 'verify'
    if job.status == AgentJob.STATUS_QUEUED and job.expires_at and job.expires_at <= now:
        job.status = AgentJob.STATUS_EXPIRED
        job.finished_at = now
        job.error_code = 'PRINTER_CAMPAIGN_JOB_EXPIRED_BEFORE_DISPATCH'
        job.save(update_fields=['status', 'finished_at', 'error_code', 'updated_at'])
    if job.dispatched_at:
        _mark_dispatched(target, attempt, job, now)
    if job.status in {AgentJob.STATUS_SENT, AgentJob.STATUS_RUNNING}:
        if job.status == AgentJob.STATUS_RUNNING and attempt.outcome != 'running':
            attempt.outcome = 'running'
            attempt.save(update_fields=['outcome'])
        if not read_only_verify:
            _set_target(target, PrinterOperationCampaignTarget.STATE_RUNNING if job.status == AgentJob.STATUS_RUNNING
                        else PrinterOperationCampaignTarget.STATE_SENT, now=now)
        return
    if job.status == AgentJob.STATUS_QUEUED:
        if not read_only_verify:
            _set_target(target, PrinterOperationCampaignTarget.STATE_QUEUED, now=now)
        return
    receipts = list(AgentJobResultReceipt.objects.select_for_update().filter(job=job))
    conflict = any(row.conflict_count or row.last_conflict_at for row in receipts)
    if job.status == AgentJob.STATUS_COMPLETED and conflict:
        # Preserve the receipt's first payload and conflict record. Do not let a
        # later ACK replace conflicting evidence or turn it into campaign success.
        conflict_snapshot = {'job_id': str(job.pk), 'job_status': job.status,
            'receipt_ids': [str(row.pk) for row in receipts], 'receipt_conflict': True,
            'reconciliation_required': True}
        attempt.outcome = 'inconclusive'
        attempt.reason_code = 'conflicting_result_receipt'
        attempt.reconciled_at = now
        attempt.result_snapshot = _attempt_result_snapshot(attempt, conflict_snapshot,
            read_only_verify=read_only_verify)
        attempt.save(update_fields=['outcome', 'reason_code', 'reconciled_at', 'result_snapshot'])
        if not target.last_result_snapshot:
            target.last_result_snapshot = conflict_snapshot
            target.save(update_fields=['last_result_snapshot', 'updated_at'])
        target.current_job = None
        target.save(update_fields=['current_job', 'updated_at'])
        _set_target(target, PrinterOperationCampaignTarget.STATE_INCONCLUSIVE,
            'conflicting_result_receipt', finish=True, now=now)
        return
    if job.status == AgentJob.STATUS_COMPLETED and _valid_result(job, job.result):
        output = (job.result.get('output') if isinstance(job.result, dict) else {}) or {}
        state = output.get('state')
        job_operation = ((job.payload.get('parameters') or {}).get('operation')
                         if isinstance(job.payload, dict) else target.campaign.operation)
        target.last_result_snapshot = {'job_id': str(job.pk), 'status': job.status,
            'operation': job_operation,
            'result': job.result, 'observed_at': now.isoformat()}
        attempt.result_snapshot = _attempt_result_snapshot(attempt, target.last_result_snapshot,
            read_only_verify=read_only_verify)
        attempt.reconciled_at = now
        desired_confirmed = ((target.campaign.operation in {'install', 'update', 'repair'} and state == 'verified')
                             or (target.campaign.operation == 'remove' and state in {'removed', 'not_present'}))
        attempt.outcome = state if state in {'pending_install', 'pending_remove'} else ('succeeded' if desired_confirmed else 'inconclusive')
        attempt.reason_code = output.get('error_code') or ''
        attempt.save(update_fields=['result_snapshot', 'reconciled_at', 'outcome', 'reason_code'])
        target.current_job = None
        target.save(update_fields=['last_result_snapshot', 'current_job', 'updated_at'])
        mapping = {'pending_install': PrinterOperationCampaignTarget.STATE_PENDING_INSTALL,
            'pending_remove': PrinterOperationCampaignTarget.STATE_PENDING_REMOVE,
            'verified': PrinterOperationCampaignTarget.STATE_SUCCEEDED,
            'removed': PrinterOperationCampaignTarget.STATE_SUCCEEDED,
            'not_present': PrinterOperationCampaignTarget.STATE_SUCCEEDED,
            'partial': PrinterOperationCampaignTarget.STATE_INCONCLUSIVE,
            'divergent': PrinterOperationCampaignTarget.STATE_INCONCLUSIVE,
            'inconclusive': PrinterOperationCampaignTarget.STATE_INCONCLUSIVE}
        result_state = mapping.get(state, PrinterOperationCampaignTarget.STATE_INCONCLUSIVE)
        if job_operation == 'verify' and not desired_confirmed:
            if state in {'pending_install', 'pending_remove'}:
                result_state = (PrinterOperationCampaignTarget.STATE_PENDING_REMOVE if state == 'pending_remove'
                                else PrinterOperationCampaignTarget.STATE_PENDING_INSTALL)
            else:
                result_state = PrinterOperationCampaignTarget.STATE_INCONCLUSIVE
        reason = output.get('error_code') or ('awaiting_interactive_logon' if state in {'pending_install', 'pending_remove'} else '')
        _set_target(target, result_state, reason, finish=result_state == PrinterOperationCampaignTarget.STATE_SUCCEEDED, now=now)
        return
    if job.status == AgentJob.STATUS_EXPIRED and read_only_verify and not job.dispatched_at and not job.started_at:
        attempt.outcome = 'expired'
        attempt.reason_code = 'verification_expired_before_dispatch'
        attempt.reconciled_at = now
        attempt.result_snapshot = _attempt_result_snapshot(attempt, {
            'job_id': str(job.pk), 'job_status': job.status, 'retry_scheduled': False,
        }, read_only_verify=True)
        attempt.save(update_fields=['outcome', 'reason_code', 'reconciled_at', 'result_snapshot'])
        target.current_job = None
        target.save(update_fields=['current_job', 'updated_at'])
        _set_target(target, target.state, 'verification_expired_before_dispatch', now=now)
        return
    if (job.status == AgentJob.STATUS_EXPIRED and not read_only_verify
            and _schedule_safe_retry(target, attempt, job, now)):
        return
    if job.dispatched_at or job.started_at or receipts or conflict:
        target.last_result_snapshot = {'job_id': str(job.pk), 'job_status': job.status,
            'receipt_count': len(receipts), 'receipt_conflict': conflict, 'reconciliation_required': True}
        target.save(update_fields=['last_result_snapshot', 'updated_at'])
        attempt.outcome = 'inconclusive'
        attempt.reason_code = 'result_reconciliation_required'
        attempt.reconciled_at = now
        attempt.result_snapshot = _attempt_result_snapshot(attempt, target.last_result_snapshot,
            read_only_verify=read_only_verify)
        attempt.save(update_fields=['outcome', 'reason_code', 'reconciled_at', 'result_snapshot'])
        target.current_job = None
        target.save(update_fields=['current_job', 'updated_at'])
        _set_target(target, PrinterOperationCampaignTarget.STATE_INCONCLUSIVE, 'result_reconciliation_required', finish=True, now=now)
    else:
        # A terminal pre-dispatch authorization failure is not a recoverable
        # execution failure and is never retried automatically.
        attempt.outcome, attempt.reason_code, attempt.reconciled_at = 'blocked', job.error_code or 'dispatch_not_authorized', now
        attempt.save(update_fields=['outcome', 'reason_code', 'reconciled_at'])
        target.current_job = None
        target.save(update_fields=['current_job', 'updated_at'])
        if read_only_verify:
            _set_target(target, target.state, job.error_code or 'verification_not_completed', now=now)
        else:
            _set_target(target, PrinterOperationCampaignTarget.STATE_BLOCKED,
                        job.error_code or 'dispatch_not_authorized', finish=True, now=now)


def _campaign_done(campaign, now):
    unresolved = campaign.targets.filter(state__in=[*PrinterOperationCampaignTarget.ACTIVE_STATES,
        PrinterOperationCampaignTarget.STATE_PENDING_INSTALL, PrinterOperationCampaignTarget.STATE_PENDING_REMOVE]).exists()
    if unresolved and now >= campaign.offline_deadline_at:
        for target in campaign.targets.select_for_update(of=('self',)).filter(state__in=[
                PrinterOperationCampaignTarget.STATE_WAITING_ONLINE, PrinterOperationCampaignTarget.STATE_WAITING_CONFLICT,
                PrinterOperationCampaignTarget.STATE_PENDING_INSTALL, PrinterOperationCampaignTarget.STATE_PENDING_REMOVE,
                PrinterOperationCampaignTarget.STATE_RETRY_WAIT, PrinterOperationCampaignTarget.STATE_WAITING_CONDITION]):
            _set_target(target, PrinterOperationCampaignTarget.STATE_INCONCLUSIVE,
                        'campaign_deadline_intervention_required', finish=True, now=now)
        unresolved = campaign.targets.filter(state__in=[*PrinterOperationCampaignTarget.ACTIVE_STATES,
            PrinterOperationCampaignTarget.STATE_PENDING_INSTALL, PrinterOperationCampaignTarget.STATE_PENDING_REMOVE]).exists()
    if campaign.state == PrinterOperationCampaign.STATE_CANCEL_REQUESTED:
        in_flight = campaign.targets.filter(Q(state__in=[PrinterOperationCampaignTarget.STATE_SENT,
            PrinterOperationCampaignTarget.STATE_RUNNING, PrinterOperationCampaignTarget.STATE_PENDING_INSTALL,
            PrinterOperationCampaignTarget.STATE_PENDING_REMOVE]) | Q(current_job__status__in=[
                AgentJob.STATUS_SENT, AgentJob.STATUS_RUNNING])).exists()
        if not in_flight and not campaign.targets.filter(state__in=[PrinterOperationCampaignTarget.STATE_QUEUED,
                PrinterOperationCampaignTarget.STATE_READY, PrinterOperationCampaignTarget.STATE_WAITING_ONLINE,
                PrinterOperationCampaignTarget.STATE_WAITING_CONFLICT, PrinterOperationCampaignTarget.STATE_WAITING_CONDITION,
                PrinterOperationCampaignTarget.STATE_RETRY_WAIT]).exists():
            campaign.state, campaign.finished_at = PrinterOperationCampaign.STATE_CANCELLED, now
            campaign.save(update_fields=['state', 'finished_at'])
    elif campaign.state in {PrinterOperationCampaign.STATE_RUNNING, PrinterOperationCampaign.STATE_SCHEDULED} and not unresolved:
        campaign.state, campaign.finished_at = PrinterOperationCampaign.STATE_COMPLETED, now
        campaign.save(update_fields=['state', 'finished_at'])


def _cancel_unsent(target, now, *, reason):
    job = target.current_job
    if not job or job.status != AgentJob.STATUS_QUEUED or job.dispatched_at:
        return False
    job.status, job.error_code, job.finished_at = AgentJob.STATUS_CANCELLED, reason.upper(), now
    job.save(update_fields=['status', 'error_code', 'finished_at', 'updated_at'])
    attempt = target.attempts.filter(job=job).first()
    if attempt:
        attempt.outcome, attempt.reason_code, attempt.reconciled_at = 'cancelled', reason, now
        attempt.save(update_fields=['outcome', 'reason_code', 'reconciled_at'])
    target.current_job = None
    target.save(update_fields=['current_job', 'updated_at'])
    return True


@transaction.atomic
def process_printer_campaigns(*, limit=None, now=None, dry_run=None):
    now = now or timezone.now()
    limits = printer_campaign_limits()
    campaigns_enabled = printer_campaigns_enabled()
    if dry_run is None:
        dry_run = bool(getattr(settings, 'NIGHTOWL_PRINTER_CAMPAIGNS_DRY_RUN', True))
    requested_cap = limits['admission_per_round'] if limit is None else int(limit)
    cap = min(requested_cap, limits['admission_per_round'], 25)
    if cap < 1:
        raise PrinterCampaignError('printer_campaign_admission_limit_invalid')
    if dry_run:
        candidates = list(PrinterOperationCampaign.objects.filter(state__in=[
            PrinterOperationCampaign.STATE_SCHEDULED, PrinterOperationCampaign.STATE_RUNNING])
            .order_by(F('last_processed_at').asc(nulls_first=True), 'scheduled_at', 'created_at')[:100])
        return {'enabled': campaigns_enabled, 'dry_run': True, 'admitted': 0,
            'planned': [{'campaign_id': str(c.pk), 'candidate_targets': min(c.targets.filter(
                state__in=[PrinterOperationCampaignTarget.STATE_READY, PrinterOperationCampaignTarget.STATE_WAITING_ONLINE,
                    PrinterOperationCampaignTarget.STATE_WAITING_CONFLICT, PrinterOperationCampaignTarget.STATE_RETRY_WAIT]).count(), cap)}
                for c in candidates if c.scheduled_at <= now]}
    dispatch_enabled = printer_campaign_dispatch_enabled()
    lock_printer_scheduler_state()
    pending_reconciliation = (Q(targets__current_job__isnull=False)
        | Q(targets__state=PrinterOperationCampaignTarget.STATE_INCONCLUSIVE,
            targets__reason_code='result_reconciliation_required',
            targets__attempts__job__status=AgentJob.STATUS_COMPLETED))
    candidate_filter = pending_reconciliation | Q(state=PrinterOperationCampaign.STATE_CANCEL_REQUESTED)
    if dispatch_enabled:
        candidate_filter |= Q(state__in=[PrinterOperationCampaign.STATE_SCHEDULED,
            PrinterOperationCampaign.STATE_RUNNING, PrinterOperationCampaign.STATE_PAUSED])
    candidates = list(PrinterOperationCampaign.objects.filter(candidate_filter).distinct()
        .order_by(F('last_processed_at').asc(nulls_first=True), 'scheduled_at', 'created_at')
        .values_list('pk', flat=True)[:100])
    active_global = AgentJob.objects.filter(job_type=AgentJob.TYPE_OPERATIONAL_ACTION,
        payload__action_id='printer_profile_operation',
        payload__parameters__operation__in=sorted(MUTATING_OPERATIONS), status__in=ACTIVE_JOB_STATES).count()
    global_slots = max(0, limits['global_concurrency'] - active_global)
    admitted = processed = 0
    for campaign in PrinterOperationCampaign.objects.select_for_update().filter(pk__in=candidates).order_by(
            F('last_processed_at').asc(nulls_first=True), 'scheduled_at', 'created_at'):
        target_query = campaign.targets.select_for_update(of=('self',)).select_related('endpoint', 'current_job')
        targets = list(target_query.filter(Q(current_job__isnull=False) | Q(state__in=[
            PrinterOperationCampaignTarget.STATE_QUEUED, PrinterOperationCampaignTarget.STATE_SENT,
            PrinterOperationCampaignTarget.STATE_RUNNING])).order_by('created_at', 'pk'))
        late_target_ids = list(campaign.targets.filter(state=PrinterOperationCampaignTarget.STATE_INCONCLUSIVE,
            reason_code='result_reconciliation_required', attempts__job__status=AgentJob.STATUS_COMPLETED)
            .values_list('pk', flat=True).distinct())
        if late_target_ids:
            present_ids = [target.pk for target in targets]
            targets.extend(target_query.filter(pk__in=late_target_ids).exclude(pk__in=present_ids)
                .order_by('created_at', 'pk'))
            targets.sort(key=lambda target: (target.created_at, str(target.pk)))
        for target in targets:
            if (target.current_job is None
                    and target.state == PrinterOperationCampaignTarget.STATE_INCONCLUSIVE
                    and target.reason_code == 'result_reconciliation_required'):
                late_attempt = (target.attempts.filter(outcome='inconclusive',
                    reason_code='result_reconciliation_required', job__status=AgentJob.STATUS_COMPLETED)
                    .select_related('job').order_by('-ordinal').first())
                if late_attempt:
                    target.current_job = late_attempt.job
                    target.save(update_fields=['current_job', 'updated_at'])
            _reconcile_target(target, now)
        if campaign.scheduled_at > now:
            continue
        if dispatch_enabled and campaign.state == PrinterOperationCampaign.STATE_SCHEDULED:
            campaign.state, campaign.started_at = PrinterOperationCampaign.STATE_RUNNING, campaign.started_at or now
            campaign.save(update_fields=['state', 'started_at'])
        if campaign.state == PrinterOperationCampaign.STATE_CANCEL_REQUESTED:
            for target in campaign.targets.select_for_update(of=('self',)).select_related('current_job').filter(
                    state=PrinterOperationCampaignTarget.STATE_QUEUED):
                if _cancel_unsent(target, now, reason='campaign_cancelled_before_dispatch'):
                    _set_target(target, PrinterOperationCampaignTarget.STATE_CANCELLED,
                                'campaign_cancelled_before_dispatch', finish=True, now=now)
            for target in campaign.targets.select_for_update(of=('self',)).filter(state__in=[
                    PrinterOperationCampaignTarget.STATE_READY, PrinterOperationCampaignTarget.STATE_WAITING_ONLINE,
                    PrinterOperationCampaignTarget.STATE_WAITING_CONFLICT, PrinterOperationCampaignTarget.STATE_WAITING_CONDITION,
                    PrinterOperationCampaignTarget.STATE_RETRY_WAIT]):
                _set_target(target, PrinterOperationCampaignTarget.STATE_CANCELLED,
                            'campaign_cancelled_before_dispatch', finish=True, now=now)
            _campaign_done(campaign, now)
            continue
        if campaign.state != PrinterOperationCampaign.STATE_RUNNING:
            continue
        if not dispatch_enabled:
            _campaign_done(campaign, now)
            continue
        if (campaign.source_policy_revision_id and
                campaign.source_policy_revision.policy.automation_definition.state == 'paused'):
            continue
        for target in campaign.targets.select_for_update(of=('self',)).select_related('endpoint').filter(
                state__in=[PrinterOperationCampaignTarget.STATE_WAITING_ONLINE,
                    PrinterOperationCampaignTarget.STATE_WAITING_CONFLICT,
                    PrinterOperationCampaignTarget.STATE_WAITING_CONDITION,
                    PrinterOperationCampaignTarget.STATE_RETRY_WAIT]).order_by('created_at', 'pk'):
            if campaign.source_policy_revision_id:
                gate, reason = _policy_campaign_gate(campaign, target, target.endpoint, now)
                if gate == 'paused':
                    continue
                if gate != 'ready':
                    _apply_policy_gate_to_target(target, gate, reason, now)
                    processed += 1
                    continue
            if target.state == PrinterOperationCampaignTarget.STATE_RETRY_WAIT and target.next_retry_at and target.next_retry_at > now:
                continue
            endpoint = target.endpoint
            if not _campaign_authorized(campaign, target, endpoint):
                _set_target(target, PrinterOperationCampaignTarget.STATE_BLOCKED,
                    'identity_profile_permission_flag_or_capability_changed', finish=True, now=now)
                processed += 1
                continue
            if endpoint.status != AgentMachine.STATUS_ONLINE or not endpoint.last_seen_at or endpoint.last_seen_at < now - timedelta(minutes=15):
                if now >= campaign.offline_deadline_at:
                    _set_target(target, PrinterOperationCampaignTarget.STATE_EXPIRED, 'offline_deadline_expired', finish=True, now=now)
                else:
                    _set_target(target, PrinterOperationCampaignTarget.STATE_WAITING_ONLINE, 'endpoint_offline', now=now)
                continue
            if _campaign_job_conflict(endpoint, target.current_job) if target.current_job else endpoint.jobs.filter(status__in=ACTIVE_JOB_STATES).exists():
                _set_target(target, PrinterOperationCampaignTarget.STATE_WAITING_CONFLICT,
                            'endpoint_job_or_printer_reconciliation_conflict', now=now)
                continue
            if target.state == PrinterOperationCampaignTarget.STATE_RETRY_WAIT:
                prior = target.attempts.filter(outcome='retry_scheduled').order_by('-ordinal').first()
                if not prior or not _retry_proof_valid(prior):
                    _set_target(target, PrinterOperationCampaignTarget.STATE_INCONCLUSIVE,
                                'retry_evidence_no_longer_valid', finish=True, now=now)
                    continue
            target.next_retry_at = None
            target.save(update_fields=['next_retry_at', 'updated_at'])
            _set_target(target, PrinterOperationCampaignTarget.STATE_READY, '', now=now)
        active_campaign = campaign.targets.filter(state__in=[PrinterOperationCampaignTarget.STATE_QUEUED,
            PrinterOperationCampaignTarget.STATE_SENT, PrinterOperationCampaignTarget.STATE_RUNNING]).count()
        campaign_slots = max(0, campaign.concurrency_limit - active_campaign)
        if campaign_slots and global_slots and admitted < cap:
            campaign_round_capacity = min(cap - admitted, campaign.admission_limit)
            batch = campaign.targets.select_for_update(of=('self',)).select_related('endpoint').filter(
                state=PrinterOperationCampaignTarget.STATE_READY).order_by('created_at', 'pk')[:min(
                    campaign_slots, global_slots, campaign_round_capacity)]
            for target in batch:
                endpoint = target.endpoint
                if campaign.source_policy_revision_id:
                    gate, reason = _policy_campaign_gate(campaign, target, endpoint, now)
                    if gate == 'paused':
                        continue
                    if gate != 'ready':
                        _apply_policy_gate_to_target(target, gate, reason, now)
                        processed += 1
                        continue
                if not _campaign_authorized(campaign, target, endpoint):
                    _set_target(target, PrinterOperationCampaignTarget.STATE_BLOCKED,
                        'identity_profile_permission_flag_or_capability_changed', finish=True, now=now)
                    processed += 1
                    continue
                if endpoint.status != AgentMachine.STATUS_ONLINE:
                    _set_target(target, PrinterOperationCampaignTarget.STATE_WAITING_ONLINE, 'endpoint_offline', now=now)
                    continue
                if endpoint.jobs.filter(status__in=ACTIVE_JOB_STATES).exists():
                    _set_target(target, PrinterOperationCampaignTarget.STATE_WAITING_CONFLICT,
                                'endpoint_job_conflict', now=now)
                    continue
                try:
                    assert_no_unreconciled_printer_operation(endpoint)
                    request_uuid = uuid.uuid4()
                    job = create_printer_operation_job(campaign.operator, endpoint.pk, campaign.profile_id,
                        campaign.profile_revision.revision, campaign.operation, str(request_uuid), str(endpoint.pk))
                except (PermissionError, ValueError) as exc:
                    code = str(exc)
                    if code in {'printer_endpoint_offline', 'job_conflict'}:
                        _set_target(target, PrinterOperationCampaignTarget.STATE_WAITING_CONFLICT, code, now=now)
                    else:
                        _set_target(target, PrinterOperationCampaignTarget.STATE_BLOCKED, code, finish=True, now=now)
                    processed += 1
                    continue
                ordinal = (target.attempts.order_by('-ordinal').values_list('ordinal', flat=True).first() or 0) + 1
                prior = target.attempts.filter(outcome='retry_scheduled').order_by('-ordinal').first() if ordinal > 1 else None
                previous_attempt = target.attempts.order_by('-ordinal').first() if ordinal > 1 else None
                rematerializing = _pre_dispatch_cancellation_is_transient(previous_attempt)
                attempt = PrinterOperationCampaignAttempt.objects.create(target=target, ordinal=ordinal,
                    request_id=request_uuid, job=job, job_uuid_snapshot=job.pk, outcome='materialized',
                    retry_proof=(prior.retry_proof if prior else {}),
                    result_snapshot=({'rematerialization': True,
                        'previous_job_id': str(previous_attempt.job_uuid_snapshot)} if rematerializing else {}))
                target.current_job = job
                target.materialized_count += 1
                target.save(update_fields=['current_job', 'materialized_count', 'updated_at'])
                _set_target(target, PrinterOperationCampaignTarget.STATE_QUEUED, '', now=now)
                _audit_target(target, 'job_materialized', {'attempt_id': str(attempt.pk),
                    'request_id': str(request_uuid), 'job_id': str(job.pk), 'profile_snapshot': campaign.profile_snapshot})
                admitted += 1
                processed += 1
                global_slots -= 1
                campaign_slots -= 1
        campaign.last_processed_at = now
        campaign.save(update_fields=['last_processed_at'])
        _campaign_done(campaign, now)
    return {'enabled': campaigns_enabled, 'dry_run': False, 'admitted': admitted, 'processed': processed}


@transaction.atomic
def control_printer_campaign(actor, campaign_id, action, reason):
    if not _actor_can_campaign(actor):
        raise PermissionDenied('agents.execute_printeroperationcampaign')
    if action not in {'pause', 'resume', 'cancel'}:
        raise PrinterCampaignError('printer_campaign_action_invalid')
    reason = str(reason or '').strip()
    if not reason or len(reason) > 500:
        raise PrinterCampaignError('printer_campaign_reason_required')
    lock_printer_scheduler_state()
    campaign = PrinterOperationCampaign.objects.select_for_update().filter(pk=campaign_id).first()
    if not campaign:
        raise PrinterCampaignError('printer_campaign_not_found', 404)
    now = timezone.now()
    if action == 'pause':
        if campaign.state not in {PrinterOperationCampaign.STATE_RUNNING, PrinterOperationCampaign.STATE_SCHEDULED}:
            raise PrinterCampaignError('printer_campaign_not_pauseable', 409)
        campaign.state, campaign.paused_at = PrinterOperationCampaign.STATE_PAUSED, now
        campaign.save(update_fields=['state', 'paused_at'])
        for target in campaign.targets.select_for_update(of=('self',)).select_related('current_job').filter(
                state__in=[PrinterOperationCampaignTarget.STATE_QUEUED, PrinterOperationCampaignTarget.STATE_SENT,
                           PrinterOperationCampaignTarget.STATE_RUNNING]):
            if target.current_job and target.current_job.status in {AgentJob.STATUS_SENT, AgentJob.STATUS_RUNNING}:
                _reconcile_target(target, now)
                target.refresh_from_db()
            if _cancel_unsent(target, now, reason='campaign_paused_before_dispatch'):
                _set_target(target, PrinterOperationCampaignTarget.STATE_READY, 'campaign_paused', now=now)
        _audit(campaign, actor.get_username(), 'paused', reason)
    elif action == 'resume':
        if campaign.state != PrinterOperationCampaign.STATE_PAUSED:
            raise PrinterCampaignError('printer_campaign_not_resumable', 409)
        campaign.state, campaign.paused_at = PrinterOperationCampaign.STATE_RUNNING, None
        campaign.save(update_fields=['state', 'paused_at'])
        for target in campaign.targets.select_for_update(of=('self',)).select_related('endpoint').filter(
                state__in=[PrinterOperationCampaignTarget.STATE_READY, PrinterOperationCampaignTarget.STATE_WAITING_ONLINE,
                    PrinterOperationCampaignTarget.STATE_WAITING_CONFLICT, PrinterOperationCampaignTarget.STATE_RETRY_WAIT]):
            if not _campaign_authorized(campaign, target, target.endpoint):
                _set_target(target, PrinterOperationCampaignTarget.STATE_BLOCKED, 'resume_revalidation_failed', finish=True, now=now)
            elif target.state == PrinterOperationCampaignTarget.STATE_RETRY_WAIT:
                continue
            elif target.endpoint.status != AgentMachine.STATUS_ONLINE:
                _set_target(target, PrinterOperationCampaignTarget.STATE_WAITING_ONLINE, 'endpoint_offline', now=now)
        _audit(campaign, actor.get_username(), 'resumed', reason)
    else:
        if campaign.state not in {PrinterOperationCampaign.STATE_RUNNING, PrinterOperationCampaign.STATE_SCHEDULED,
                                  PrinterOperationCampaign.STATE_PAUSED}:
            raise PrinterCampaignError('printer_campaign_not_cancellable', 409)
        campaign.state = PrinterOperationCampaign.STATE_CANCEL_REQUESTED
        campaign.save(update_fields=['state'])
        for target in campaign.targets.select_for_update(of=('self',)).select_related('current_job').filter(
                state__in=[PrinterOperationCampaignTarget.STATE_QUEUED, PrinterOperationCampaignTarget.STATE_SENT,
                           PrinterOperationCampaignTarget.STATE_RUNNING]):
            if target.current_job and target.current_job.status in {AgentJob.STATUS_SENT, AgentJob.STATUS_RUNNING}:
                _reconcile_target(target, now)
                target.refresh_from_db()
            if _cancel_unsent(target, now, reason='campaign_cancelled_before_dispatch'):
                _set_target(target, PrinterOperationCampaignTarget.STATE_CANCELLED,
                            'campaign_cancelled_before_dispatch', finish=True, now=now)
        for target in campaign.targets.select_for_update(of=('self',)).filter(state__in=[
                PrinterOperationCampaignTarget.STATE_READY, PrinterOperationCampaignTarget.STATE_WAITING_ONLINE,
                PrinterOperationCampaignTarget.STATE_WAITING_CONFLICT, PrinterOperationCampaignTarget.STATE_RETRY_WAIT]):
            _set_target(target, PrinterOperationCampaignTarget.STATE_CANCELLED,
                        'campaign_cancelled_before_dispatch', finish=True, now=now)
        _campaign_done(campaign, now)
        _audit(campaign, actor.get_username(), 'cancel_requested', reason)
    return campaign


@transaction.atomic
def queue_campaign_verification(actor, campaign_id, target_id, request_id):
    if not _actor_can_campaign(actor, read=True):
        raise PermissionDenied('agents.view_printerprofile')
    request_uuid = _uuid(request_id, 'printer_campaign_request_id_invalid')
    lock_printer_scheduler_state()
    campaign = PrinterOperationCampaign.objects.select_for_update().filter(pk=campaign_id).first()
    # The endpoint relation is nullable (SET_NULL). PostgreSQL rejects an
    # unrestricted FOR UPDATE across the nullable side of this join, so lock
    # only the target row here and lock the endpoint explicitly below.
    target = PrinterOperationCampaignTarget.objects.select_for_update(of=('self',)).select_related('endpoint').filter(
        pk=target_id, campaign=campaign).first() if campaign else None
    existing = AgentJob.objects.filter(job_type=AgentJob.TYPE_OPERATIONAL_ACTION,
        correlation_id=str(request_uuid), created_by=actor.get_username()).first()
    if existing:
        attempt = PrinterOperationCampaignAttempt.objects.select_related('target', 'target__campaign').filter(
            job=existing).first()
        payload = existing.payload if isinstance(existing.payload, dict) else {}
        params = payload.get('parameters') if isinstance(payload.get('parameters'), dict) else {}
        try:
            job_profile_snapshot = json.loads(params.get('profile_snapshot_json', '{}'))
        except (TypeError, ValueError):
            job_profile_snapshot = None
        if (not campaign or not target or not attempt or attempt.target_id != target.pk
                or attempt.target.campaign_id != campaign.pk or attempt.request_id != request_uuid
                or attempt.job_uuid_snapshot != existing.pk or existing.endpoint_id != target.endpoint_uuid_snapshot
                or payload.get('action_id') != 'printer_profile_operation'
                or params.get('operation') != 'verify' or params.get('request_id') != str(request_uuid)
                or params.get('confirmed_endpoint_id') != str(target.endpoint_uuid_snapshot)
                or params.get('endpoint_machine_id') != target.machine_id_snapshot
                or params.get('operator_snapshot') != actor.get_username()
                or job_profile_snapshot != campaign.profile_snapshot
                or (attempt.result_snapshot or {}).get('verification_only') is not True
                or (attempt.result_snapshot or {}).get('campaign_operation') != campaign.operation):
            raise PrinterCampaignError('printer_campaign_request_id_conflict', 409)
        return existing
    if not target or target.state not in {PrinterOperationCampaignTarget.STATE_PENDING_INSTALL,
            PrinterOperationCampaignTarget.STATE_PENDING_REMOVE, PrinterOperationCampaignTarget.STATE_INCONCLUSIVE,
            PrinterOperationCampaignTarget.STATE_EXPIRED}:
        raise PrinterCampaignError('printer_campaign_verification_not_available', 409)
    endpoint = AgentMachine.objects.select_for_update().filter(pk=target.endpoint_uuid_snapshot).first()
    if not _campaign_verification_authorized(campaign, target, endpoint):
        raise PrinterCampaignError('printer_campaign_authorization_revoked', 409)
    if endpoint.jobs.filter(status__in=ACTIVE_JOB_STATES).exists():
        raise PrinterCampaignError('endpoint_job_conflict', 409)
    job = create_printer_operation_job(actor, endpoint.pk, campaign.profile_id,
        campaign.profile_revision.revision, 'verify', str(request_uuid), str(endpoint.pk),
        read_only_campaign_verification=True)
    ordinal = (target.attempts.order_by('-ordinal').values_list('ordinal', flat=True).first() or 0) + 1
    attempt = PrinterOperationCampaignAttempt.objects.create(target=target, ordinal=ordinal,
        request_id=request_uuid, job=job, job_uuid_snapshot=job.pk, outcome='materialized',
        result_snapshot={'verification_only': True, 'campaign_operation': campaign.operation})
    target.current_job = job
    target.save(update_fields=['current_job', 'updated_at'])
    _audit_target(target, 'verification_materialized', {'attempt_id': str(attempt.pk), 'job_id': str(job.pk)})
    return job
