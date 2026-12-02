"""Typed, versioned printer profile catalog. This module never dispatches jobs."""
import hashlib
import ipaddress
import json
import re
import uuid

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .audit import create_audit_event
from .models import PrinterProfile, PrinterProfileRevision, SoftwarePackageRecord


class PrinterProfileError(Exception):
    def __init__(self, code, status=400):
        self.code = code
        self.status = status
        super().__init__(code)


_ARCHITECTURES = {'x86', 'x64', 'arm64', 'unknown'}
_KNOWN_ARCHITECTURES = {'x86', 'x64', 'arm64'}
_DRIVER_STRATEGIES = {'server_managed', 'approved_package', 'preinstalled'}
_REFERENCE_FORMATS = {'inf', 'cat'}
_HOST_LABEL = re.compile(r'^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$')


def _dns_name(value):
    labels = value.rstrip('.').split('.')
    return bool(value and len(value) <= 253 and labels and
                all(_HOST_LABEL.fullmatch(label) for label in labels))


def _text(value, name, maximum, *, required=False):
    if not isinstance(value, str):
        raise PrinterProfileError(name + '_invalid')
    value = value.strip()
    if (required and not value) or len(value) > maximum or any(ord(char) < 32 for char in value):
        raise PrinterProfileError(name + ('_required' if required and not value else '_invalid'))
    return value


def _host(value):
    value = _text(value, 'address', 253, required=True)
    if '/' in value or '\\' in value:
        raise PrinterProfileError('address_invalid')
    if value.startswith('[') or value.endswith(']'):
        if not (value.startswith('[') and value.endswith(']')):
            raise PrinterProfileError('address_invalid')
        value = value[1:-1]
    if ':' in value:
        try:
            parsed = ipaddress.ip_address(value)
        except ValueError:
            raise PrinterProfileError('address_invalid') from None
        if parsed.version != 6:
            raise PrinterProfileError('address_invalid')
        return parsed.compressed
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        if not _dns_name(value):
            raise PrinterProfileError('address_invalid') from None
        return value.rstrip('.').lower()


def normalize_printer_configuration(value, *, lock_package=False):
    if not isinstance(value, dict) or set(value) != {'schema_version', 'connection', 'driver'}:
        raise PrinterProfileError('configuration_invalid')
    if type(value.get('schema_version')) is not int or value['schema_version'] not in {1, 2}:
        raise PrinterProfileError('configuration_version_unsupported')
    schema_version = value['schema_version']

    connection = value.get('connection')
    if (not isinstance(connection, dict) or not isinstance(connection.get('scope'), str)
            or connection.get('scope') not in {'machine', 'user'}):
        raise PrinterProfileError('connection_invalid')
    kind = connection.get('type')
    if kind == 'shared_unc':
        if set(connection) != {'type', 'scope', 'path'}:
            raise PrinterProfileError('connection_invalid')
        path = _text(connection.get('path'), 'unc_path', 512, required=True)
        if (not path.startswith('\\\\') or path.startswith('\\\\\\') or '/' in path
                or path.endswith('\\') or any(ord(c) < 32 for c in path)):
            raise PrinterProfileError('unc_path_invalid')
        parts = path[2:].split('\\')
        if len(parts) != 2 or not parts[0] or not parts[1] or any(part in {'.', '..'} for part in parts):
            raise PrinterProfileError('unc_path_invalid')
        server = parts[0]
        try:
            server = _host(server)
        except PrinterProfileError:
            raise PrinterProfileError('unc_path_invalid')
        if any(char in parts[1] for char in '<>"|?*') or ':' in parts[1]:
            raise PrinterProfileError('unc_path_invalid')
        normalized_connection = {'type': kind, 'scope': connection['scope'], 'path': '\\\\' + server.lower() + '\\' + parts[1]}
    elif kind == 'tcp_ip':
        if schema_version == 1:
            if set(connection) != {'type', 'scope', 'address', 'port'}:
                raise PrinterProfileError('connection_invalid')
            raise PrinterProfileError('tcp_profile_contract_incomplete', 409)
        if set(connection) != {'type', 'scope', 'address', 'queue_name', 'protocol', 'protocol_parameters'}:
            raise PrinterProfileError('connection_invalid')
        queue_name = _text(connection.get('queue_name'), 'queue_name', 180, required=True)
        protocol = connection.get('protocol')
        parameters = connection.get('protocol_parameters')
        if not isinstance(protocol, str) or protocol not in {'raw', 'lpr'} or not isinstance(parameters, dict):
            raise PrinterProfileError('tcp_protocol_invalid')
        if protocol == 'raw':
            if set(parameters) != {'port'}:
                raise PrinterProfileError('tcp_protocol_parameters_invalid')
            port = parameters.get('port')
            if type(port) is not int or not 1 <= port <= 65535:
                raise PrinterProfileError('tcp_port_invalid')
            normalized_parameters = {'port': port}
        else:
            if set(parameters) != {'port', 'remote_queue_name', 'byte_counting'}:
                raise PrinterProfileError('tcp_protocol_parameters_invalid')
            port = parameters.get('port')
            if type(port) is not int or not 1 <= port <= 65535:
                raise PrinterProfileError('tcp_port_invalid')
            remote_queue_name = _text(parameters.get('remote_queue_name'), 'lpr_queue_name', 180, required=True)
            if type(parameters.get('byte_counting')) is not bool:
                raise PrinterProfileError('lpr_byte_counting_invalid')
            normalized_parameters = {'port': port, 'remote_queue_name': remote_queue_name,
                                     'byte_counting': parameters['byte_counting']}
        normalized_connection = {'type': kind, 'scope': connection['scope'],
                                 'address': _host(connection.get('address')), 'queue_name': queue_name,
                                 'protocol': protocol, 'protocol_parameters': normalized_parameters}
    else:
        raise PrinterProfileError('connection_type_unsupported')

    driver = value.get('driver')
    allowed_driver_keys = {'strategy', 'name', 'architecture', 'package_id', 'reference_format', 'reference_name'}
    if not isinstance(driver, dict) or set(driver) - allowed_driver_keys:
        raise PrinterProfileError('driver_invalid')
    strategy = driver.get('strategy')
    if not isinstance(strategy, str) or strategy not in _DRIVER_STRATEGIES:
        raise PrinterProfileError('driver_strategy_invalid')
    name = _text(driver.get('name', ''), 'driver_name', 180, required=strategy == 'preinstalled')
    architecture = driver.get('architecture', '')
    if (not isinstance(architecture, str) or architecture not in _ARCHITECTURES
            and not (architecture == '' and strategy == 'server_managed')):
        raise PrinterProfileError('driver_architecture_invalid')
    if strategy in {'preinstalled', 'approved_package'} and architecture not in _KNOWN_ARCHITECTURES:
        raise PrinterProfileError('driver_architecture_required')
    package = None
    package_id = driver.get('package_id')
    if strategy == 'approved_package':
        if not package_id or not architecture:
            raise PrinterProfileError('driver_package_required')
        try:
            package_uuid = uuid.UUID(str(package_id))
        except (ValueError, TypeError, AttributeError):
            raise PrinterProfileError('driver_package_id_invalid') from None
        query = SoftwarePackageRecord.objects
        if lock_package:
            query = query.select_for_update()
        package = query.filter(pk=package_uuid).first()
        if (package is None or package.approval_status != SoftwarePackageRecord.STATUS_APPROVED
                or package.package_type not in {SoftwarePackageRecord.TYPE_MSI, SoftwarePackageRecord.TYPE_EXE}
                or not package.artifact_key or not re.fullmatch(r'[0-9a-f]{64}', package.sha256 or '')
                or package.size_bytes is None):
            raise PrinterProfileError('driver_package_not_approved')
    elif package_id:
        raise PrinterProfileError('driver_package_not_allowed')
    if strategy == 'server_managed' and kind != 'shared_unc':
        raise PrinterProfileError('server_managed_requires_unc')

    reference_format = driver.get('reference_format', '')
    if reference_format and not isinstance(reference_format, str):
        raise PrinterProfileError('driver_reference_unsupported')
    reference_name = _text(driver.get('reference_name', ''), 'driver_reference_name', 180,
                           required=bool(reference_format))
    if reference_name and not reference_format:
        raise PrinterProfileError('driver_reference_unsupported')
    if reference_format and reference_format not in _REFERENCE_FORMATS:
        raise PrinterProfileError('driver_reference_unsupported')
    normalized_driver = {
        'strategy': strategy, 'name': name, 'architecture': architecture,
        'architecture_compatibility': ('not_verified' if strategy in {'preinstalled', 'approved_package'}
                                       else 'managed_by_print_server'),
        'reference_format': reference_format, 'reference_name': reference_name,
        'reference_status': 'reference_only' if reference_format else 'not_applicable',
    }
    if package is not None:
        normalized_driver['package'] = {
            'id': str(package.pk), 'friendly_name': package.friendly_name,
            'package_type': package.package_type, 'package_revision': package.revision,
            'artifact_revision': package.artifact_revision, 'sha256': package.sha256,
            'size_bytes': package.size_bytes, 'architecture': architecture,
            'approval_status': package.approval_status,
            'authenticode_status': package.signature_status,
            'publisher_trust_is_separate': True,
        }
    else:
        normalized_driver['package'] = None

    return {'schema_version': 2, 'connection': normalized_connection, 'driver': normalized_driver}, package


def _digest(configuration):
    canonical = json.dumps(configuration, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    return hashlib.sha256(canonical).hexdigest()


def _revision_digest_matches(revision):
    return bool(re.fullmatch(r'[0-9a-f]{64}', revision.configuration_sha256 or '')
                and isinstance(revision.configuration, dict)
                and _digest(revision.configuration) == revision.configuration_sha256)


def _audit(actor, profile, revision, event, title, reason=''):
    audit_event = create_audit_event(
        event_type=event, title=title, description=reason,
        actor_type='user', actor_name=actor.get_username(),
        metadata={'printer_profile_id': str(profile.pk), 'revision_id': str(revision.pk),
                  'revision': revision.revision, 'configuration_sha256': revision.configuration_sha256,
                  'status': revision.status},
    )
    if audit_event is None:
        raise PrinterProfileError('audit_persist_failed', 500)


def _package_snapshot_matches(package, expected_package):
    return bool(
        package is not None
        and package.approval_status == SoftwarePackageRecord.STATUS_APPROVED
        and package.artifact_key
        and package.package_type in {SoftwarePackageRecord.TYPE_MSI, SoftwarePackageRecord.TYPE_EXE}
        and str(package.pk) == expected_package.get('id')
        and package.package_type == expected_package.get('package_type')
        and package.revision == expected_package.get('package_revision')
        and package.artifact_revision == expected_package.get('artifact_revision')
        and package.sha256 == expected_package.get('sha256')
        and package.size_bytes == expected_package.get('size_bytes')
    )


def create_printer_profile_revision(actor, *, friendly_name, description, reason, configuration,
                                    profile_id=None, expected_revision=None):
    friendly_name = _text(friendly_name, 'friendly_name', 180, required=True)
    description = _text(description or '', 'description', 1000)
    reason = _text(reason or '', 'reason', 500, required=True)
    with transaction.atomic():
        if profile_id is None:
            if expected_revision not in (None, '', 0):
                raise PrinterProfileError('revision_unexpected')
            # New profiles have no shared profile row to lock. Resolve and lock
            # the package before inserting the new profile/revision.
            normalized, package = normalize_printer_configuration(configuration, lock_package=True)
            profile = PrinterProfile.objects.create(friendly_name=friendly_name,
                status=PrinterProfile.STATUS_DRAFT, created_by=actor,
                created_by_snapshot=actor.get_username())
            revision_number = 1
            previous = None
        else:
            try:
                profile_uuid = uuid.UUID(str(profile_id))
            except (ValueError, TypeError, AttributeError):
                raise PrinterProfileError('profile_id_invalid') from None
            profile = PrinterProfile.objects.select_for_update().filter(pk=profile_uuid).first()
            if profile is None:
                raise PrinterProfileError('profile_not_found', 404)
            try:
                expected = int(expected_revision)
            except (ValueError, TypeError):
                raise PrinterProfileError('revision_required') from None
            if expected != profile.current_revision:
                raise PrinterProfileError('stale_revision', 409)
            previous = PrinterProfileRevision.objects.select_for_update().get(
                profile=profile, revision=profile.current_revision)
            if previous.status not in {PrinterProfileRevision.STATUS_DRAFT,
                                       PrinterProfileRevision.STATUS_APPROVED,
                                       PrinterProfileRevision.STATUS_REVOKED}:
                raise PrinterProfileError('profile_revision_state_invalid', 409)
            # Lock order for existing profiles is always profile → revision →
            # package, matching approval and preventing cross-operation cycles.
            normalized, package = normalize_printer_configuration(configuration, lock_package=True)
            if previous.status in {PrinterProfileRevision.STATUS_DRAFT,
                                   PrinterProfileRevision.STATUS_APPROVED}:
                previous.status = PrinterProfileRevision.STATUS_SUPERSEDED
                previous.superseded_at = timezone.now()
                previous.save(update_fields=['status', 'superseded_at'])
            revision_number = profile.current_revision + 1

        revision = PrinterProfileRevision.objects.create(
            profile=profile, revision=revision_number, friendly_name=friendly_name,
            description=description, change_reason=reason, configuration=normalized, configuration_sha256=_digest(normalized),
            software_package=package, status=PrinterProfileRevision.STATUS_DRAFT,
            created_by=actor, created_by_snapshot=actor.get_username(),
        )
        profile.friendly_name = friendly_name
        profile.current_revision = revision_number
        profile.status = PrinterProfile.STATUS_DRAFT
        profile.save(update_fields=['friendly_name', 'current_revision', 'status', 'updated_at'])
        _audit(actor, profile, revision, 'printer_profile.revision_created',
               'Revisão de perfil de impressão criada', reason)
        return profile, revision


def approve_printer_profile_revision(actor, profile_id, revision_number, reason):
    reason = _text(reason or '', 'reason', 500, required=True)
    with transaction.atomic():
        profile = PrinterProfile.objects.select_for_update().filter(pk=profile_id).first()
        if profile is None:
            raise PrinterProfileError('profile_not_found', 404)
        revision = PrinterProfileRevision.objects.select_for_update().filter(
            profile=profile, revision=revision_number).first()
        if revision is None:
            raise PrinterProfileError('revision_not_found', 404)
        if revision.revision != profile.current_revision or revision.status != PrinterProfileRevision.STATUS_DRAFT:
            raise PrinterProfileError('revision_not_approvable', 409)
        if not _revision_digest_matches(revision):
            raise PrinterProfileError('printer_profile_digest_mismatch', 409)
        if revision.software_package_id:
            package = SoftwarePackageRecord.objects.select_for_update().filter(pk=revision.software_package_id).first()
            expected_package = (revision.configuration.get('driver') or {}).get('package') or {}
            if not _package_snapshot_matches(package, expected_package):
                raise PrinterProfileError('driver_package_snapshot_stale', 409)
        revision.status = PrinterProfileRevision.STATUS_APPROVED
        revision.approved_by = actor
        revision.approved_by_snapshot = actor.get_username()
        revision.approved_at = timezone.now()
        revision.approval_reason = reason
        revision.save(update_fields=['status', 'approved_by', 'approved_by_snapshot', 'approved_at', 'approval_reason'])
        profile.status = PrinterProfile.STATUS_APPROVED
        profile.save(update_fields=['status', 'updated_at'])
        _audit(actor, profile, revision, 'printer_profile.approved', 'Perfil de impressão aprovado', reason)
        return profile, revision


def revoke_printer_profile_revision(actor, profile_id, revision_number, reason):
    reason = _text(reason or '', 'reason', 500, required=True)
    with transaction.atomic():
        profile = PrinterProfile.objects.select_for_update().filter(pk=profile_id).first()
        if profile is None:
            raise PrinterProfileError('profile_not_found', 404)
        revision = PrinterProfileRevision.objects.select_for_update().filter(
            profile=profile, revision=revision_number).first()
        if revision is None:
            raise PrinterProfileError('revision_not_found', 404)
        if revision.status != PrinterProfileRevision.STATUS_APPROVED:
            raise PrinterProfileError('revision_not_revocable', 409)
        revision.status = PrinterProfileRevision.STATUS_REVOKED
        revision.revoked_by = actor
        revision.revoked_by_snapshot = actor.get_username()
        revision.revoked_at = timezone.now()
        revision.revocation_reason = reason
        revision.save(update_fields=['status', 'revoked_by', 'revoked_by_snapshot', 'revoked_at', 'revocation_reason'])
        if profile.current_revision == revision.revision:
            profile.status = PrinterProfile.STATUS_REVOKED
            profile.save(update_fields=['status', 'updated_at'])
        _audit(actor, profile, revision, 'printer_profile.revoked', 'Perfil de impressão revogado', reason)
        return profile, revision


def approved_printer_profile_snapshot(profile_id, revision_number):
    """Resolve an exact approved revision for future typed policy references."""
    if isinstance(revision_number, bool):
        raise PrinterProfileError('profile_reference_invalid')
    try:
        profile_uuid = uuid.UUID(str(profile_id))
        revision_number = int(revision_number)
    except (ValueError, TypeError, AttributeError):
        raise PrinterProfileError('profile_reference_invalid') from None
    if revision_number < 1:
        raise PrinterProfileError('profile_reference_invalid')
    revision = PrinterProfileRevision.objects.select_related('profile').filter(
        profile_id=profile_uuid, revision=revision_number,
        status=PrinterProfileRevision.STATUS_APPROVED,
        profile__status=PrinterProfile.STATUS_APPROVED,
        profile__current_revision=revision_number,
    ).first()
    if revision is None:
        raise PrinterProfileError('printer_profile_revision_not_approved', 409)
    if not _revision_digest_matches(revision):
        raise PrinterProfileError('printer_profile_digest_mismatch', 409)
    if (revision.configuration.get('connection', {}).get('type') == 'tcp_ip'
            and revision.configuration.get('schema_version') != 2):
        raise PrinterProfileError('printer_profile_connection_contract_incomplete', 409)
    if revision.software_package_id:
        package = SoftwarePackageRecord.objects.filter(pk=revision.software_package_id).first()
        expected_package = (revision.configuration.get('driver') or {}).get('package') or {}
        if not _package_snapshot_matches(package, expected_package):
            raise PrinterProfileError('driver_package_snapshot_stale', 409)
    return {
        'profile_id': str(revision.profile_id),
        'revision': revision.revision,
        'configuration_sha256': revision.configuration_sha256,
        'configuration': revision.configuration,
    }
