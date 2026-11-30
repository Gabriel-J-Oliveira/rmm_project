"""Operator API for centrally managed Authenticode publishers and policy sync."""
import json
import uuid
from datetime import timedelta

from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST
from django.utils import timezone

from agents.audit import create_audit_event
from agents.models import (AgentMachine, AuditEvent, SoftwarePublisherGrant,
                           InventorySnapshot, SoftwarePublisherPolicyRevision, SoftwarePublisherRecord)
from agents.software_publisher_models import PUBLISHER_OPERATION_SCOPES
from agents.software_publisher_policy import (
    PublisherPolicyError, certificate_from_bytes, create_policy_sync_job,
    endpoint_policy_sync_status, reconcile_publisher_policy_sync,
)
from config.authz import is_nightowl_technical_user


def _authorized(request, permission):
    user = request.user
    return bool(user.is_authenticated and user.is_active and is_nightowl_technical_user(user)
                and (user.is_superuser or user.has_perm(permission)))


def _deny():
    return JsonResponse({'error': 'forbidden'}, status=403)


def _json(request):
    if len(request.body) > 64 * 1024:
        raise ValueError('request_too_large')
    try:
        value = json.loads(request.body or b'{}')
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError('invalid_json') from None
    if not isinstance(value, dict):
        raise ValueError('invalid_request')
    return value


def _reason(value):
    value = str(value or '').strip()
    if not value or len(value) > 500:
        raise ValueError('reason_required')
    return value


def _publisher_data(row):
    return {
        'id': str(row.pk), 'friendly_name': row.friendly_name,
        'fingerprint_sha256': row.fingerprint_sha256, 'subject': row.subject,
        'issuer': row.issuer, 'serial_number': row.serial_number,
        'not_before': row.not_before.isoformat(), 'not_after': row.not_after.isoformat(),
        'status': row.status, 'replaces_id': str(row.replaces_id) if row.replaces_id else None,
        'created_at': row.created_at.isoformat(), 'approved_at': row.approved_at.isoformat() if row.approved_at else None,
        'revoked_at': row.revoked_at.isoformat() if row.revoked_at else None,
        'created_by': row.created_by.get_username() if row.created_by else None,
        'approved_by': row.approved_by.get_username() if row.approved_by else None,
        'revoked_by': row.revoked_by.get_username() if row.revoked_by else None,
        'reason': row.reason,
    }


def _grant_data(row):
    endpoint = row.endpoint
    return {
        'id': str(row.pk), 'publisher_id': str(row.publisher_id), 'scope': row.scope,
        'endpoint_uuid': str(row.endpoint_uuid_snapshot) if row.endpoint_uuid_snapshot else None,
        'machine_id': row.machine_id_snapshot,
        'hostname': endpoint.hostname if endpoint and endpoint.machine_id == row.machine_id_snapshot else '',
        'operation_scopes': row.operation_scopes, 'status': row.status,
        'created_at': row.created_at.isoformat(), 'approved_at': row.approved_at.isoformat() if row.approved_at else None,
        'revoked_at': row.revoked_at.isoformat() if row.revoked_at else None,
    }


def _audit(request, event, title, reason, metadata):
    create_audit_event(event_type=event, title=title, description=reason,
                       actor_type=AuditEvent.ACTOR_USER, actor_name=request.user.get_username(),
                       metadata=metadata)


@login_required
@require_GET
@never_cache
def software_publishers_data(request):
    if not _authorized(request, 'agents.view_softwarepublisherrecord'):
        return _deny()
    publishers = SoftwarePublisherRecord.objects.select_related('replaces', 'created_by', 'approved_by', 'revoked_by')[:500]
    grants = SoftwarePublisherGrant.objects.select_related('publisher', 'endpoint', 'created_by', 'approved_by')[:1000]
    revisions = SoftwarePublisherPolicyRevision.objects.select_related('endpoint').order_by('-created_at')[:200]
    endpoints = list(AgentMachine.objects.filter(is_active=True).order_by('hostname')[:500])
    endpoint_ids = [endpoint.pk for endpoint in endpoints]
    latest_by_endpoint = {}
    for revision in SoftwarePublisherPolicyRevision.objects.filter(endpoint_uuid_snapshot__in=endpoint_ids).order_by('endpoint_uuid_snapshot', '-sequence'):
        latest_by_endpoint.setdefault(revision.endpoint_uuid_snapshot, revision)
    heartbeat_by_endpoint = {}
    for heartbeat in InventorySnapshot.objects.filter(
            machine_id__in=endpoint_ids, raw_payload__snapshot_source='heartbeat',
            received_at__gte=timezone.now() - timedelta(minutes=15)).order_by('machine_id', '-received_at'):
        heartbeat_by_endpoint.setdefault(heartbeat.machine_id, heartbeat)
    audit_events = AuditEvent.objects.filter(event_type__startswith='software_publisher.').order_by('-created_at')[:500]
    return JsonResponse({
        'publishers': [_publisher_data(item) for item in publishers],
        'grants': [_grant_data(item) for item in grants],
        'revisions': [{
            'id': str(item.pk), 'endpoint_uuid': str(item.endpoint_uuid_snapshot),
            'machine_id': item.machine_id_snapshot,
            'hostname': item.endpoint.hostname if item.endpoint and item.endpoint.machine_id == item.machine_id_snapshot else '',
            'sequence': item.sequence, 'policy_sha256': item.policy_sha256,
            'status': item.status, 'expires_at': item.expires_at.isoformat(),
            'applied_at': item.applied_at.isoformat() if item.applied_at else None,
            'created_at': item.created_at.isoformat(),
            'failure_code': item.failure_code,
        } for item in revisions],
        'audit': [{
            'event_type': item.event_type, 'title': item.title, 'actor': item.actor_name,
            'reason': item.description, 'created_at': item.created_at.isoformat(),
            'metadata': item.metadata if isinstance(item.metadata, dict) else {},
        } for item in audit_events],
        'endpoints': [{
            'id': str(item.pk), 'hostname': item.hostname, 'machine_id': item.machine_id,
            'policy_sync': endpoint_policy_sync_status(item, heartbeat=heartbeat_by_endpoint.get(item.pk),
                                                       latest=latest_by_endpoint.get(item.pk)),
        } for item in endpoints],
        'permissions': {
            'can_add': request.user.is_superuser or request.user.has_perm('agents.add_softwarepublisherrecord'),
            'can_approve': request.user.is_superuser or request.user.has_perm('agents.approve_softwarepublisher'),
            'can_revoke': request.user.is_superuser or request.user.has_perm('agents.revoke_softwarepublisher'),
            'can_assign': request.user.is_superuser or request.user.has_perm('agents.assign_softwarepublisher'),
            'can_sync': request.user.is_superuser or request.user.has_perm('agents.synchronize_softwarepublisherpolicy'),
        },
        'policy_sync_enabled': bool(__import__('django.conf', fromlist=['settings']).settings.NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SYNC_ENABLED),
    })


@login_required
@require_POST
@never_cache
def software_publisher_create(request):
    if not _authorized(request, 'agents.add_softwarepublisherrecord'):
        return _deny()
    uploaded = request.FILES.get('certificate')
    certificate_text = request.POST.get('certificate_pem', '')
    if ((uploaded is None and not certificate_text) or
            (uploaded is not None and uploaded.size > 64 * 1024) or len(certificate_text) > 64 * 1024):
        return JsonResponse({'error': 'certificate_required_or_too_large'}, status=400)
    try:
        friendly_name = str(request.POST.get('friendly_name') or '').strip()
        if not friendly_name or len(friendly_name) > 180:
            raise ValueError('friendly_name_required')
        reason = _reason(request.POST.get('reason'))
        certificate_bytes = uploaded.read(64 * 1024 + 1) if uploaded is not None else certificate_text.encode('ascii', errors='strict')
        _cert, metadata = certificate_from_bytes(certificate_bytes)
        replaces_id = request.POST.get('replaces_id') or None
        replaces = get_object_or_404(SoftwarePublisherRecord, pk=replaces_id) if replaces_id else None
        with transaction.atomic():
            publisher = SoftwarePublisherRecord.objects.create(
                friendly_name=friendly_name, replaces=replaces, created_by=request.user,
                reason=reason, **metadata,
            )
            _audit(request, 'software_publisher.created', 'Publisher cadastrado para revisão', reason,
                   {'publisher_id': str(publisher.pk), 'fingerprint_sha256': publisher.fingerprint_sha256,
                    'status': publisher.status, 'replaces_id': str(replaces.pk) if replaces else None})
        return JsonResponse({'item': _publisher_data(publisher)}, status=201)
    except (ValueError, TypeError) as exc:
        code = getattr(exc, 'code', None) or str(exc)
        return JsonResponse({'error': code[:80]}, status=400)
    except Exception as exc:
        if exc.__class__.__name__ == 'IntegrityError':
            return JsonResponse({'error': 'publisher_fingerprint_already_registered'}, status=409)
        return JsonResponse({'error': 'publisher_registration_failed'}, status=400)


@login_required
@require_POST
@never_cache
def software_publisher_approve(request, pk):
    if not _authorized(request, 'agents.approve_softwarepublisher'):
        return _deny()
    try:
        body = _json(request)
        reason = _reason(body.get('reason'))
        with transaction.atomic():
            publisher = SoftwarePublisherRecord.objects.select_for_update().get(pk=pk)
            _cert, metadata = certificate_from_bytes(publisher.certificate_pem.encode('ascii'))
            if metadata['fingerprint_sha256'] != publisher.fingerprint_sha256:
                raise ValueError('publisher_certificate_binding_invalid')
            if publisher.not_before > timezone.now() or publisher.not_after <= timezone.now():
                raise ValueError('publisher_certificate_not_current')
            if publisher.status == SoftwarePublisherRecord.STATUS_REVOKED:
                raise ValueError('publisher_revoked')
            before = publisher.status
            publisher.status = SoftwarePublisherRecord.STATUS_APPROVED
            publisher.approved_by = request.user
            publisher.approved_at = timezone.now()
            publisher.reason = reason
            publisher.save(update_fields=['status', 'approved_by', 'approved_at', 'reason', 'updated_at'])
            _audit(request, 'software_publisher.approved', 'Publisher aprovado', reason,
                   {'publisher_id': str(publisher.pk), 'fingerprint_sha256': publisher.fingerprint_sha256,
                    'before': before, 'after': publisher.status})
        return JsonResponse({'item': _publisher_data(publisher)})
    except (ValueError, SoftwarePublisherRecord.DoesNotExist) as exc:
        return JsonResponse({'error': str(exc)[:80]}, status=400)


@login_required
@require_POST
@never_cache
def software_publisher_grant_create(request, pk):
    if not _authorized(request, 'agents.assign_softwarepublisher'):
        return _deny()
    try:
        body = _json(request)
        scope = body.get('scope')
        operations = body.get('operation_scopes')
        reason = _reason(body.get('reason'))
        if (scope not in {SoftwarePublisherGrant.SCOPE_GLOBAL, SoftwarePublisherGrant.SCOPE_ENDPOINT}
                or not isinstance(operations, list) or not operations
                or any(not isinstance(item, str) for item in operations)
                or len(operations) != len(set(operations))
                or set(operations) - set(PUBLISHER_OPERATION_SCOPES)):
            raise ValueError('publisher_grant_invalid')
        endpoint_ids = body.get('endpoint_ids', [])
        if scope == SoftwarePublisherGrant.SCOPE_GLOBAL:
            endpoint_ids = [None]
        elif (not isinstance(endpoint_ids, list) or not 1 <= len(endpoint_ids) <= 100
              or any(not isinstance(item, str) for item in endpoint_ids)
              or len(endpoint_ids) != len(set(endpoint_ids))):
            raise ValueError('endpoint_selection_invalid')
        with transaction.atomic():
            publisher = SoftwarePublisherRecord.objects.select_for_update().get(pk=pk)
            if publisher.status != SoftwarePublisherRecord.STATUS_APPROVED:
                raise ValueError('publisher_approval_required')
            created = []
            for endpoint_id in endpoint_ids:
                endpoint = None
                snapshot_uuid = machine_id = None
                if endpoint_id is not None:
                    try:
                        parsed = uuid.UUID(str(endpoint_id))
                    except (ValueError, TypeError):
                        raise ValueError('endpoint_identity_invalid') from None
                    endpoint = AgentMachine.objects.select_for_update().get(pk=parsed, is_active=True)
                    if (not endpoint.machine_id or endpoint.has_terminal_lifecycle
                            or AgentMachine.objects.filter(machine_id__iexact=endpoint.machine_id).exclude(pk=endpoint.pk).exists()):
                        raise ValueError('endpoint_identity_ambiguous')
                    snapshot_uuid, machine_id = endpoint.pk, endpoint.machine_id
                grant = SoftwarePublisherGrant.objects.create(
                    publisher=publisher, scope=scope, endpoint=endpoint,
                    endpoint_uuid_snapshot=snapshot_uuid, machine_id_snapshot=machine_id or '',
                    operation_scopes=sorted(operations), created_by=request.user, reason=reason,
                )
                created.append(grant)
                _audit(request, 'software_publisher.grant_created', 'Escopo de publisher criado', reason,
                       {'grant_id': str(grant.pk), 'publisher_id': str(publisher.pk), 'scope': scope,
                        'endpoint_uuid': str(snapshot_uuid) if snapshot_uuid else None,
                        'machine_id': machine_id or '', 'operation_scopes': grant.operation_scopes})
        return JsonResponse({'items': [_grant_data(item) for item in created]}, status=201)
    except (ValueError, AgentMachine.DoesNotExist, SoftwarePublisherRecord.DoesNotExist) as exc:
        return JsonResponse({'error': str(exc)[:80]}, status=400)


@login_required
@require_POST
@never_cache
def software_publisher_grant_approve(request, pk):
    if not _authorized(request, 'agents.approve_softwarepublisher'):
        return _deny()
    try:
        body = _json(request)
        reason = _reason(body.get('reason'))
        with transaction.atomic():
            grant = SoftwarePublisherGrant.objects.select_for_update().select_related('publisher').get(pk=pk)
            if grant.publisher.status != SoftwarePublisherRecord.STATUS_APPROVED or grant.status != SoftwarePublisherGrant.STATUS_DRAFT:
                raise ValueError('publisher_grant_not_approvable')
            if grant.scope == SoftwarePublisherGrant.SCOPE_ENDPOINT:
                endpoint = AgentMachine.objects.select_for_update().get(pk=grant.endpoint_uuid_snapshot)
                if (endpoint.machine_id != grant.machine_id_snapshot or endpoint.has_terminal_lifecycle
                        or AgentMachine.objects.filter(machine_id__iexact=endpoint.machine_id).exclude(pk=endpoint.pk).exists()):
                    raise ValueError('endpoint_identity_changed')
            grant.status = SoftwarePublisherGrant.STATUS_APPROVED
            grant.approved_by = request.user
            grant.approved_at = timezone.now()
            grant.reason = reason
            grant.save(update_fields=['status', 'approved_by', 'approved_at', 'reason', 'updated_at'])
            _audit(request, 'software_publisher.grant_approved', 'Escopo de publisher aprovado', reason,
                   {'grant_id': str(grant.pk), 'publisher_id': str(grant.publisher_id),
                    'scope': grant.scope, 'endpoint_uuid': str(grant.endpoint_uuid_snapshot or ''),
                    'machine_id': grant.machine_id_snapshot, 'operation_scopes': grant.operation_scopes})
        return JsonResponse({'item': _grant_data(grant), 'sync_pending': True})
    except (ValueError, AgentMachine.DoesNotExist, SoftwarePublisherGrant.DoesNotExist) as exc:
        return JsonResponse({'error': str(exc)[:80]}, status=400)


@login_required
@require_POST
@never_cache
def software_publisher_revoke(request, pk):
    if not _authorized(request, 'agents.revoke_softwarepublisher'):
        return _deny()
    try:
        body = _json(request)
        reason = _reason(body.get('reason'))
        with transaction.atomic():
            publisher = SoftwarePublisherRecord.objects.select_for_update().get(pk=pk)
            before = publisher.status
            publisher.status = SoftwarePublisherRecord.STATUS_REVOKED
            publisher.revoked_by = request.user
            publisher.revoked_at = timezone.now()
            publisher.reason = reason
            publisher.save(update_fields=['status', 'revoked_by', 'revoked_at', 'reason', 'updated_at'])
            grants = list(SoftwarePublisherGrant.objects.select_for_update().filter(
                publisher=publisher, status=SoftwarePublisherGrant.STATUS_APPROVED))
            for grant in grants:
                grant.status = SoftwarePublisherGrant.STATUS_REVOKED
                grant.revoked_by = request.user
                grant.revoked_at = timezone.now()
                grant.reason = reason
                grant.save(update_fields=['status', 'revoked_by', 'revoked_at', 'reason', 'updated_at'])
            _audit(request, 'software_publisher.revoked', 'Publisher revogado', reason,
                   {'publisher_id': str(publisher.pk), 'fingerprint_sha256': publisher.fingerprint_sha256,
                    'before': before, 'after': publisher.status,
                    'revoked_grant_ids': [str(item.pk) for item in grants], 'sync_pending': True})
        return JsonResponse({'item': _publisher_data(publisher), 'sync_pending': True})
    except (ValueError, SoftwarePublisherRecord.DoesNotExist) as exc:
        return JsonResponse({'error': str(exc)[:80]}, status=400)


@login_required
@require_POST
@never_cache
def software_publisher_grant_revoke(request, pk):
    if not _authorized(request, 'agents.revoke_softwarepublisher'):
        return _deny()
    try:
        reason = _reason(_json(request).get('reason'))
        with transaction.atomic():
            grant = SoftwarePublisherGrant.objects.select_for_update().get(pk=pk)
            grant.status = SoftwarePublisherGrant.STATUS_REVOKED
            grant.revoked_by = request.user
            grant.revoked_at = timezone.now()
            grant.reason = reason
            grant.save(update_fields=['status', 'revoked_by', 'revoked_at', 'reason', 'updated_at'])
            _audit(request, 'software_publisher.grant_revoked', 'Escopo de publisher revogado', reason,
                   {'grant_id': str(grant.pk), 'publisher_id': str(grant.publisher_id), 'scope': grant.scope,
                    'endpoint_uuid': str(grant.endpoint_uuid_snapshot or ''), 'operation_scopes': grant.operation_scopes,
                    'sync_pending': True})
        return JsonResponse({'item': _grant_data(grant), 'sync_pending': True})
    except (ValueError, SoftwarePublisherGrant.DoesNotExist) as exc:
        return JsonResponse({'error': str(exc)[:80]}, status=400)


@login_required
@require_POST
@never_cache
def software_publisher_sync_endpoint(request, endpoint_id):
    if not _authorized(request, 'agents.synchronize_softwarepublisherpolicy'):
        return _deny()
    try:
        reason = _reason(_json(request).get('reason'))
        revision = create_policy_sync_job(endpoint_id, actor=request.user, reason=reason, force=True)
        return JsonResponse({'revision_id': str(revision.pk), 'sequence': revision.sequence,
                             'policy_sha256': revision.policy_sha256, 'status': revision.status}, status=202)
    except (ValueError, PublisherPolicyError) as exc:
        return JsonResponse({'error': getattr(exc, 'code', str(exc))[:80]}, status=409)


@login_required
@require_POST
@never_cache
def software_publisher_reconcile(request):
    if not _authorized(request, 'agents.synchronize_softwarepublisherpolicy'):
        return _deny()
    result = reconcile_publisher_policy_sync(limit=200)
    _audit(request, 'software_publisher.reconcile_requested', 'Reconciliação de publishers solicitada',
           'Solicitação operacional explícita.', result)
    return JsonResponse(result, status=202)
