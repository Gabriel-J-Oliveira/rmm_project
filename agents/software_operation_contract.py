"""Fail-closed contracts for versioned software AgentJobs and private artifacts."""
from __future__ import annotations

import hashlib
import re
import uuid
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.db import transaction
from django.utils import timezone

from config.authz import has_homologated_operations_access, is_nightowl_technical_user
from .internal_jobs import SOFTWARE_OPERATION_CAPABILITIES, internal_capability
from .models import AgentJob, AgentMachine, AuditEvent, SoftwarePackageOperation, SoftwarePackageRecord
from .lifecycle_jobs import job_contract_parameters
from .software_execution_profiles import (
    package_profile_binding_matches, operation_is_configured, versions_equivalent,
)
from .software_package_storage import open_private


OPERATION_CAPABILITIES = SOFTWARE_OPERATION_CAPABILITIES
EXE_OPERATION_CAPABILITIES = {
    'install': 'software_exe_install:1',
    'update': 'software_exe_update:1',
    'uninstall': 'software_exe_uninstall:1',
}


def operation_capability(package_type, operation):
    mapping = SOFTWARE_OPERATION_CAPABILITIES if package_type == SoftwarePackageRecord.TYPE_MSI else (
        EXE_OPERATION_CAPABILITIES if package_type == SoftwarePackageRecord.TYPE_EXE else {})
    return mapping.get(operation)


MULTI_EVIDENCE_PROFILE_CAPABILITY = 'software_operation_profile:3'


def profile_capability(profile):
    return MULTI_EVIDENCE_PROFILE_CAPABILITY if isinstance(profile, dict) and profile.get('schema_version') == 3 else ''
ACTIVE_STATES = (AgentJob.STATUS_QUEUED, AgentJob.STATUS_SENT, AgentJob.STATUS_RUNNING)
SOFTWARE_JOB_SCHEMA_VERSION = 2
SOFTWARE_OPERATION_PERMISSION = 'agents.execute_softwarepackageoperation'
HOMOLOGATED_OPERATIONS_PERMISSION = 'agents.use_homologated_operations'


def _software_operator_authorization(operator, *, campaign=False):
    if not operator or not operator.is_authenticated or not operator.is_active:
        return None
    if campaign:
        return SOFTWARE_OPERATION_PERMISSION if (
            is_nightowl_technical_user(operator)
            and (operator.is_superuser or operator.has_perm(SOFTWARE_OPERATION_PERMISSION))) else None
    if has_homologated_operations_access(operator):
        return HOMOLOGATED_OPERATIONS_PERMISSION
    return None


class SoftwareOperationBlocked(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _artifact_matches(package, *, handle=None):
    if not package.artifact_key or not package.sha256 or package.size_bytes is None:
        return False
    close_handle = handle is None
    if close_handle:
        try:
            handle = open_private(package.artifact_key)
        except (OSError, ValueError, ImproperlyConfigured):
            return False
        if handle is None:
            return False
    digest = hashlib.sha256()
    size = 0
    try:
        handle.seek(0)
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            size += len(chunk)
            digest.update(chunk)
        handle.seek(0)
    except (OSError, ValueError):
        return False
    finally:
        if close_handle:
            handle.close()
    return size == package.size_bytes and digest.hexdigest() == package.sha256


@transaction.atomic
def prepare_software_operation_snapshot(operator, endpoint_id, package_id, operation, request_id,
                                        *, _artifact_verified=False, _publisher_policy_snapshot=None,
                                        _campaign_authorized=False):
    """Validate a snapshot; a caller's outer transaction retains these row locks."""
    authorization = _software_operator_authorization(operator, campaign=_campaign_authorized)
    if not authorization:
        raise PermissionDenied('software_operation_forbidden')
    try:
        normalized_request_id = str(uuid.UUID(str(request_id)))
    except (ValueError, TypeError, AttributeError):
        raise SoftwareOperationBlocked('request_id_invalid') from None
    if operation not in OPERATION_CAPABILITIES:
        raise SoftwareOperationBlocked('operation_unsupported')
    endpoint = AgentMachine.objects.select_for_update().filter(pk=endpoint_id).first()
    package = SoftwarePackageRecord.objects.select_for_update().filter(pk=package_id).first()
    if endpoint is None or package is None:
        raise SoftwareOperationBlocked('target_not_found')
    if package.package_type not in {SoftwarePackageRecord.TYPE_MSI, SoftwarePackageRecord.TYPE_EXE}:
        raise SoftwareOperationBlocked('agent_executor_not_supported')
    if (package.package_type == SoftwarePackageRecord.TYPE_EXE
            and (not isinstance(package.execution_profile, dict)
                 or package.execution_profile.get('schema_version') not in {2, 3})):
        # Existing schema-1 EXE profiles remain readable and retain their audit
        # record, but require explicit reconfiguration/reapproval for the v2 executor.
        raise SoftwareOperationBlocked('exe_profile_reapproval_required')
    now = timezone.now()
    if (not endpoint.is_active or endpoint.has_terminal_lifecycle or not endpoint.machine_id
            or AgentMachine.objects.filter(machine_id__iexact=endpoint.machine_id).count() != 1):
        raise SoftwareOperationBlocked('endpoint_identity_invalid')
    if (endpoint.status != AgentMachine.STATUS_ONLINE or not endpoint.last_seen_at
            or endpoint.last_seen_at < now - timedelta(minutes=15)):
        raise SoftwareOperationBlocked('endpoint_offline')
    if (package.approval_status != SoftwarePackageRecord.STATUS_APPROVED
            or not package.approved_at or not package.approved_by_id):
        raise SoftwareOperationBlocked('package_not_approved')
    if (package.execution_profile_status != 'approved'
            or not package.execution_profile_approved_at
            or not package.execution_profile_approved_by_id
            or not package_profile_binding_matches(package)):
        raise SoftwareOperationBlocked('execution_profile_not_approved_for_artifact')
    if not operation_is_configured(package.execution_profile, operation):
        raise SoftwareOperationBlocked('operation_not_configured')
    try:
        from .software_publisher_policy import operation_policy_snapshot
        publisher_policy = operation_policy_snapshot(endpoint, package.package_type, operation)
    except ValueError as exc:
        raise SoftwareOperationBlocked(getattr(exc, 'code', str(exc))) from None
    if _publisher_policy_snapshot is not None:
        from .software_publisher_policy import operation_policy_snapshot_still_authorized
        if not operation_policy_snapshot_still_authorized(
                endpoint, _publisher_policy_snapshot, package.package_type, operation):
            raise SoftwareOperationBlocked('publisher_policy_snapshot_no_longer_authorized')
        # Campaign retries keep the scope approved at confirmation. A later
        # policy renewal may change sequence/hash, but cannot replace this pin set.
        publisher_policy = _publisher_policy_snapshot
    if not _artifact_verified and not _artifact_matches(package):
        raise SoftwareOperationBlocked('artifact_integrity_failed')
    if AgentJob.objects.filter(endpoint=endpoint, status__in=ACTIVE_STATES).exists():
        raise SoftwareOperationBlocked('endpoint_job_conflict')
    capability = operation_capability(package.package_type, operation)
    if not capability:
        raise SoftwareOperationBlocked('agent_executor_not_supported')
    if not internal_capability(endpoint, capability):
        raise SoftwareOperationBlocked('agent_capability_unconfirmed')
    required_profile_capability = profile_capability(package.execution_profile)
    if required_profile_capability and not internal_capability(endpoint, required_profile_capability):
        raise SoftwareOperationBlocked('agent_profile_capability_unconfirmed')

    # This complete snapshot is the input contract for the later materializer.
    # It carries no URL, command string, credential, or caller-controlled path.
    return {
        'schema_version': SOFTWARE_JOB_SCHEMA_VERSION,
        'operation': operation,
        'request_id': normalized_request_id,
        'endpoint': {'uuid': str(endpoint.pk), 'machine_id': endpoint.machine_id},
        'package': {
            'uuid': str(package.pk), 'package_type': package.package_type,
            'friendly_name': package.friendly_name,
            'version': package.version,
            'publisher': ((package.metadata.get('publisher', '').strip()[:255]
                           if isinstance(package.metadata.get('publisher', ''), str) else '')
                          if isinstance(package.metadata, dict) else ''),
            'approval_status': package.approval_status,
            'artifact_approved_at': package.approved_at.isoformat(),
            'artifact_approved_by': str(package.approved_by_id),
            'artifact_sha256': package.sha256, 'artifact_revision': package.artifact_revision,
            'size_bytes': package.size_bytes,
            'profile_revision': package.execution_profile_revision,
            'profile_sha256': package.execution_profile_sha256,
            'profile_status': package.execution_profile_status,
            'profile_approved_at': package.execution_profile_approved_at.isoformat(),
            'profile_approved_by': str(package.execution_profile_approved_by_id),
            'profile': package.execution_profile,
        },
        'operator': {
            'id': str(operator.pk), 'username': operator.get_username(),
            'authorization': authorization,
        },
        'publisher_policy': publisher_policy,
        'created_at': now.isoformat(),
    }


def software_operation_payload(operation_record):
    """Return the narrow agent envelope; never include a URL, path, or credential."""
    return {
        'schema_version': SOFTWARE_JOB_SCHEMA_VERSION,
        'operation_id': str(operation_record.pk),
        'operation': operation_record.operation,
        'request_id': str(operation_record.request_id),
        'package_uuid': str(operation_record.package_id),
        'artifact_sha256': operation_record.artifact_sha256,
        'artifact_revision': operation_record.artifact_revision,
        'profile_revision': operation_record.profile_revision,
        'profile_sha256': operation_record.profile_sha256,
    }


def _lock_global_software_operation_capacity():
    """Serialize all software-job admissions against campaign scheduler rounds."""
    from .models import SoftwareDeploymentSchedulerState

    try:
        limit = int(getattr(settings, 'NIGHTOWL_SOFTWARE_DEPLOYMENT_GLOBAL_CONCURRENCY', 25))
    except (TypeError, ValueError):
        raise ImproperlyConfigured('Invalid global software operation concurrency.') from None
    if not 1 <= limit <= 25:
        raise ImproperlyConfigured('Global software operation concurrency must be between 1 and 25.')
    SoftwareDeploymentSchedulerState.objects.get_or_create(key='fleet')
    return SoftwareDeploymentSchedulerState.objects.select_for_update().get(key='fleet'), limit


@transaction.atomic
def create_software_operation_job(operator, endpoint_id, package_id, operation, request_id,
                                  *, _publisher_policy_snapshot=None, _campaign_authorized=False):
    """Create one approved operation and its AgentJob atomically, behind the dispatch gate."""
    try:
        normalized_request_id = str(uuid.UUID(str(request_id)))
    except (ValueError, TypeError, AttributeError):
        raise SoftwareOperationBlocked('request_id_invalid') from None
    authorization = _software_operator_authorization(operator, campaign=_campaign_authorized)
    if not authorization:
        raise PermissionDenied('software_operation_forbidden')

    # Idempotency keys are global UUIDs. A replay for another intent is a conflict,
    # never a second job. This lookup also gives a stable answer after dispatch.
    existing = SoftwarePackageOperation.objects.select_related('job').filter(request_id=normalized_request_id).first()
    if existing:
        if (existing.endpoint_uuid_snapshot != uuid.UUID(str(endpoint_id))
                or existing.package_id != uuid.UUID(str(package_id))
                or existing.operation != operation or existing.operator_id != operator.pk):
            raise SoftwareOperationBlocked('request_id_conflict')
        return existing, False

    # The shared scheduler lock must come before endpoint locks. Campaign rounds
    # hold it while counting active jobs and admitting their bounded batch, so
    # individual requests cannot race past the same global concurrency ceiling.
    _capacity_lock, global_limit = _lock_global_software_operation_capacity()
    # Requests for the same endpoint then serialize before the second
    # idempotency lookup and active-job conflict check below.
    endpoint = AgentMachine.objects.select_for_update().get(pk=endpoint_id)
    existing = SoftwarePackageOperation.objects.select_related('job').filter(request_id=normalized_request_id).first()
    if existing:
        if (existing.endpoint_uuid_snapshot != endpoint.pk
                or existing.package_id != uuid.UUID(str(package_id))
                or existing.operation != operation or existing.operator_id != operator.pk):
            raise SoftwareOperationBlocked('request_id_conflict')
        return existing, False

    active_software_jobs = AgentJob.objects.filter(
        job_type=AgentJob.TYPE_INSTALL_SOFTWARE, status__in=ACTIVE_STATES,
    ).count()
    if active_software_jobs >= global_limit:
        raise SoftwareOperationBlocked('software_operation_global_capacity_reached')

    snapshot = prepare_software_operation_snapshot(
        operator, endpoint_id, package_id, operation, normalized_request_id,
        _publisher_policy_snapshot=_publisher_policy_snapshot,
        _campaign_authorized=_campaign_authorized,
    )
    package = SoftwarePackageRecord.objects.select_for_update().get(pk=package_id)
    operation_record = SoftwarePackageOperation.objects.create(
        request_id=normalized_request_id,
        endpoint=endpoint,
        endpoint_uuid_snapshot=endpoint.pk,
        machine_id_snapshot=endpoint.machine_id,
        package=package,
        operation=operation,
        artifact_sha256=package.sha256,
        artifact_revision=package.artifact_revision,
        profile_revision=package.execution_profile_revision,
        profile_sha256=package.execution_profile_sha256,
        operator=operator,
        authorization=authorization,
        snapshot=snapshot,
    )
    payload = software_operation_payload(operation_record)
    now = timezone.now()
    operation_timeout = None
    if package.package_type == SoftwarePackageRecord.TYPE_EXE:
        operation_timeout = package.execution_profile[operation]['timeout_seconds']
    lifetime = timedelta(minutes=15) if operation_timeout is None else timedelta(seconds=max(15 * 60, operation_timeout + 5 * 60))
    job = AgentJob.objects.create(
        endpoint=endpoint,
        job_type=AgentJob.TYPE_INSTALL_SOFTWARE,
        payload=payload,
        created_by=operator.get_username(),
        correlation_id=normalized_request_id,
        expires_at=now + lifetime,
        timeout_seconds=operation_timeout,
    )
    operation_record.job = job
    operation_record.save(update_fields=['job'])
    from .audit import create_audit_event
    event = create_audit_event(
        event_type='software_package.operation_queued',
        title='Operação de software autorizada',
        description='Operação tipada registrada para despacho autenticado do agente.',
        actor_type=AuditEvent.ACTOR_USER,
        actor_name=operator.get_username(),
        endpoint=endpoint,
        metadata={
            'operation_id': str(operation_record.pk), 'job_id': str(job.pk),
            'request_id': normalized_request_id, 'operation': operation,
            'package_uuid': str(package.pk), 'artifact_sha256': package.sha256,
            'artifact_revision': package.artifact_revision,
            'profile_revision': package.execution_profile_revision,
        },
    )
    if event is None:
        raise RuntimeError('software_operation_audit_unavailable')
    return operation_record, True


@transaction.atomic
def validate_software_operation_dispatch(job, *, endpoint=None, allow_dispatched=False):
    """Revalidate the operation; dispatch is queued-only, reads require a sent job."""
    from .internal_jobs import internal_capability, validate_internal_payload

    payload = validate_internal_payload(AgentJob.TYPE_INSTALL_SOFTWARE, job_contract_parameters(job))
    if payload.get('schema_version') != SOFTWARE_JOB_SCHEMA_VERSION:
        raise SoftwareOperationBlocked('software_operation_schema_invalid')
    record = SoftwarePackageOperation.objects.select_for_update().filter(
        pk=payload['operation_id'], job=job,
    ).first()
    if record is None:
        raise SoftwareOperationBlocked('software_operation_snapshot_missing')
    target_ref = endpoint or job.endpoint
    target = AgentMachine.objects.select_for_update().filter(pk=target_ref.pk).first() if target_ref else None
    package = SoftwarePackageRecord.objects.select_for_update().filter(pk=record.package_id).first()
    from django.contrib.auth import get_user_model
    operator = get_user_model().objects.select_for_update().filter(pk=record.operator_id).first()
    if package is None:
        raise SoftwareOperationBlocked('software_package_missing')
    record.package = package
    record.operator = operator
    if (target is None or record.endpoint_id != target.pk
            or record.endpoint_uuid_snapshot != target.pk
            or record.machine_id_snapshot != target.machine_id
            or not target.machine_id
            or AgentMachine.objects.filter(machine_id__iexact=target.machine_id).count() != 1
            or target.has_terminal_lifecycle or not target.is_active):
        raise SoftwareOperationBlocked('endpoint_identity_invalid')
    if target.status != AgentMachine.STATUS_ONLINE or not target.last_seen_at \
            or target.last_seen_at < timezone.now() - timedelta(minutes=15):
        raise SoftwareOperationBlocked('endpoint_offline')
    if job.expires_at and job.expires_at <= timezone.now():
        raise SoftwareOperationBlocked('software_operation_expired')
    if payload != software_operation_payload(record):
        raise SoftwareOperationBlocked('software_operation_payload_mismatch')
    snapshot = record.snapshot if isinstance(record.snapshot, dict) else {}
    if (snapshot.get('schema_version') != SOFTWARE_JOB_SCHEMA_VERSION
            or snapshot.get('request_id') != str(record.request_id)
            or snapshot.get('endpoint') != {'uuid': str(record.endpoint_uuid_snapshot),
                                             'machine_id': record.machine_id_snapshot}
            or snapshot.get('package', {}).get('uuid') != str(record.package_id)
            or snapshot.get('operator', {}).get('id') != str(record.operator_id)
            or snapshot.get('operator', {}).get('authorization') != record.authorization):
        raise SoftwareOperationBlocked('software_operation_snapshot_invalid')

    package = record.package
    try:
        from .software_publisher_policy import operation_policy_snapshot_still_authorized
        publisher_policy_still_authorized = operation_policy_snapshot_still_authorized(
            target, snapshot.get('publisher_policy', {'mode': 'legacy'}),
            package.package_type, record.operation,
        )
    except ValueError as exc:
        raise SoftwareOperationBlocked(getattr(exc, 'code', str(exc))) from None
    if not publisher_policy_still_authorized:
        raise SoftwareOperationBlocked('publisher_policy_changed')
    if (package.approval_status != SoftwarePackageRecord.STATUS_APPROVED
            or not package.approved_at or not package.approved_by_id
            or package.approved_at.isoformat() != record.snapshot.get('package', {}).get('artifact_approved_at')
            or str(package.approved_by_id) != record.snapshot.get('package', {}).get('artifact_approved_by')
            or package.execution_profile_status != 'approved'
            or not package.execution_profile_approved_at or not package.execution_profile_approved_by_id
            or package.execution_profile_approved_at.isoformat() != record.snapshot.get('package', {}).get('profile_approved_at')
            or str(package.execution_profile_approved_by_id) != record.snapshot.get('package', {}).get('profile_approved_by')
            or not package_profile_binding_matches(package)
            or package.sha256 != record.artifact_sha256
            or ('size_bytes' in record.snapshot.get('package', {})
                and package.size_bytes != record.snapshot['package'].get('size_bytes'))
            or package.artifact_revision != record.artifact_revision
            or package.execution_profile_revision != record.profile_revision
            or package.execution_profile_sha256 != record.profile_sha256
            or package.execution_profile != record.snapshot.get('package', {}).get('profile')
            or package.package_type not in {SoftwarePackageRecord.TYPE_MSI, SoftwarePackageRecord.TYPE_EXE}
            or (package.package_type == SoftwarePackageRecord.TYPE_EXE
                and (not isinstance(package.execution_profile, dict)
                     or package.execution_profile.get('schema_version') not in {2, 3}))
            or not operation_is_configured(package.execution_profile, record.operation)):
        raise SoftwareOperationBlocked('software_package_authorization_changed')
    # Feature flags gate creation of new remote executions. Once a job was
    # actually sent, the agent still needs its immutable profile/artifact to
    # finish that authorized operation even if an operator disables dispatch
    # while the job is in flight. Identity, approval, publisher, permissions,
    # expiry, and conflict checks below remain mandatory for both paths.
    if (not allow_dispatched
            and not getattr(settings, 'NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED', False)):
        raise SoftwareOperationBlocked('software_dispatch_not_enabled')
    # Campaign jobs are only dispatchable while their confirmed campaign is
    # actively running. This closes the gap where a queued job could be pulled
    # after an operator paused or cancelled the campaign.
    from .models import SoftwareDeploymentAttempt
    campaign_attempt = SoftwareDeploymentAttempt.objects.select_related('target__campaign').filter(job=job).first()
    if campaign_attempt:
        target_ref = campaign_attempt.target
        campaign = target_ref.campaign
        if not allow_dispatched and campaign.state == 'paused':
            raise SoftwareOperationBlocked('software_campaign_paused')
        if not allow_dispatched and campaign.state in {'cancel_requested', 'cancelled'}:
            raise SoftwareOperationBlocked('software_campaign_cancelled')
        campaign_state_valid = (
            # Pull commits the AgentJob before the campaign scheduler gets a
            # chance to reconcile the target row. A genuinely dispatched job
            # may therefore still have a queued target briefly. Pausing or
            # cancelling a campaign after pull must not revoke access needed
            # by that already-sent operation.
            target_ref.state in {'queued', 'sent', 'running'}
            and job.status in {AgentJob.STATUS_SENT, AgentJob.STATUS_RUNNING}
            and bool(job.dispatched_at)
            and campaign.state in {'running', 'paused', 'cancel_requested'}
        ) if allow_dispatched else (
            target_ref.state == 'queued'
            and job.status == AgentJob.STATUS_QUEUED
            and not job.dispatched_at
        )
        if ((not allow_dispatched and
             (not getattr(settings, 'NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_ENABLED', False)
              or not getattr(settings, 'NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DISPATCH_ENABLED', False)))
                or (campaign.state != 'running' if not allow_dispatched else
                    campaign.state not in {'running', 'paused', 'cancel_requested'})
                or campaign.scheduled_at > timezone.now()
                or not campaign_state_valid
                or target_ref.current_job_id != job.pk
                or target_ref.endpoint_uuid_snapshot != target.pk
                or target_ref.machine_id_snapshot != target.machine_id):
            raise SoftwareOperationBlocked('software_campaign_dispatch_not_authorized')
    if not _artifact_matches(package):
        raise SoftwareOperationBlocked('artifact_integrity_failed')
    if AgentJob.objects.filter(endpoint=target, status__in=ACTIVE_STATES).exclude(pk=job.pk).exists():
        raise SoftwareOperationBlocked('endpoint_job_conflict')
    currently_authorized = (has_homologated_operations_access(operator)
                            if record.authorization == HOMOLOGATED_OPERATIONS_PERMISSION else
                            bool(operator and operator.is_active and is_nightowl_technical_user(operator)
                                 and (operator.is_superuser or operator.has_perm(record.authorization))))
    if not currently_authorized:
        raise SoftwareOperationBlocked('software_operation_authorization_revoked')
    capability = operation_capability(package.package_type, record.operation)
    if not capability or not internal_capability(target, capability):
        raise SoftwareOperationBlocked('agent_capability_unconfirmed')
    required_profile_capability = profile_capability(package.execution_profile)
    if required_profile_capability and not internal_capability(target, required_profile_capability):
        raise SoftwareOperationBlocked('agent_profile_capability_unconfirmed')
    if package.package_type == SoftwarePackageRecord.TYPE_EXE:
        configured_timeout = package.execution_profile[record.operation]['timeout_seconds']
        if job.timeout_seconds != configured_timeout:
            raise SoftwareOperationBlocked('software_operation_timeout_mismatch')
    return record


@transaction.atomic
def validate_software_operation_download(machine, job_id):
    """Resolve a job artifact only for its authenticated endpoint and exact snapshot."""
    from .internal_jobs import validate_internal_payload

    job = AgentJob.objects.select_for_update().select_related('endpoint').filter(
        pk=job_id, endpoint=machine, job_type=AgentJob.TYPE_INSTALL_SOFTWARE,
        status__in=(AgentJob.STATUS_SENT, AgentJob.STATUS_RUNNING),
    ).first()
    if job is None:
        raise SoftwareOperationBlocked('software_operation_not_found')
    machine = AgentMachine.objects.select_for_update().get(pk=machine.pk)
    record = SoftwarePackageOperation.objects.select_for_update().select_related('package').filter(job=job).first()
    if record is None:
        raise SoftwareOperationBlocked('software_operation_not_found')
    # Lock the current artifact row until the response opens its file handle.
    SoftwarePackageRecord.objects.select_for_update().get(pk=record.package_id)
    handle = None
    try:
        handle = open_private(record.package.artifact_key)
        if handle is None:
            raise SoftwareOperationBlocked('artifact_unavailable')
        record = validate_software_operation_dispatch(job, endpoint=machine, allow_dispatched=True)
        if not _artifact_matches(record.package, handle=handle):
            raise SoftwareOperationBlocked('artifact_integrity_failed')
        contract_payload = job_contract_parameters(job)
        if not isinstance(job.payload, dict) or validate_internal_payload(job.job_type, contract_payload) != contract_payload:
            raise SoftwareOperationBlocked('software_operation_payload_invalid')
        return job, record, record.package, handle
    except Exception:
        if handle is not None and not handle.closed:
            handle.close()
        raise


@transaction.atomic
def validate_software_operation_profile(machine, job_id):
    """Resolve an immutable execution profile only for its dispatched endpoint job."""
    from .internal_jobs import validate_internal_payload

    job = AgentJob.objects.select_for_update().select_related('endpoint').filter(
        pk=job_id, endpoint=machine, job_type=AgentJob.TYPE_INSTALL_SOFTWARE,
        status__in=(AgentJob.STATUS_SENT, AgentJob.STATUS_RUNNING),
    ).first()
    if job is None:
        raise SoftwareOperationBlocked('software_operation_not_found')
    machine = AgentMachine.objects.select_for_update().get(pk=machine.pk)
    record = SoftwarePackageOperation.objects.select_for_update().select_related('package').filter(job=job).first()
    if record is None:
        raise SoftwareOperationBlocked('software_operation_not_found')
    record = validate_software_operation_dispatch(job, endpoint=machine, allow_dispatched=True)
    contract_payload = job_contract_parameters(job)
    if not isinstance(job.payload, dict) or validate_internal_payload(job.job_type, contract_payload) != contract_payload:
        raise SoftwareOperationBlocked('software_operation_payload_invalid')
    package_snapshot = record.snapshot.get('package', {}) if isinstance(record.snapshot, dict) else {}
    profile = package_snapshot.get('profile')
    if not isinstance(profile, dict):
        raise SoftwareOperationBlocked('software_operation_profile_missing')
    package_type = package_snapshot.get('package_type')
    detection = profile.get('detection', {})
    expected_version = profile.get('expected_version')
    if (package_type not in {SoftwarePackageRecord.TYPE_MSI, SoftwarePackageRecord.TYPE_EXE}
            or not isinstance(expected_version, str)
            or (package_snapshot.get('size_bytes', record.package.size_bytes) is None)
            or not operation_is_configured(profile, record.operation)):
        raise SoftwareOperationBlocked('software_operation_profile_invalid')
    if profile.get('schema_version') == 3:
        if (not isinstance(detection, dict) or detection.get('mode') != 'all'
                or not isinstance(detection.get('checks'), list) or not detection['checks']):
            raise SoftwareOperationBlocked('software_operation_profile_invalid')
        product_code = ''
    elif package_type == SoftwarePackageRecord.TYPE_MSI:
        product_code = detection.get('product_code')
        if detection.get('method') != 'msi_product_code' or not isinstance(product_code, str):
            raise SoftwareOperationBlocked('software_operation_profile_invalid')
    else:
        if profile.get('schema_version') != 2 or detection.get('method') not in {
                'registry_value', 'file_version', 'windows_service'}:
            raise SoftwareOperationBlocked('software_operation_profile_invalid')
        product_code = ''
    return job, record, {
        'schema_version': SOFTWARE_JOB_SCHEMA_VERSION,
        'operation_id': str(record.pk), 'operation': record.operation,
        'request_id': str(record.request_id), 'package_uuid': str(record.package_id),
        'artifact_sha256': record.artifact_sha256,
        'artifact_revision': record.artifact_revision,
        'profile_revision': record.profile_revision, 'profile_sha256': record.profile_sha256,
        'size_bytes': package_snapshot.get('size_bytes', record.package.size_bytes),
        'package_type': package_type, 'product_code': product_code,
        'expected_version': expected_version, 'profile': profile,
        'machine_id': record.machine_id_snapshot,
    }


def validate_software_operation_completion(job, result):
    """Accept completed status only with a strict, versioned installed-state proof."""
    if not isinstance(result, dict) or result.get('machine_id') != job.endpoint.machine_id \
            or result.get('output_truncated'):
        raise ValueError('software_operation_identity_invalid')
    # JobExecutor.LimitResult serializes this exact envelope. agent_version is
    # metadata from the authenticated agent, not part of the operation proof,
    # but it must be accepted and bounded rather than silently stripping it.
    if set(result) != {'machine_id', 'output', 'output_truncated', 'agent_version'}:
        raise ValueError('software_operation_result_fields_invalid')
    agent_version = result.get('agent_version')
    if (not isinstance(agent_version, str) or not agent_version or len(agent_version) > 50
            or any(ord(char) < 32 or ord(char) == 127 for char in agent_version)):
        raise ValueError('software_operation_agent_version_invalid')
    payload = job.payload if isinstance(job.payload, dict) else {}
    output = result.get('output')
    fields = {
        'schema_version', 'operation_id', 'operation', 'request_id', 'package_uuid',
        'artifact_sha256', 'artifact_revision', 'profile_revision', 'profile_sha256',
        'phase', 'verified', 'success', 'exit_code', 'reboot_pending', 'evidence',
    }
    if not isinstance(output, dict) or set(output) != fields:
        raise ValueError('software_operation_confirmation_invalid')
    for key in ('schema_version', 'operation_id', 'operation', 'request_id', 'package_uuid',
                'artifact_sha256', 'artifact_revision', 'profile_revision', 'profile_sha256'):
        if output.get(key) != payload.get(key):
            raise ValueError('software_operation_confirmation_mismatch')
    if (type(output.get('schema_version')) is not int or output['schema_version'] != SOFTWARE_JOB_SCHEMA_VERSION
            or output.get('phase') != 'verified' or output.get('verified') is not True
            or output.get('success') is not True or type(output.get('exit_code')) is not int
            or not 0 <= output['exit_code'] <= 65535 or type(output.get('reboot_pending')) is not bool):
        raise ValueError('software_operation_confirmation_invalid')
    try:
        operation_record = job.software_operation
    except SoftwarePackageOperation.DoesNotExist:
        raise ValueError('software_operation_snapshot_missing') from None
    if (payload != software_operation_payload(operation_record)
            or operation_record.endpoint_uuid_snapshot != job.endpoint_id
            or operation_record.machine_id_snapshot != job.endpoint.machine_id):
        raise ValueError('software_operation_snapshot_mismatch')
    profile = operation_record.snapshot.get('package', {}).get('profile', {})
    evidence = output.get('evidence')
    if profile.get('schema_version') == 3:
        _validate_multi_detection_completion(operation_record, output, evidence, profile)
        return
    if not isinstance(evidence, dict):
        raise ValueError('software_operation_evidence_invalid')
    if operation_record.package.package_type == SoftwarePackageRecord.TYPE_MSI:
        if (set(evidence) != {'method', 'product_code', 'version', 'installed'}
                or evidence.get('method') != 'msi_product_code'
                or type(evidence.get('installed')) is not bool
                or not isinstance(evidence.get('product_code'), str)
                or not isinstance(evidence.get('version'), str) or len(evidence['version']) > 120
                or output['exit_code'] not in (0, 3010)
                or output['reboot_pending'] != (output['exit_code'] == 3010)):
            raise ValueError('software_operation_evidence_invalid')
        expected_product_code = profile.get('detection', {}).get('product_code')
        if evidence.get('product_code', '').casefold() != str(expected_product_code or '').casefold():
            raise ValueError('software_operation_evidence_mismatch')
        expected_version = profile.get('expected_version', '')
        valid_state = (evidence['installed'] is False and evidence['version'] == '') if operation_record.operation == 'uninstall' else (
            evidence['installed'] is True and (versions_equivalent(evidence['version'], expected_version)
                                               if expected_version else True))
        if not valid_state:
            raise ValueError('software_operation_evidence_mismatch')
        return
    if operation_record.package.package_type != SoftwarePackageRecord.TYPE_EXE or profile.get('schema_version') != 2:
        raise ValueError('software_operation_snapshot_invalid')
    if (set(evidence) != {'method', 'identity', 'state', 'version', 'installed'}
            or type(evidence.get('installed')) is not bool
            or not all(isinstance(evidence.get(key), str) for key in ('method', 'identity', 'state', 'version'))
            or len(evidence['identity']) > 512 or len(evidence['state']) > 32 or len(evidence['version']) > 120):
        raise ValueError('software_operation_evidence_invalid')
    detection = profile.get('detection', {})
    operation_profile = profile.get(operation_record.operation, {})
    accepted = operation_profile.get('accepted_exit_codes', [])
    reboot_codes = operation_profile.get('reboot_exit_codes', [])
    if (evidence['method'] != detection.get('method')
            or evidence['identity'] != _exe_detection_identity(detection)
            or output['exit_code'] not in accepted
            or output['reboot_pending'] != (output['exit_code'] in reboot_codes)):
        raise ValueError('software_operation_evidence_mismatch')
    if operation_record.operation == 'uninstall':
        valid_state = evidence['installed'] is False and evidence['state'] == 'absent' and evidence['version'] == ''
    elif detection.get('method') == 'windows_service':
        expected_status = detection.get('expected_status', 'any')
        valid_state = (evidence['installed'] is True and evidence['state'] in {'running', 'stopped'}
                       and (expected_status == 'any' or evidence['state'] == expected_status))
    else:
        expected_version = profile.get('expected_version', '')
        valid_state = (evidence['installed'] is True and evidence['state'] == 'present'
                       and (versions_equivalent(evidence['version'], expected_version)
                            if expected_version else evidence['version'] == ''))
    if not valid_state:
        raise ValueError('software_operation_evidence_mismatch')


def _exe_detection_identity(detection):
    if not isinstance(detection, dict):
        return ''
    method = detection.get('method')
    if method == 'registry_value':
        return '/'.join((detection.get('hive', ''), detection.get('view', ''),
                         detection.get('key', ''), detection.get('value_name', '')))
    if method == 'file_version':
        return detection.get('path', '')
    if method == 'windows_service':
        return detection.get('service_name', '')
    if method == 'msi_product_code':
        try:
            return str(uuid.UUID(str(detection.get('product_code', '')).strip('{}'))).upper()
        except (ValueError, TypeError, AttributeError):
            return ''
    if method == 'registry_uninstall':
        return '/'.join(('HKLM', 'registry64', detection.get('registry_key', ''), detection.get('display_name', '')))
    return ''


def _validate_multi_detection_completion(operation_record, output, evidence, profile):
    checks = profile.get('detection', {}).get('checks', [])
    if not isinstance(checks, list) or not 1 <= len(checks) <= 4 or not isinstance(evidence, list) or len(evidence) != len(checks):
        raise ValueError('software_operation_evidence_invalid')
    operation = operation_record.operation
    operation_profile = profile.get(operation) or {}
    accepted = operation_profile.get('accepted_exit_codes', [0, 3010])
    reboot_codes = operation_profile.get('reboot_exit_codes', [3010] if 3010 in accepted else [])
    if output['exit_code'] not in accepted or output['reboot_pending'] != (output['exit_code'] in reboot_codes):
        raise ValueError('software_operation_evidence_mismatch')
    expected_version = profile.get('expected_version', '')
    version_checks = {'registry_value', 'registry_uninstall', 'file_version'}
    for configured, actual in zip(checks, evidence):
        if (not isinstance(actual, dict)
                or set(actual) != {'method', 'identity', 'state', 'version', 'installed'}
                or not all(isinstance(actual.get(key), str) for key in ('method', 'identity', 'state', 'version'))
                or type(actual.get('installed')) is not bool
                or len(actual['identity']) > 512 or len(actual['state']) > 32 or len(actual['version']) > 120
                or actual['method'] != configured.get('method')
                or actual['identity'] != _exe_detection_identity(configured)):
            raise ValueError('software_operation_evidence_mismatch')
        if operation == 'uninstall':
            valid = actual['installed'] is False and actual['state'] == 'absent' and actual['version'] == ''
        else:
            if configured.get('method') == 'windows_service':
                expected_status = configured.get('expected_status', 'any')
                present = (actual['installed'] is True and actual['state'] in {'running', 'stopped'}
                           and (expected_status == 'any' or actual['state'] == expected_status))
            else:
                present = actual['installed'] is True and actual['state'] == 'present'
            if present and configured.get('method') in version_checks and expected_version:
                present = versions_equivalent(actual['version'], expected_version)
            valid = present
        if not valid:
            raise ValueError('software_operation_evidence_mismatch')


def _failure_evidence_valid(job, evidence, *, phase='', error_code=''):
    if not isinstance(evidence, (dict, list)):
        return False
    try:
        operation = job.software_operation
    except (AttributeError, SoftwarePackageOperation.DoesNotExist):
        if isinstance(evidence, list):
            return False
        return set(evidence) == {'method', 'product_code', 'version', 'installed'} and evidence == {
            'method': 'msi_product_code', 'product_code': '', 'version': '', 'installed': False}
    profile = operation.snapshot.get('package', {}).get('profile', {})
    detection = profile.get('detection', {}) if isinstance(profile, dict) else {}
    if (phase == 'verification' and error_code == 'SOFTWARE_INSTALLED_STATE_UNCONFIRMED'
            and profile.get('schema_version') == 3 and isinstance(detection, dict)):
        checks = detection.get('checks')
        if not isinstance(checks, list) or not 1 <= len(checks) <= 4 or not isinstance(evidence, list) or len(evidence) != len(checks):
            return False
        for configured, actual in zip(checks, evidence):
            if (not isinstance(actual, dict)
                    or set(actual) != {'method', 'identity', 'state', 'version', 'installed'}
                    or actual.get('method') != configured.get('method')
                    or actual.get('identity') != _exe_detection_identity(configured)
                    or actual.get('state') not in {'unknown', 'absent', 'present', 'running', 'stopped', 'pending'}
                    or (actual.get('installed') is not None and type(actual.get('installed')) is not bool)
                    or not isinstance(actual.get('version'), str) or len(actual['version']) > 120):
                return False
        return True
    if not isinstance(evidence, dict):
        return False
    if operation.package.package_type == SoftwarePackageRecord.TYPE_MSI:
        return set(evidence) == {'method', 'product_code', 'version', 'installed'} and evidence == {
            'method': 'msi_product_code', 'product_code': '', 'version': '', 'installed': False}
    if (phase == 'verification' and error_code == 'SOFTWARE_INSTALLED_STATE_UNCONFIRMED'
            and isinstance(detection, dict)
            and set(evidence) == {'method', 'identity', 'state', 'version', 'installed'}):
        state = evidence.get('state')
        installed = evidence.get('installed')
        return (evidence.get('method') == detection.get('method')
                and evidence.get('identity') == _exe_detection_identity(detection)
                and isinstance(evidence.get('version'), str) and len(evidence['version']) <= 120
                and ((state == 'unknown' and installed is None)
                     or (state == 'absent' and installed is False)
                     or (state in {'present', 'running', 'stopped', 'pending'} and installed is True)))
    return (set(evidence) == {'method', 'identity', 'state', 'version', 'installed'} and evidence == {
        'method': 'exe', 'identity': '', 'state': 'unknown', 'version': '', 'installed': False}
        or set(evidence) == {'method', 'product_code', 'version', 'installed'} and evidence == {
            'method': 'msi_product_code', 'product_code': '', 'version': '', 'installed': False})


def validate_software_operation_failure(job, result):
    """Validate the agent's serialized failure envelope and return its stable error code."""
    if not isinstance(result, dict) or result.get('machine_id') != job.endpoint.machine_id:
        raise ValueError('software_operation_identity_invalid')
    agent_version = result.get('agent_version')
    if (not isinstance(agent_version, str) or not agent_version or len(agent_version) > 50
            or any(ord(char) < 32 or ord(char) == 127 for char in agent_version)):
        raise ValueError('software_operation_agent_version_invalid')

    output = result.get('output')
    if set(result) == {'machine_id', 'output', 'output_truncated', 'agent_version'}:
        if result.get('output_truncated') is not False or not isinstance(output, dict):
            raise ValueError('software_operation_result_fields_invalid')
        if set(output) == {'schema_version', 'operation_id', 'operation', 'request_id', 'package_uuid',
                           'artifact_sha256', 'artifact_revision', 'profile_revision', 'profile_sha256',
                           'phase', 'verified', 'success', 'error_code', 'exit_code', 'reboot_pending', 'evidence'}:
            payload = job.payload if isinstance(job.payload, dict) else {}
            for key in ('schema_version', 'operation_id', 'operation', 'request_id', 'package_uuid',
                        'artifact_sha256', 'artifact_revision', 'profile_revision', 'profile_sha256'):
                if output.get(key) != payload.get(key):
                    raise ValueError('software_operation_confirmation_mismatch')
            if (type(output.get('schema_version')) is not int or output['schema_version'] != SOFTWARE_JOB_SCHEMA_VERSION
                    or output.get('verified') is not False or output.get('success') is not False
                    or not isinstance(output.get('phase'), str) or output['phase'] not in {
                        'profile', 'download', 'signature', 'precondition', 'msiexec', 'exe',
                        'uninstall_signature', 'verification'
                    }
                    or type(output.get('exit_code')) is not int or output['exit_code'] < 0
                    or type(output.get('reboot_pending')) is not bool
                    or not _failure_evidence_valid(job, output.get('evidence'),
                                                   phase=output.get('phase'), error_code=output.get('error_code'))):
                raise ValueError('software_operation_failure_invalid')
            error_code = output.get('error_code')
        elif set(output) in (
            {'type', 'error_code', 'phase'},
            {'type', 'error_code', 'machine_id'},
        ):
            if output.get('type') != 'install_software':
                raise ValueError('software_operation_failure_invalid')
            if 'machine_id' in output and output['machine_id'] != job.endpoint.machine_id:
                raise ValueError('software_operation_identity_invalid')
            error_code = output.get('error_code')
        else:
            raise ValueError('software_operation_failure_invalid')
    elif set(result) == {'type', 'error_code', 'message', 'output', 'agent_version', 'machine_id'}:
        # JobExecutionPolicy may reject a v2 job before LimitResult is called.
        if (result.get('type') != 'install_software' or not isinstance(result.get('message'), str)
                or len(result['message']) > 1000):
            raise ValueError('software_operation_failure_invalid')
        error_code = result.get('error_code')
    else:
        raise ValueError('software_operation_result_fields_invalid')

    if not isinstance(error_code, str) or not re.fullmatch(r'[A-Z][A-Z0-9_]{0,79}', error_code, re.ASCII):
        raise ValueError('software_operation_error_code_invalid')
    return error_code
