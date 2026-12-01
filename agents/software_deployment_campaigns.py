"""Bounded software campaign orchestration over the existing AgentJob contract."""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.db import connection, transaction
from django.db.models import Count, F, Q
from django.utils import timezone

from config.authz import is_nightowl_technical_user
from .models import (
    AgentJob, AgentMachine, AuditEvent, InventorySnapshot, SoftwareDeploymentAttempt,
    SoftwareDeploymentCampaign, SoftwareDeploymentSchedulerState, SoftwareDeploymentTarget,
    SoftwarePackageOperation, SoftwarePackageRecord,
)
from .software_execution_profiles import operation_is_configured, package_profile_binding_matches
from .software_operation_contract import (
    ACTIVE_STATES, SoftwareOperationBlocked, create_software_operation_job,
    prepare_software_operation_snapshot, _artifact_matches,
)


MAX_COHORT_SIZE = 5000
MAX_REQUEST_BYTES = 1024 * 1024
CAMPAIGN_PERMISSION = 'agents.execute_softwarepackageoperation'
RETRYABLE_PREFLIGHT = {'endpoint_offline', 'endpoint_job_conflict'}
SAFE_RETRY_CODES = {'SOFTWARE_DOWNLOAD_FAILED'}


class SoftwareCampaignError(ValueError):
    def __init__(self, code, status=400):
        self.code = code
        self.status = status
        super().__init__(code)


@dataclass(frozen=True)
class SoftwareCampaignRequest:
    """Typed entry point reusable by future policy engines and operator APIs."""
    request_id: uuid.UUID
    package_id: uuid.UUID
    operation: str
    endpoint_ids: tuple[uuid.UUID, ...]
    scheduled_at: datetime | None = None
    timezone_name: str | None = None
    concurrency_limit: int | None = None
    confirmation: bool = False
    reason: str = ''


def campaign_limits():
    try:
        global_limit = int(settings.NIGHTOWL_SOFTWARE_DEPLOYMENT_GLOBAL_CONCURRENCY)
        default_concurrency = int(settings.NIGHTOWL_SOFTWARE_DEPLOYMENT_DEFAULT_CONCURRENCY)
        admission = int(settings.NIGHTOWL_SOFTWARE_DEPLOYMENT_ADMISSION_PER_ROUND)
        offline_days = int(settings.NIGHTOWL_SOFTWARE_DEPLOYMENT_OFFLINE_DAYS)
        retries = int(settings.NIGHTOWL_SOFTWARE_DEPLOYMENT_MAX_ADDITIONAL_RETRIES)
        delays = [int(value) for value in settings.NIGHTOWL_SOFTWARE_DEPLOYMENT_RETRY_DELAYS_SECONDS]
        default_zone = str(settings.NIGHTOWL_SOFTWARE_DEPLOYMENT_TIMEZONE)
        ZoneInfo(default_zone)
    except (AttributeError, TypeError, ValueError, ZoneInfoNotFoundError):
        raise ImproperlyConfigured('Invalid software campaign limits.') from None
    if (not 1 <= global_limit <= 25 or not 1 <= default_concurrency <= global_limit
            or not 1 <= admission <= 25 or not 1 <= offline_days <= 30
            or not 0 <= retries <= 3 or len(delays) < retries
            or any(delay < 60 or delay > 24 * 60 * 60 for delay in delays[:retries])):
        raise ImproperlyConfigured('Software campaign limits are outside their supported bounds.')
    return {
        'global_concurrency': global_limit, 'default_concurrency': default_concurrency,
        'admission_per_round': admission, 'offline_days': offline_days,
        'max_retries': retries, 'retry_delays_seconds': delays[:retries],
        'timezone': default_zone,
    }


def campaigns_enabled():
    return bool(getattr(settings, 'NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_ENABLED', False))


def _actor_can_execute(actor):
    return bool(actor and actor.is_authenticated and actor.is_active and is_nightowl_technical_user(actor)
                and (actor.is_superuser or actor.has_perm(CAMPAIGN_PERMISSION)))


def _parse_request_id(value):
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        raise SoftwareCampaignError('request_id_invalid') from None


def _lock_campaign_request(request_uuid):
    """Serialize same-key campaign creation on PostgreSQL without a global lock."""
    if connection.vendor != 'postgresql':
        return
    key = request_uuid.int & ((1 << 64) - 1)
    if key >= (1 << 63):
        key -= 1 << 64
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_advisory_xact_lock(%s)', [key])


def _parse_schedule(value, zone_name, now=None):
    try:
        zone = ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, TypeError):
        raise SoftwareCampaignError('timezone_invalid') from None
    if value in (None, '', 'immediate'):
        return now or timezone.now(), zone_name
    from django.utils.dateparse import parse_datetime
    scheduled = parse_datetime(str(value))
    if scheduled is None:
        raise SoftwareCampaignError('schedule_invalid')
    if timezone.is_naive(scheduled):
        wall_time = scheduled
        first = wall_time.replace(tzinfo=zone, fold=0)
        second = wall_time.replace(tzinfo=zone, fold=1)
        if (first.astimezone(dt_timezone.utc).astimezone(zone).replace(tzinfo=None) != wall_time
                or second.astimezone(dt_timezone.utc).astimezone(zone).replace(tzinfo=None) != wall_time
                or first.utcoffset() != second.utcoffset()):
            raise SoftwareCampaignError('schedule_ambiguous_or_nonexistent')
        scheduled = first
    return scheduled.astimezone(dt_timezone.utc), zone_name


def _package_or_error(package_id, operation):
    try:
        package_uuid = uuid.UUID(str(package_id))
    except (ValueError, TypeError, AttributeError):
        raise SoftwareCampaignError('package_not_found', 404) from None
    # Lock only the package row. The approver relations are nullable and
    # PostgreSQL cannot lock the nullable side of their outer joins.
    package = SoftwarePackageRecord.objects.select_for_update(of=('self',)).select_related(
        'approved_by', 'execution_profile_approved_by',
    ).filter(pk=package_uuid).first()
    if not package:
        raise SoftwareCampaignError('package_not_found', 404)
    if operation not in {'install', 'update', 'uninstall'}:
        raise SoftwareCampaignError('operation_unsupported')
    if (package.approval_status != SoftwarePackageRecord.STATUS_APPROVED
            or not package.approved_at or not package.approved_by_id):
        raise SoftwareCampaignError('package_not_approved', 409)
    if (package.execution_profile_status != 'approved' or not package.execution_profile_approved_at
            or not package.execution_profile_approved_by_id or not package_profile_binding_matches(package)):
        raise SoftwareCampaignError('execution_profile_not_approved_for_artifact', 409)
    if not operation_is_configured(package.execution_profile, operation):
        raise SoftwareCampaignError('operation_not_configured', 409)
    return package


def _normalize_endpoint_ids(values):
    if not isinstance(values, list) or not values or len(values) > MAX_COHORT_SIZE:
        raise SoftwareCampaignError('endpoint_selection_invalid')
    try:
        identifiers = [uuid.UUID(str(value)) for value in values]
    except (ValueError, TypeError, AttributeError):
        raise SoftwareCampaignError('endpoint_identity_invalid') from None
    if len(set(identifiers)) != len(identifiers):
        raise SoftwareCampaignError('endpoint_selection_duplicate')
    return identifiers


def _preflight_endpoint(actor, endpoint, package, operation, *, now=None, artifact_verified=False):
    now = now or timezone.now()
    if endpoint is None:
        return {'state': SoftwareDeploymentTarget.STATE_EXCLUDED, 'reason_code': 'endpoint_not_found',
                'identity': {}, 'operation_snapshot': {}}
    identity = {
        'endpoint_uuid': str(endpoint.pk), 'machine_id': endpoint.machine_id or '',
        'hostname': endpoint.hostname or '', 'agent_version': endpoint.agent_version or '',
    }
    if (not endpoint.is_active or endpoint.has_terminal_lifecycle or not endpoint.machine_id
            or AgentMachine.objects.filter(machine_id__iexact=endpoint.machine_id).count() != 1):
        return {'state': SoftwareDeploymentTarget.STATE_EXCLUDED, 'reason_code': 'endpoint_identity_invalid',
                'identity': identity, 'operation_snapshot': {}}
    if (endpoint.status != AgentMachine.STATUS_ONLINE or not endpoint.last_seen_at
            or endpoint.last_seen_at < now - timedelta(minutes=15)):
        return {'state': SoftwareDeploymentTarget.STATE_WAITING_ONLINE, 'reason_code': 'endpoint_offline',
                'identity': identity, 'operation_snapshot': {}}
    try:
        snapshot = prepare_software_operation_snapshot(actor, endpoint.pk, package.pk, operation,
                                                       uuid.uuid4(), _artifact_verified=artifact_verified)
    except SoftwareOperationBlocked as exc:
        state = SoftwareDeploymentTarget.STATE_WAITING_CONFLICT if exc.code == 'endpoint_job_conflict' else SoftwareDeploymentTarget.STATE_BLOCKED
        return {'state': state, 'reason_code': exc.code, 'identity': identity, 'operation_snapshot': {}}
    except PermissionDenied:
        raise
    return {'state': SoftwareDeploymentTarget.STATE_QUEUED, 'reason_code': '',
            'identity': identity, 'operation_snapshot': snapshot}


def _current_software(endpoint_id, *, now=None):
    """Fresh heartbeat evidence for exact MSI ProductCode and version only."""
    now = now or timezone.now()
    snapshot = InventorySnapshot.objects.filter(
        machine_id=endpoint_id, received_at__gte=now - timedelta(minutes=15),
        raw_payload__snapshot_source='heartbeat',
    ).order_by('-received_at').first()
    if not snapshot or not isinstance(snapshot.installed_software, list):
        return None
    return snapshot.installed_software


def _already_satisfied(endpoint_id, package, operation, *, now=None):
    profile = package.execution_profile if isinstance(package.execution_profile, dict) else {}
    detection = profile.get('detection') if isinstance(profile.get('detection'), dict) else {}
    if package.package_type != SoftwarePackageRecord.TYPE_MSI or detection.get('method') != 'msi_product_code':
        return False
    current = _current_software(endpoint_id, now=now)
    if current is None:
        return False
    code = str(detection.get('product_code', '')).casefold().strip('{}')
    installed = next((item for item in current if isinstance(item, dict)
                      and str(item.get('product_code', '')).casefold().strip('{}') == code), None)
    if operation in {'install', 'update'}:
        return bool(installed and str(installed.get('version', '')) == str(profile.get('expected_version', '')))
    return False


def _package_snapshot(package):
    profile = package.execution_profile if isinstance(package.execution_profile, dict) else {}
    return {
        'package_uuid': str(package.pk), 'friendly_name': package.friendly_name,
        'package_type': package.package_type, 'artifact_sha256': package.sha256,
        'artifact_revision': package.artifact_revision, 'artifact_size_bytes': package.size_bytes,
        'package_revision': package.revision, 'profile_revision': package.execution_profile_revision,
        'profile_sha256': package.execution_profile_sha256,
        'profile_artifact_sha256': package.execution_profile_artifact_sha256,
        'profile_artifact_revision': package.execution_profile_artifact_revision,
        'approval_status': package.approval_status,
        'approved_at': package.approved_at.isoformat() if package.approved_at else None,
        'approved_by': str(package.approved_by_id) if package.approved_by_id else None,
        'profile_status': package.execution_profile_status,
        'profile_approved_at': package.execution_profile_approved_at.isoformat() if package.execution_profile_approved_at else None,
        'profile_approved_by': str(package.execution_profile_approved_by_id) if package.execution_profile_approved_by_id else None,
        'profile': profile,
    }


@transaction.atomic
def preview_software_deployment(actor, *, package_id, operation, endpoint_ids, scheduled_at=None,
                                timezone_name=None, concurrency_limit=None, now=None):
    if not campaigns_enabled():
        raise SoftwareCampaignError('software_campaigns_disabled', 503)
    if not _actor_can_execute(actor):
        raise PermissionDenied(CAMPAIGN_PERMISSION)
    limits = campaign_limits()
    now = now or timezone.now()
    identifiers = _normalize_endpoint_ids(endpoint_ids)
    package = _package_or_error(package_id, operation)
    artifact_verified = _artifact_matches(package)
    if not artifact_verified:
        raise SoftwareCampaignError('artifact_integrity_failed', 409)
    zone_name = timezone_name or limits['timezone']
    scheduled, zone_name = _parse_schedule(scheduled_at, zone_name, now=now)
    try:
        concurrency = int(concurrency_limit if concurrency_limit is not None else limits['default_concurrency'])
    except (TypeError, ValueError):
        raise SoftwareCampaignError('concurrency_limit_invalid') from None
    if not 1 <= concurrency <= limits['global_concurrency']:
        raise SoftwareCampaignError('concurrency_limit_invalid')

    endpoint_map = {row.pk: row for row in AgentMachine.objects.filter(pk__in=identifiers).order_by('pk')}
    targets = []
    for endpoint_id in identifiers:
        endpoint = endpoint_map.get(endpoint_id)
        preflight = _preflight_endpoint(actor, endpoint, package, operation, now=now,
                                       artifact_verified=artifact_verified)
        if (endpoint and preflight['state'] == SoftwareDeploymentTarget.STATE_QUEUED
                and _already_satisfied(endpoint.pk, package, operation, now=now)):
            preflight = {**preflight, 'state': SoftwareDeploymentTarget.STATE_ALREADY_SATISFIED,
                         'reason_code': 'desired_state_already_confirmed'}
        targets.append({
            'endpoint_uuid': str(endpoint_id), 'machine_id': preflight['identity'].get('machine_id', ''),
            'hostname': preflight['identity'].get('hostname', ''), 'agent_version': preflight['identity'].get('agent_version', ''),
            'state': preflight['state'], 'reason_code': preflight['reason_code'],
            'publisher_policy_snapshot': preflight['operation_snapshot'].get('publisher_policy', {}),
        })
    counts = {}
    for target in targets:
        counts[target['state']] = counts.get(target['state'], 0) + 1
    return {
        'package': _package_snapshot(package), 'operation': operation,
        'scheduled_at': scheduled.isoformat(), 'timezone': zone_name,
        'concurrency_limit': concurrency, 'admission_limit': min(limits['admission_per_round'], 25),
        'offline_deadline_at': (scheduled + timedelta(days=limits['offline_days'])).isoformat(),
        'targets': targets, 'summary': counts,
    }


def _audit_campaign(campaign, actor_name, event_type, reason='', metadata=None):
    AuditEvent.objects.create(
        event_type=event_type, title='Campanha de software', description=reason,
        severity=AuditEvent.SEVERITY_INFO if event_type.endswith(('created', 'paused', 'resumed')) else AuditEvent.SEVERITY_WARNING,
        actor_type=AuditEvent.ACTOR_USER, actor_name=actor_name,
        metadata={'campaign_id': str(campaign.pk), 'operation': campaign.operation,
                  'package_uuid': str(campaign.package_id), **(metadata or {})},
    )


@transaction.atomic
def create_software_deployment_campaign(actor, *, request_id, package_id, operation, endpoint_ids,
                                        scheduled_at=None, timezone_name=None, concurrency_limit=None,
                                        confirmation=False, reason=''):
    if not _actor_can_execute(actor):
        raise PermissionDenied(CAMPAIGN_PERMISSION)
    if not confirmation:
        raise SoftwareCampaignError('explicit_confirmation_required', 400)
    if not str(reason or '').strip() or len(str(reason)) > 500:
        raise SoftwareCampaignError('campaign_reason_required')
    request_uuid = _parse_request_id(request_id)
    _lock_campaign_request(request_uuid)
    existing = SoftwareDeploymentCampaign.objects.filter(request_id=request_uuid).first()
    if existing:
        if existing.operator_id != actor.pk:
            raise SoftwareCampaignError('request_id_conflict', 409)
        try:
            requested_package = uuid.UUID(str(package_id))
        except (ValueError, TypeError, AttributeError):
            raise SoftwareCampaignError('request_id_conflict', 409) from None
        requested_targets = set(_normalize_endpoint_ids(endpoint_ids))
        existing_targets = set(existing.targets.values_list('endpoint_uuid_snapshot', flat=True))
        same = existing.package_id == requested_package and existing.operation == operation and requested_targets == existing_targets
        if scheduled_at not in (None, '', 'immediate'):
            replay_schedule, replay_zone = _parse_schedule(scheduled_at, timezone_name or campaign_limits()['timezone'])
            same = same and replay_schedule == existing.scheduled_at and replay_zone == existing.timezone_name
        if timezone_name is not None:
            same = same and timezone_name == existing.timezone_name
        if concurrency_limit is not None:
            try:
                same = same and int(concurrency_limit) == existing.concurrency_limit
            except (TypeError, ValueError):
                same = False
        if not same:
            raise SoftwareCampaignError('request_id_conflict', 409)
        return existing, False
    package = _package_or_error(package_id, operation)
    preview = preview_software_deployment(
        actor, package_id=package_id, operation=operation, endpoint_ids=endpoint_ids,
        scheduled_at=scheduled_at, timezone_name=timezone_name,
        concurrency_limit=concurrency_limit,
    )
    if package.pk != uuid.UUID(preview['package']['package_uuid']) or _package_snapshot(package) != preview['package']:
        raise SoftwareCampaignError('package_changed_during_campaign_confirmation', 409)
    scheduled = datetime.fromisoformat(preview['scheduled_at']).astimezone(dt_timezone.utc)
    deadline = datetime.fromisoformat(preview['offline_deadline_at']).astimezone(dt_timezone.utc)
    limits = campaign_limits()
    selection_hash = hashlib.sha256(json.dumps(
        sorted(preview['targets'], key=lambda item: item['endpoint_uuid']),
        sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()
    campaign = SoftwareDeploymentCampaign.objects.create(
        request_id=request_uuid, state=SoftwareDeploymentCampaign.STATE_SCHEDULED if scheduled > timezone.now() else SoftwareDeploymentCampaign.STATE_RUNNING,
        package=package, package_snapshot=preview['package'], operation=operation,
        operator=actor, operator_snapshot={'id': str(actor.pk), 'username': actor.get_username()},
        authorization=CAMPAIGN_PERMISSION, target_selection_hash=selection_hash,
        preflight_summary=preview['summary'], scheduled_at=scheduled, offline_deadline_at=deadline,
        timezone_name=preview['timezone'], concurrency_limit=preview['concurrency_limit'],
        admission_limit=preview['admission_limit'], max_additional_retries=limits['max_retries'],
        retry_delays_seconds=limits['retry_delays_seconds'],
    )
    for item in preview['targets']:
        endpoint = AgentMachine.objects.filter(pk=item['endpoint_uuid']).first()
        state = item['state']
        SoftwareDeploymentTarget.objects.create(
            campaign=campaign, endpoint=endpoint, endpoint_uuid_snapshot=item['endpoint_uuid'],
            machine_id_snapshot=item['machine_id'], hostname_snapshot=item['hostname'],
            identity_snapshot={'endpoint_uuid': item['endpoint_uuid'], 'machine_id': item['machine_id'],
                               'hostname': item['hostname'], 'agent_version': item['agent_version']},
            eligibility_snapshot={'state_at_confirmation': state, 'reason_code': item['reason_code'],
                                  'package_snapshot_sha256': campaign.package_snapshot.get('artifact_sha256'),
                                  'profile_sha256': campaign.package_snapshot.get('profile_sha256'),
                                  'publisher_policy_snapshot': item.get('publisher_policy_snapshot') or {}},
            state=SoftwareDeploymentTarget.STATE_READY if state == SoftwareDeploymentTarget.STATE_QUEUED else state,
            reason_code=item['reason_code'], reason_message=item['reason_code'].replace('_', ' ')[:300],
            finished_at=timezone.now() if state in {SoftwareDeploymentTarget.STATE_EXCLUDED,
                SoftwareDeploymentTarget.STATE_ALREADY_SATISFIED, SoftwareDeploymentTarget.STATE_BLOCKED} else None,
        )
    _audit_campaign(campaign, actor.get_username(), 'software_campaign.created', str(reason), {
        'request_id': str(request_uuid), 'target_count': len(preview['targets']),
        'summary': preview['summary'], 'selection_hash': selection_hash,
    })
    return campaign, True


def _audit_target(target, event_type, reason_code='', metadata=None):
    AuditEvent.objects.create(
        event_type=event_type, title='Alvo de campanha de software atualizado',
        description=reason_code.replace('_', ' '), severity=AuditEvent.SEVERITY_WARNING if reason_code else AuditEvent.SEVERITY_INFO,
        actor_type=AuditEvent.ACTOR_SCHEDULER, actor_name='process_software_deployment_campaigns',
        endpoint=target.endpoint, metadata={'campaign_id': str(target.campaign_id),
            'target_id': str(target.pk), 'endpoint_uuid': str(target.endpoint_uuid_snapshot),
            'machine_id': target.machine_id_snapshot, 'reason_code': reason_code, **(metadata or {})},
    )


def _job_output(job):
    result = job.result if isinstance(job.result, dict) else {}
    output = result.get('output') if isinstance(result.get('output'), dict) else result
    return output if isinstance(output, dict) else {}


def _set_target(target, state, *, reason_code='', finish=False, now=None):
    now = now or timezone.now()
    changed = target.state != state or target.reason_code != reason_code
    target.state = state
    target.reason_code = reason_code
    target.reason_message = reason_code.replace('_', ' ')[:300]
    if finish:
        target.finished_at = now
    elif target.finished_at and state not in SoftwareDeploymentTarget.TERMINAL_STATES:
        target.finished_at = None
    target.updated_at = now
    target.save(update_fields=['state', 'reason_code', 'reason_message', 'finished_at', 'updated_at'])
    if changed:
        _audit_target(target, 'software_campaign.target_state_changed', reason_code, {'state': state})


def _record_retry_or_failure(target, attempt, job, now):
    output = _job_output(job)
    code = str(output.get('error_code') or job.error_code or '').strip()
    phase = str(output.get('phase') or '').strip()
    definitely_pre_execution = (phase == 'download' and code in SAFE_RETRY_CODES)
    if definitely_pre_execution and target.retry_count < target.campaign.max_additional_retries:
        delay_index = target.retry_count
        delays = target.campaign.retry_delays_seconds
        if delay_index < len(delays):
            retry_at = now + timedelta(seconds=int(delays[delay_index]))
            attempt.outcome = 'retry_scheduled'
            attempt.reason_code = code or 'recoverable_download_failure'
            attempt.retry_after = retry_at
            attempt.result_snapshot = {'job_status': job.status, 'error_code': code, 'phase': phase}
            attempt.reconciled_at = now
            attempt.save(update_fields=['outcome', 'reason_code', 'retry_after', 'result_snapshot', 'reconciled_at'])
            target.next_retry_at = retry_at
            target.last_error_code = code
            target.last_result_snapshot = attempt.result_snapshot
            target.retry_count += 1
            target.save(update_fields=['next_retry_at', 'last_error_code', 'last_result_snapshot', 'retry_count', 'updated_at'])
            _set_target(target, SoftwareDeploymentTarget.STATE_RETRY_WAIT, reason_code=code, now=now)
            return
    attempt.outcome = 'inconclusive' if job.status in {AgentJob.STATUS_TIMED_OUT, AgentJob.STATUS_INTERRUPTED} else 'permanent_failure'
    attempt.reason_code = code or f'job_{job.status}'
    attempt.result_snapshot = {'job_status': job.status, 'error_code': code, 'phase': phase}
    attempt.reconciled_at = now
    attempt.save(update_fields=['outcome', 'reason_code', 'result_snapshot', 'reconciled_at'])
    target.last_error_code = code or f'job_{job.status}'
    target.last_result_snapshot = attempt.result_snapshot
    target.save(update_fields=['last_error_code', 'last_result_snapshot', 'updated_at'])
    final_state = (SoftwareDeploymentTarget.STATE_INCONCLUSIVE if attempt.outcome == 'inconclusive'
                   else SoftwareDeploymentTarget.STATE_FAILED)
    _set_target(target, final_state, reason_code=attempt.reason_code, finish=True, now=now)


def _reconcile_target(target, now):
    job = target.current_job
    attempt = target.attempts.filter(job_uuid_snapshot=job.pk if job else None).order_by('-ordinal').first()
    if not job or not attempt:
        if target.state in {SoftwareDeploymentTarget.STATE_QUEUED, SoftwareDeploymentTarget.STATE_SENT,
                            SoftwareDeploymentTarget.STATE_RUNNING}:
            _set_target(target, SoftwareDeploymentTarget.STATE_INCONCLUSIVE,
                        reason_code='campaign_job_binding_missing', finish=True, now=now)
        return False
    if job.status == AgentJob.STATUS_QUEUED:
        _set_target(target, SoftwareDeploymentTarget.STATE_QUEUED, now=now)
        return True
    if job.status == AgentJob.STATUS_SENT:
        attempt.dispatched_at = attempt.dispatched_at or job.dispatched_at or now
        attempt.save(update_fields=['dispatched_at'])
        _set_target(target, SoftwareDeploymentTarget.STATE_SENT, now=now)
        return True
    if job.status == AgentJob.STATUS_RUNNING:
        attempt.dispatched_at = attempt.dispatched_at or job.dispatched_at or now
        attempt.save(update_fields=['dispatched_at'])
        _set_target(target, SoftwareDeploymentTarget.STATE_RUNNING, now=now)
        return True
    if job.status == AgentJob.STATUS_COMPLETED:
        output = _job_output(job)
        if (output.get('phase') != 'verified' or output.get('verified') is not True
                or output.get('success') is not True or not isinstance(output.get('evidence'), dict)):
            attempt.outcome = 'inconclusive'
            state, reason = SoftwareDeploymentTarget.STATE_INCONCLUSIVE, 'completed_without_verified_evidence'
        elif output.get('reboot_pending') is True:
            attempt.outcome = 'reboot_pending'
            state, reason = SoftwareDeploymentTarget.STATE_REBOOT_PENDING, 'reboot_pending_reported'
        else:
            attempt.outcome = 'succeeded'
            state, reason = SoftwareDeploymentTarget.STATE_SUCCEEDED, ''
        attempt.result_snapshot = {'job_uuid': str(job.pk), 'job_status': job.status,
                                  'exit_code': job.exit_code, 'output': output}
        attempt.reconciled_at = now
        attempt.save(update_fields=['outcome', 'reason_code', 'result_snapshot', 'reconciled_at'])
        target.last_result_snapshot = attempt.result_snapshot
        target.current_job = None
        target.save(update_fields=['last_result_snapshot', 'current_job', 'updated_at'])
        _set_target(target, state, reason_code=reason, finish=True, now=now)
        return False
    if job.status in {AgentJob.STATUS_FAILED, AgentJob.STATUS_TIMED_OUT, AgentJob.STATUS_INTERRUPTED,
                      AgentJob.STATUS_EXPIRED, AgentJob.STATUS_CANCELLED, AgentJob.STATUS_UNSUPPORTED,
                      AgentJob.STATUS_INVALID_PARAMETERS}:
        if job.status == AgentJob.STATUS_CANCELLED and not job.dispatched_at:
            attempt.outcome = 'cancelled'
            attempt.reason_code = 'queued_job_cancelled_before_dispatch'
            attempt.reconciled_at = now
            attempt.save(update_fields=['outcome', 'reason_code', 'reconciled_at'])
            target.current_job = None
            target.save(update_fields=['current_job', 'updated_at'])
            if target.campaign.state == SoftwareDeploymentCampaign.STATE_PAUSED:
                _set_target(target, SoftwareDeploymentTarget.STATE_READY, reason_code='campaign_paused', now=now)
            else:
                _set_target(target, SoftwareDeploymentTarget.STATE_CANCELLED, reason_code='campaign_cancelled', finish=True, now=now)
            return False
        _record_retry_or_failure(target, attempt, job, now)
        target.current_job = None
        target.save(update_fields=['current_job', 'updated_at'])
        return False
    _set_target(target, SoftwareDeploymentTarget.STATE_INCONCLUSIVE,
                reason_code=f'job_state_{job.status}', finish=True, now=now)
    return False


def _campaign_binding_current(campaign, target, endpoint):
    if (not endpoint or not endpoint.is_active or endpoint.has_terminal_lifecycle
            or endpoint.pk != target.endpoint_uuid_snapshot
            or endpoint.machine_id != target.machine_id_snapshot
            or not endpoint.machine_id
            or AgentMachine.objects.filter(machine_id__iexact=endpoint.machine_id).exclude(pk=endpoint.pk).exists()):
        return False
    package = campaign.package
    snap = campaign.package_snapshot
    return bool(
        package.approval_status == SoftwarePackageRecord.STATUS_APPROVED
        and package.approved_at is not None
        and package.approved_at.isoformat() == snap.get('approved_at')
        and str(package.approved_by_id or '') == str(snap.get('approved_by') or '')
        and package.execution_profile_status == 'approved'
        and package.execution_profile_approved_at is not None
        and package.execution_profile_approved_at.isoformat() == snap.get('profile_approved_at')
        and str(package.execution_profile_approved_by_id or '') == str(snap.get('profile_approved_by') or '')
        and package.sha256 == snap.get('artifact_sha256')
        and package.artifact_revision == snap.get('artifact_revision')
        and package.execution_profile_revision == snap.get('profile_revision')
        and package.execution_profile_sha256 == snap.get('profile_sha256')
        and package_profile_binding_matches(package)
        and operation_is_configured(package.execution_profile, campaign.operation)
    )


def _finish_campaign_if_done(campaign, now):
    active = campaign.targets.filter(state__in=SoftwareDeploymentTarget.ACTIVE_STATES).exists()
    if campaign.state == SoftwareDeploymentCampaign.STATE_CANCEL_REQUESTED:
        # The target state can lag the job transition until the next scheduler
        # reconciliation. Never report cancellation while an installer was sent.
        in_flight = campaign.targets.filter(
            Q(state__in=[SoftwareDeploymentTarget.STATE_SENT, SoftwareDeploymentTarget.STATE_RUNNING])
            | Q(current_job__status__in=[AgentJob.STATUS_SENT, AgentJob.STATUS_RUNNING])
        ).exists()
        # Any active target, including a terminal job awaiting result
        # reconciliation, keeps the campaign open until its outcome is recorded.
        if not active and not in_flight:
            campaign.state = SoftwareDeploymentCampaign.STATE_CANCELLED
            campaign.finished_at = now
            campaign.save(update_fields=['state', 'finished_at'])
        return
    if campaign.state in {SoftwareDeploymentCampaign.STATE_RUNNING, SoftwareDeploymentCampaign.STATE_SCHEDULED} and not active:
        campaign.state = SoftwareDeploymentCampaign.STATE_COMPLETED
        campaign.finished_at = now
        campaign.save(update_fields=['state', 'finished_at'])


def _cancel_queued_target(target, now):
    job = target.current_job
    if not job or job.status != AgentJob.STATUS_QUEUED or job.dispatched_at:
        return False
    error_code = ('SOFTWARE_CAMPAIGN_PAUSED'
                  if target.campaign.state == SoftwareDeploymentCampaign.STATE_PAUSED
                  else 'SOFTWARE_CAMPAIGN_CANCELLED')
    # The target lock serializes campaign controls; the conditional UPDATE
    # serializes against agent dispatch without locking a nullable joined row.
    return AgentJob.objects.filter(
        pk=job.pk, status=AgentJob.STATUS_QUEUED, dispatched_at__isnull=True,
    ).update(
        status=AgentJob.STATUS_CANCELLED,
        error_code=error_code,
        error_message='Queued software job withdrawn before agent dispatch.',
        finished_at=now,
        updated_at=now,
    ) == 1


def process_software_deployment_campaigns(*, limit=None, now=None, dry_run=None):
    """Admit bounded per-endpoint jobs using the existing maintenance scheduler."""
    now = now or timezone.now()
    limits = campaign_limits()
    if not campaigns_enabled():
        return {'enabled': False, 'dry_run': True, 'admitted': 0, 'reason': 'campaigns_disabled'}
    if dry_run is None:
        dry_run = bool(getattr(settings, 'NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DRY_RUN', True))
    admission_limit = min(int(limit or limits['admission_per_round']), limits['admission_per_round'], 25)
    if admission_limit < 1:
        raise SoftwareCampaignError('admission_limit_invalid')
    if not dry_run and not (
            getattr(settings, 'NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DISPATCH_ENABLED', False)
            and getattr(settings, 'NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED', False)):
        return {'enabled': True, 'dry_run': True, 'admitted': 0, 'reason': 'dispatch_disabled'}

    candidate_campaigns = list(SoftwareDeploymentCampaign.objects.filter(
        state__in=[SoftwareDeploymentCampaign.STATE_SCHEDULED, SoftwareDeploymentCampaign.STATE_RUNNING,
                   SoftwareDeploymentCampaign.STATE_PAUSED, SoftwareDeploymentCampaign.STATE_CANCEL_REQUESTED],
    ).order_by(F('last_processed_at').asc(nulls_first=True), 'scheduled_at', 'created_at')
     .values_list('pk', flat=True)[:100])
    if dry_run:
        planned = []
        for campaign in SoftwareDeploymentCampaign.objects.filter(pk__in=candidate_campaigns,
                state__in=[SoftwareDeploymentCampaign.STATE_SCHEDULED, SoftwareDeploymentCampaign.STATE_RUNNING],
                scheduled_at__lte=now).select_related('package').order_by('scheduled_at', 'created_at'):
            count = campaign.targets.filter(state__in=[SoftwareDeploymentTarget.STATE_READY,
                SoftwareDeploymentTarget.STATE_WAITING_ONLINE, SoftwareDeploymentTarget.STATE_WAITING_CONFLICT,
                SoftwareDeploymentTarget.STATE_RETRY_WAIT]).count()
            planned.append({'campaign_id': str(campaign.pk), 'candidate_targets': min(count, admission_limit)})
        return {'enabled': True, 'dry_run': True, 'admitted': 0, 'planned': planned}

    admitted = 0
    processed = 0
    with transaction.atomic():
        # The migration seeds this singleton. get_or_create also makes the
        # scheduler robust to test database flushes and interrupted bootstrap.
        SoftwareDeploymentSchedulerState.objects.get_or_create(key='fleet')
        state_lock = SoftwareDeploymentSchedulerState.objects.select_for_update().get(key='fleet')
        active_global = AgentJob.objects.filter(job_type=AgentJob.TYPE_INSTALL_SOFTWARE,
            status__in=ACTIVE_STATES).count()
        global_slots = max(0, limits['global_concurrency'] - active_global)
        campaigns = list(SoftwareDeploymentCampaign.objects.select_for_update().filter(pk__in=candidate_campaigns)
                         .order_by(F('last_processed_at').asc(nulls_first=True), 'scheduled_at', 'created_at'))
        for campaign in campaigns:
            paused = campaign.state == SoftwareDeploymentCampaign.STATE_PAUSED
            if campaign.state in {SoftwareDeploymentCampaign.STATE_SCHEDULED, SoftwareDeploymentCampaign.STATE_RUNNING}:
                if campaign.scheduled_at > now:
                    continue
                if campaign.state == SoftwareDeploymentCampaign.STATE_SCHEDULED:
                    campaign.state = SoftwareDeploymentCampaign.STATE_RUNNING
                    campaign.started_at = campaign.started_at or now
                    campaign.save(update_fields=['state', 'started_at'])
            targets = list(campaign.targets.select_for_update(of=('self',)).select_related('endpoint', 'current_job')
                .filter(state__in=[SoftwareDeploymentTarget.STATE_QUEUED, SoftwareDeploymentTarget.STATE_SENT,
                    SoftwareDeploymentTarget.STATE_RUNNING]).order_by('created_at', 'pk'))
            for target in targets:
                _reconcile_target(target, now)
            if campaign.state == SoftwareDeploymentCampaign.STATE_CANCEL_REQUESTED:
                for target in campaign.targets.select_for_update(of=('self',)).select_related('current_job').filter(
                        state=SoftwareDeploymentTarget.STATE_QUEUED):
                    if _cancel_queued_target(target, now):
                        attempt = target.attempts.filter(job_uuid_snapshot=target.current_job_id).first()
                        if attempt:
                            attempt.outcome = 'cancelled'
                            attempt.reason_code = 'campaign_cancelled_before_dispatch'
                            attempt.reconciled_at = now
                            attempt.save(update_fields=['outcome', 'reason_code', 'reconciled_at'])
                        target.current_job = None
                        target.save(update_fields=['current_job', 'updated_at'])
                        _set_target(target, SoftwareDeploymentTarget.STATE_CANCELLED,
                                    reason_code='campaign_cancelled_before_dispatch', finish=True, now=now)
                for target in campaign.targets.select_for_update().filter(state__in=[
                        SoftwareDeploymentTarget.STATE_READY, SoftwareDeploymentTarget.STATE_WAITING_ONLINE,
                        SoftwareDeploymentTarget.STATE_WAITING_CONFLICT, SoftwareDeploymentTarget.STATE_RETRY_WAIT]):
                    _set_target(target, SoftwareDeploymentTarget.STATE_CANCELLED, reason_code='campaign_cancelled', finish=True, now=now)
                campaign.last_processed_at = now
                campaign.save(update_fields=['last_processed_at'])
                _finish_campaign_if_done(campaign, now)
                continue
            if paused:
                campaign.last_processed_at = now
                campaign.save(update_fields=['last_processed_at'])
                _finish_campaign_if_done(campaign, now)
                continue
            if campaign.state != SoftwareDeploymentCampaign.STATE_RUNNING:
                continue
            for target in campaign.targets.select_for_update().filter(state__in=[
                    SoftwareDeploymentTarget.STATE_WAITING_ONLINE, SoftwareDeploymentTarget.STATE_WAITING_CONFLICT,
                    SoftwareDeploymentTarget.STATE_RETRY_WAIT]).order_by('created_at', 'pk'):
                if target.next_retry_at and target.next_retry_at > now:
                    continue
                endpoint = target.endpoint
                if endpoint and (endpoint.status != AgentMachine.STATUS_ONLINE or not endpoint.last_seen_at
                        or endpoint.last_seen_at < now - timedelta(minutes=15)):
                    if now >= campaign.offline_deadline_at:
                        _set_target(target, SoftwareDeploymentTarget.STATE_EXPIRED,
                                    reason_code='offline_deadline_expired', finish=True, now=now)
                    else:
                        _set_target(target, SoftwareDeploymentTarget.STATE_WAITING_ONLINE,
                                    reason_code='endpoint_offline', now=now)
                    continue
                _set_target(target, SoftwareDeploymentTarget.STATE_READY, reason_code='', now=now)

            active_campaign = campaign.targets.filter(state__in=[SoftwareDeploymentTarget.STATE_QUEUED,
                SoftwareDeploymentTarget.STATE_SENT, SoftwareDeploymentTarget.STATE_RUNNING]).count()
            campaign_slots = max(0, campaign.concurrency_limit - active_campaign)
            if not campaign_slots or not global_slots or admitted >= admission_limit:
                _finish_campaign_if_done(campaign, now)
                continue
            ready_targets = list(campaign.targets.select_for_update(of=('self',)).select_related('endpoint').filter(
                state=SoftwareDeploymentTarget.STATE_READY).order_by('created_at', 'pk')[:min(campaign_slots, global_slots, admission_limit - admitted)])
            for target in ready_targets:
                if not global_slots or not campaign_slots or admitted >= admission_limit:
                    break
                endpoint = target.endpoint
                if (not _campaign_binding_current(campaign, target, endpoint)
                        or endpoint.machine_id != target.machine_id_snapshot
                        or AgentMachine.objects.filter(machine_id__iexact=endpoint.machine_id).exclude(pk=endpoint.pk).exists()):
                    _set_target(target, SoftwareDeploymentTarget.STATE_BLOCKED,
                                reason_code='campaign_identity_or_package_changed', finish=True, now=now)
                    processed += 1
                    continue
                if _already_satisfied(endpoint.pk, campaign.package, campaign.operation, now=now):
                    _set_target(target, SoftwareDeploymentTarget.STATE_ALREADY_SATISFIED,
                                reason_code='desired_state_already_confirmed', finish=True, now=now)
                    processed += 1
                    continue
                try:
                    request_id = uuid.uuid4()
                    operation, created = create_software_operation_job(
                        campaign.operator, endpoint.pk, campaign.package_id, campaign.operation, request_id,
                    )
                    if not created:
                        raise SoftwareCampaignError('campaign_attempt_request_reused', 409)
                except (SoftwareOperationBlocked, PermissionDenied) as exc:
                    code = getattr(exc, 'code', 'operator_permission_revoked')
                    if code in RETRYABLE_PREFLIGHT:
                        state = (SoftwareDeploymentTarget.STATE_WAITING_ONLINE if code == 'endpoint_offline'
                                 else SoftwareDeploymentTarget.STATE_WAITING_CONFLICT)
                        _set_target(target, state, reason_code=code, now=now)
                    else:
                        _set_target(target, SoftwareDeploymentTarget.STATE_BLOCKED, reason_code=code, finish=True, now=now)
                    processed += 1
                    continue
                job = operation.job
                ordinal = (target.attempts.order_by('-ordinal').values_list('ordinal', flat=True).first() or 0) + 1
                attempt = SoftwareDeploymentAttempt.objects.create(
                    target=target, ordinal=ordinal, request_id=request_id, job=job,
                    job_uuid_snapshot=job.pk, outcome='queued',
                )
                target.attempt_count += 1
                target.current_job = job
                target.next_retry_at = None
                target.save(update_fields=['attempt_count', 'current_job', 'next_retry_at', 'updated_at'])
                _set_target(target, SoftwareDeploymentTarget.STATE_QUEUED, now=now)
                _audit_target(target, 'software_campaign.job_materialized', '', {
                    'attempt_id': str(attempt.pk), 'request_id': str(request_id), 'job_id': str(job.pk),
                    'artifact_sha256': campaign.package_snapshot.get('artifact_sha256'),
                })
                admitted += 1
                processed += 1
                global_slots -= 1
                campaign_slots -= 1
            campaign.last_processed_at = now
            campaign.save(update_fields=['last_processed_at'])
            _finish_campaign_if_done(campaign, now)
        state_lock.save(update_fields=['updated_at'])
    return {'enabled': True, 'dry_run': False, 'admitted': admitted, 'processed': processed}


def create_authorized_software_campaign(actor, request: SoftwareCampaignRequest):
    """Typed service boundary for approved operators and future policy callers."""
    if not isinstance(request, SoftwareCampaignRequest):
        raise TypeError('request must be SoftwareCampaignRequest')
    return create_software_deployment_campaign(
        actor, request_id=request.request_id, package_id=request.package_id,
        operation=request.operation, endpoint_ids=list(request.endpoint_ids),
        scheduled_at=request.scheduled_at, timezone_name=request.timezone_name,
        concurrency_limit=request.concurrency_limit, confirmation=request.confirmation,
        reason=request.reason,
    )


@transaction.atomic
def change_software_campaign(actor, campaign_id, action, reason):
    if not _actor_can_execute(actor):
        raise PermissionDenied(CAMPAIGN_PERMISSION)
    if action not in {'pause', 'resume', 'cancel'}:
        raise SoftwareCampaignError('campaign_action_invalid')
    reason = str(reason or '').strip()
    if not reason or len(reason) > 500:
        raise SoftwareCampaignError('reason_required')
    campaign = SoftwareDeploymentCampaign.objects.select_for_update().filter(pk=campaign_id).first()
    if not campaign:
        raise SoftwareCampaignError('campaign_not_found', 404)
    now = timezone.now()
    if action == 'pause':
        if campaign.state not in {SoftwareDeploymentCampaign.STATE_RUNNING, SoftwareDeploymentCampaign.STATE_SCHEDULED}:
            raise SoftwareCampaignError('campaign_not_pauseable', 409)
        campaign.state = SoftwareDeploymentCampaign.STATE_PAUSED
        campaign.paused_at = now
        campaign.save(update_fields=['state', 'paused_at'])
        _audit_campaign(campaign, actor.get_username(), 'software_campaign.paused', reason)
        for target in campaign.targets.select_for_update(of=('self',)).select_related('current_job').filter(state=SoftwareDeploymentTarget.STATE_QUEUED):
            if _cancel_queued_target(target, now):
                attempt = target.attempts.filter(job_uuid_snapshot=target.current_job_id).first()
                if attempt:
                    attempt.outcome = 'cancelled'
                    attempt.reason_code = 'campaign_paused_before_dispatch'
                    attempt.reconciled_at = now
                    attempt.save(update_fields=['outcome', 'reason_code', 'reconciled_at'])
                target.current_job = None
                target.next_retry_at = None
                target.save(update_fields=['current_job', 'next_retry_at', 'updated_at'])
                _set_target(target, SoftwareDeploymentTarget.STATE_READY, reason_code='campaign_paused', now=now)
    elif action == 'resume':
        if campaign.state != SoftwareDeploymentCampaign.STATE_PAUSED:
            raise SoftwareCampaignError('campaign_not_resumable', 409)
        campaign.state = SoftwareDeploymentCampaign.STATE_RUNNING
        campaign.paused_at = None
        campaign.save(update_fields=['state', 'paused_at'])
        _audit_campaign(campaign, actor.get_username(), 'software_campaign.resumed', reason)
        for target in campaign.targets.select_for_update(of=('self',)).select_related('endpoint').filter(state__in=[
                SoftwareDeploymentTarget.STATE_READY, SoftwareDeploymentTarget.STATE_WAITING_ONLINE,
                SoftwareDeploymentTarget.STATE_WAITING_CONFLICT, SoftwareDeploymentTarget.STATE_RETRY_WAIT]):
            endpoint = target.endpoint
            if not _campaign_binding_current(campaign, target, endpoint):
                _set_target(target, SoftwareDeploymentTarget.STATE_BLOCKED,
                            reason_code='resume_revalidation_failed', finish=True, now=now)
                continue
            if endpoint.status != AgentMachine.STATUS_ONLINE or not endpoint.last_seen_at or endpoint.last_seen_at < now - timedelta(minutes=15):
                _set_target(target, SoftwareDeploymentTarget.STATE_WAITING_ONLINE, reason_code='endpoint_offline', now=now)
            else:
                _set_target(target, SoftwareDeploymentTarget.STATE_READY, reason_code='', now=now)
    else:
        if campaign.state not in {SoftwareDeploymentCampaign.STATE_RUNNING, SoftwareDeploymentCampaign.STATE_SCHEDULED,
                                  SoftwareDeploymentCampaign.STATE_PAUSED}:
            raise SoftwareCampaignError('campaign_not_cancellable', 409)
        campaign.state = SoftwareDeploymentCampaign.STATE_CANCEL_REQUESTED
        campaign.save(update_fields=['state'])
        _audit_campaign(campaign, actor.get_username(), 'software_campaign.cancel_requested', reason)
        for target in campaign.targets.select_for_update(of=('self',)).select_related('current_job').filter(state=SoftwareDeploymentTarget.STATE_QUEUED):
            if _cancel_queued_target(target, now):
                attempt = target.attempts.filter(job_uuid_snapshot=target.current_job_id).first()
                if attempt:
                    attempt.outcome = 'cancelled'
                    attempt.reason_code = 'campaign_cancelled_before_dispatch'
                    attempt.reconciled_at = now
                    attempt.save(update_fields=['outcome', 'reason_code', 'reconciled_at'])
                target.current_job = None
                target.save(update_fields=['current_job', 'updated_at'])
                _set_target(target, SoftwareDeploymentTarget.STATE_CANCELLED,
                            reason_code='campaign_cancelled_before_dispatch', finish=True, now=now)
        for target in campaign.targets.select_for_update().filter(state__in=[
                SoftwareDeploymentTarget.STATE_READY, SoftwareDeploymentTarget.STATE_WAITING_ONLINE,
                SoftwareDeploymentTarget.STATE_WAITING_CONFLICT, SoftwareDeploymentTarget.STATE_RETRY_WAIT]):
            _set_target(target, SoftwareDeploymentTarget.STATE_CANCELLED,
                        reason_code='campaign_cancelled_before_dispatch', finish=True, now=now)
        _finish_campaign_if_done(campaign, now)
    return campaign
