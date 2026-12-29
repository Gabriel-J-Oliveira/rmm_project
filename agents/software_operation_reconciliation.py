"""Audited reconciliation of inconclusive manual software operations."""
from __future__ import annotations

import hashlib
import json
import ntpath

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from config.authz import has_homologated_operations_access
from .audit import create_audit_event
from .models import (
    AgentJob, AgentMachine, AuditEvent, InventorySnapshot, SoftwareOperationReconciliation,
    SoftwarePackageOperation, SoftwarePackageRecord,
)
from .software_execution_profiles import versions_equivalent


class SoftwareReconciliationBlocked(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _timestamp_after(value, reference):
    if not isinstance(value, str):
        return False
    parsed = parse_datetime(value)
    if parsed is None:
        return False
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed >= reference


def _complete_software_inventory(snapshot, machine_id, finished_at):
    raw = snapshot.raw_payload if isinstance(snapshot.raw_payload, dict) else {}
    if raw.get('machine_id') != machine_id:
        return None
    source = raw.get('snapshot_source')
    if source == 'heartbeat':
        provenance = raw.get('heartbeat_inventory')
        if not isinstance(provenance, dict):
            return None
        observed = provenance.get('observed_fields', [])
        unknown = provenance.get('unknown_fields', [])
        inherited = provenance.get('inherited', {})
        if (not isinstance(observed, list) or 'installed_software' not in observed
                or 'installed_software' in unknown or 'installed_software' in inherited
                or not _timestamp_after(provenance.get('observed_at'), finished_at)):
            return None
        return snapshot.installed_software, 'authenticated_heartbeat'
    if source == 'collection':
        observations = raw.get('inventory_observations')
        collections = raw.get('collections')
        observation = observations.get('software') if isinstance(observations, dict) else None
        section = collections.get('software') if isinstance(collections, dict) else None
        if (not isinstance(observation, dict) or observation.get('status') != 'available'
                or not isinstance(section, dict)
                or not _timestamp_after(section.get('collected_at'), finished_at)
                or not _timestamp_after(observation.get('last_success_at'), finished_at)):
            return None
        items = section.get('installed_software')
        if not isinstance(items, list):
            return None
        return items, 'authenticated_software_collection'
    return None


def _inventory_rows(items):
    if not isinstance(items, list):
        return None
    rows = []
    for item in items:
        if not isinstance(item, dict):
            return None
        name = item.get('name') or item.get('display_name') or item.get('product_name')
        version = item.get('version', '')
        publisher = item.get('publisher', '')
        install_location = item.get('install_location', '')
        if (not isinstance(name, str) or not name.strip()
                or not isinstance(version, str) or len(version) > 120
                or not isinstance(publisher, str) or len(publisher) > 255
                or not isinstance(install_location, str) or len(install_location) > 1024):
            return None
        rows.append({
            'name': name.strip(), 'version': version, 'publisher': publisher.strip(),
            'install_location': install_location.strip(),
        })
    return rows


def _expected_publisher(package):
    metadata = package.metadata if isinstance(package.metadata, dict) else {}
    publisher = metadata.get('publisher')
    if not isinstance(publisher, str):
        return ''
    return publisher.strip()


def _profile_detection_directory(profile):
    detection = profile.get('detection') if isinstance(profile, dict) else None
    if not isinstance(detection, dict) or detection.get('method') != 'file_version':
        return ''
    path = detection.get('path')
    if not isinstance(path, str) or not path.strip():
        return ''
    path = path.strip().replace('/', '\\')
    roots = {
        '%programfiles(x86)%': r'C:\Program Files (x86)',
        '%programfiles%': r'C:\Program Files',
        '%programw6432%': r'C:\Program Files',
    }
    for token, root in roots.items():
        if path.casefold().startswith(token):
            path = root + path[len(token):]
            break
    if '%' in path:
        return ''
    directory = ntpath.dirname(path)
    if not ntpath.isabs(directory):
        return ''
    return ntpath.normcase(ntpath.normpath(directory)).rstrip('\\')


def _legacy_profile_path_matches(rows, profile):
    directory = _profile_detection_directory(profile)
    if not directory:
        return []
    return [row for row in rows if row['install_location'] and
            ntpath.normcase(ntpath.normpath(row['install_location'].replace('/', '\\'))).rstrip('\\') == directory]


def _reconciliation_evidence(operation, snapshot, rows, source):
    package = operation.package
    package_snapshot = operation.snapshot.get('package', {})
    package_name = str(package_snapshot.get('friendly_name') or package.friendly_name).strip()
    expected_publisher = package_snapshot.get('publisher')
    if not isinstance(expected_publisher, str):
        expected_publisher = _expected_publisher(package)
    expected_publisher = expected_publisher.strip()
    profile = package_snapshot.get('profile', {})
    expected_version = profile.get('expected_version', '') if isinstance(profile, dict) else ''
    if operation.operation == 'update' and not expected_version:
        raise SoftwareReconciliationBlocked('software_reconciliation_target_version_unknown')
    if expected_publisher and package_name:
        named = [row for row in rows if row['name'].casefold() == package_name.casefold()]
        mismatched_publishers = [row for row in named if row['publisher'].casefold() != expected_publisher.casefold()]
        if mismatched_publishers:
            raise SoftwareReconciliationBlocked('software_reconciliation_publisher_conflict')
        matches = [row for row in named if row['publisher'].casefold() == expected_publisher.casefold()]
        identity_method = 'package_name_and_publisher'
    else:
        # Legacy approved packages may not have frozen a publisher or friendly
        # name. A frozen file-version detector plus its exact installed directory
        # is a narrower identity proof than matching an unpinned display name.
        if (not _profile_detection_directory(profile)
                or (operation.operation in {'install', 'update'} and not expected_version)):
            raise SoftwareReconciliationBlocked('software_reconciliation_identity_insufficient')
        matches = _legacy_profile_path_matches(rows, profile)
        identity_method = 'frozen_file_version_install_location'
    if len(matches) > 1:
        raise SoftwareReconciliationBlocked('software_reconciliation_identity_ambiguous')
    row = matches[0] if matches else None
    if row is None:
        reached = operation.operation == 'uninstall'
        observed = {'identity': package_name, 'present': False, 'version': '', 'publisher': expected_publisher}
    else:
        if expected_version and not row['version']:
            raise SoftwareReconciliationBlocked('software_reconciliation_version_unknown')
        reached = operation.operation == 'uninstall'
        if operation.operation in {'install', 'update'}:
            reached = not expected_version or versions_equivalent(row['version'], expected_version)
        observed = {'identity': row['name'], 'present': True, 'version': row['version'], 'publisher': row['publisher']}
    return {
        'source': source,
        'inventory_snapshot_id': str(snapshot.pk),
        'inventory_received_at': snapshot.received_at.isoformat(),
        'endpoint_uuid': str(operation.endpoint_uuid_snapshot),
        'machine_id': operation.machine_id_snapshot,
        'package_uuid': str(package.pk),
        'package_name': package_name,
        'package_version': expected_version,
        'operation': operation.operation,
        'identity_method': identity_method,
        'observed': observed,
    }, reached


@transaction.atomic
def reconcile_software_operation(operator, operation_id):
    """Record an idempotent operator decision only from a complete post-job inventory."""
    if not has_homologated_operations_access(operator):
        raise PermissionDenied('software_operation_reconciliation_forbidden')
    operation = SoftwarePackageOperation.objects.select_for_update().filter(pk=operation_id).first()
    if operation is None or operation.job_id is None:
        raise SoftwareReconciliationBlocked('software_operation_not_found')
    package = SoftwarePackageRecord.objects.select_for_update().filter(pk=operation.package_id).first()
    if package is None:
        raise SoftwareReconciliationBlocked('software_operation_not_found')
    operation.package = package
    if (package.sha256 != operation.artifact_sha256
            or package.artifact_revision != operation.artifact_revision):
        raise SoftwareReconciliationBlocked('software_operation_artifact_binding_changed')
    job = AgentJob.objects.select_for_update().select_related('endpoint').get(pk=operation.job_id)
    endpoint = AgentMachine.objects.select_for_update().filter(pk=operation.endpoint_uuid_snapshot).first()
    if (endpoint is None or endpoint.pk != job.endpoint_id or operation.endpoint_uuid_snapshot != job.endpoint_id
            or endpoint.machine_id != operation.machine_id_snapshot or job.endpoint.machine_id != operation.machine_id_snapshot
            or not endpoint.machine_id or AgentMachine.objects.filter(machine_id__iexact=endpoint.machine_id).count() != 1):
        raise SoftwareReconciliationBlocked('software_operation_identity_mismatch')
    if job.status != AgentJob.STATUS_FAILED or job.error_code != 'SOFTWARE_INSTALLED_STATE_UNCONFIRMED':
        raise SoftwareReconciliationBlocked('software_operation_not_inconclusive')
    from .software_operation_contract import software_operation_payload

    canonical_payload = software_operation_payload(operation)
    if job.payload != canonical_payload:
        raise SoftwareReconciliationBlocked('software_operation_payload_mismatch')
    result = job.result if isinstance(job.result, dict) else {}
    output = result.get('output')
    if (job.job_type != AgentJob.TYPE_INSTALL_SOFTWARE
            or result.get('output_truncated') is not False
            or result.get('machine_id') != operation.machine_id_snapshot
            or not isinstance(result.get('agent_version'), str)
            or not isinstance(output, dict) or output.get('phase') != 'verification'
            or output.get('success') is not False or type(output.get('exit_code')) is not int
            or job.exit_code != output.get('exit_code')
            or output.get('verified') is not False
            or any(output.get(key) != job.payload.get(key) for key in (
                'schema_version', 'operation_id', 'operation', 'request_id', 'package_uuid',
                'artifact_sha256', 'artifact_revision', 'profile_revision', 'profile_sha256',
            ))
            or output.get('error_code') != 'SOFTWARE_INSTALLED_STATE_UNCONFIRMED'
            or output['exit_code'] not in operation.snapshot.get('package', {}).get('profile', {}).get(
                operation.operation, {}).get('accepted_exit_codes', [0, 3010])):
        raise SoftwareReconciliationBlocked('software_operation_execution_not_proven')
    finished_at = job.finished_at or job.result_received_at
    if not finished_at:
        raise SoftwareReconciliationBlocked('software_operation_finish_time_missing')
    snapshots = (InventorySnapshot.objects.filter(
        machine=endpoint, received_at__gte=finished_at,
    ).only('id', 'received_at', 'raw_payload', 'installed_software')
        .order_by('-received_at', '-created_at', '-pk'))
    snapshot = None
    complete = None
    for candidate in snapshots.iterator(chunk_size=32):
        candidate_inventory = _complete_software_inventory(
            candidate, operation.machine_id_snapshot, finished_at,
        )
        if candidate_inventory is not None:
            snapshot = candidate
            complete = candidate_inventory
            break
    if snapshot is None and not snapshots.exists():
        raise SoftwareReconciliationBlocked('software_reconciliation_inventory_missing')
    if complete is None:
        raise SoftwareReconciliationBlocked('software_reconciliation_inventory_incomplete')
    rows = _inventory_rows(complete[0])
    if rows is None:
        raise SoftwareReconciliationBlocked('software_reconciliation_inventory_invalid')
    evidence, reached = _reconciliation_evidence(operation, snapshot, rows, complete[1])
    digest = hashlib.sha256(json.dumps(
        evidence, sort_keys=True, separators=(',', ':'), ensure_ascii=True,
    ).encode('utf-8')).hexdigest()
    existing = SoftwareOperationReconciliation.objects.select_for_update().filter(
        operation=operation, evidence_sha256=digest,
    ).first()
    if existing:
        return existing, False
    record = SoftwareOperationReconciliation.objects.create(
        operation=operation, job=job, package=operation.package,
        endpoint_uuid_snapshot=operation.endpoint_uuid_snapshot,
        machine_id_snapshot=operation.machine_id_snapshot,
        outcome=(SoftwareOperationReconciliation.OUTCOME_TARGET_STATE_REACHED if reached
                 else SoftwareOperationReconciliation.OUTCOME_TARGET_STATE_NOT_REACHED),
        evidence=evidence, evidence_sha256=digest, actor=operator,
        actor_snapshot=operator.get_username(), reason_code='authenticated_inventory_after_operation',
    )
    event = create_audit_event(
        event_type='software_package.operation_reconciled',
        title='Operação de software reconciliada por inventário autenticado',
        description='A reconciliação preserva o resultado original do job e referencia evidência completa posterior.',
        severity=AuditEvent.SEVERITY_SUCCESS if reached else AuditEvent.SEVERITY_WARNING,
        actor_type=AuditEvent.ACTOR_USER, actor_name=operator.get_username(), endpoint=endpoint,
        metadata={
            'reconciliation_id': str(record.pk), 'operation_id': str(operation.pk),
            'job_id': str(job.pk), 'package_uuid': str(operation.package_id),
            'endpoint_uuid': str(operation.endpoint_uuid_snapshot),
            'machine_id': operation.machine_id_snapshot, 'outcome': record.outcome,
            'evidence_snapshot_id': evidence['inventory_snapshot_id'], 'evidence_sha256': digest,
        },
    )
    if event is None:
        raise RuntimeError('software_operation_reconciliation_audit_unavailable')
    return record, True
