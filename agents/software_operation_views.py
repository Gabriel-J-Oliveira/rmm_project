"""Authenticated creation and agent-only artifact delivery for typed software jobs."""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import timedelta

from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.http import FileResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from rest_framework.response import Response
from rest_framework.views import APIView

from config.authz import has_homologated_operations_access
from .audit import create_audit_event
from .authentication import authenticate_agent_token
from .models import (AgentJob, AgentMachine, AuditEvent, InventorySnapshot,
                     SoftwareOperationReconciliation, SoftwarePackageOperation, SoftwarePackageRecord)
from .software_operation_contract import (
    SoftwareOperationBlocked,
    create_software_operation_job,
    operation_capability,
    profile_capability,
    validate_software_operation_download,
    validate_software_operation_profile,
)
from .software_execution_profiles import package_operation_is_ready, package_profile_binding_matches
from .software_operation_reconciliation import SoftwareReconciliationBlocked, reconcile_software_operation
from .software_publisher_policy import PublisherPolicyError, operation_policy_snapshot




def _no_store(response):
    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


def _operator_allowed(user):
    return has_homologated_operations_access(user)


@require_POST
@csrf_protect
@never_cache
def software_operation_create(request, package_id, endpoint_id):
    if not _operator_allowed(request.user):
        return _no_store(JsonResponse({'error': 'forbidden'}, status=403))
    if len(request.body) > 16 * 1024:
        return _no_store(JsonResponse({'error': 'request_too_large'}, status=413))
    try:
        body = json.loads(request.body or b'{}')
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _no_store(JsonResponse({'error': 'invalid_json'}, status=400))
    if not isinstance(body, dict) or set(body) != {'request_id', 'operation'}:
        return _no_store(JsonResponse({'error': 'invalid_request'}, status=400))
    try:
        request_id = str(uuid.UUID(body['request_id']))
        if request_id != body['request_id'] or body['operation'] not in {'install', 'update', 'uninstall'}:
            raise ValueError('invalid_request')
        operation, created = create_software_operation_job(
            request.user, endpoint_id, package_id, body['operation'], request_id,
        )
    except PermissionDenied:
        return _no_store(JsonResponse({'error': 'forbidden'}, status=403))
    except SoftwareOperationBlocked as exc:
        status_code = 409 if exc.code != 'request_id_invalid' else 400
        return _no_store(JsonResponse({'error': exc.code}, status=status_code))
    except (ValueError, TypeError, AttributeError):
        return _no_store(JsonResponse({'error': 'invalid_request'}, status=400))
    except (AgentMachine.DoesNotExist, SoftwarePackageRecord.DoesNotExist):
        return _no_store(JsonResponse({'error': 'endpoint_not_found'}, status=404))
    except IntegrityError:
        # A concurrent use of the same globally unique key for another target
        # loses the database uniqueness race and is reported as a conflict.
        return _no_store(JsonResponse({'error': 'request_id_conflict'}, status=409))
    return _no_store(JsonResponse({
        'operation_id': str(operation.pk),
        'job_id': str(operation.job_id) if operation.job_id else None,
        'request_id': str(operation.request_id),
        'status': operation.job.status if operation.job_id else 'history_retained',
        'created': created,
        'schema_version': 2,
    }, status=202 if created else 200))


@require_http_methods(['GET', 'POST'])
@csrf_protect
@never_cache
def software_operation_reconcile(request, operation_id):
    """Record an operator-authorized decision from authenticated inventory; never edits the job."""
    if not _operator_allowed(request.user):
        return _no_store(JsonResponse({'error': 'forbidden'}, status=403))
    if request.method == 'GET':
        from .models import SoftwareOperationReconciliation, SoftwarePackageOperation
        operation = (SoftwarePackageOperation.objects.select_related('job', 'package')
                     .filter(pk=operation_id).first())
        if operation is None or operation.job_id is None:
            return _no_store(JsonResponse({'error': 'software_operation_not_found'}, status=404))
        reconciliation = SoftwareOperationReconciliation.objects.filter(operation=operation).first()
        return _no_store(JsonResponse({
            'operation_id': str(operation.pk), 'job_id': str(operation.job_id),
            'package_id': str(operation.package_id), 'endpoint_id': str(operation.endpoint_uuid_snapshot),
            'machine_id': operation.machine_id_snapshot, 'operation': operation.operation,
            'job_status': operation.job.status, 'job_error_code': operation.job.error_code or None,
            'reconciliation': None if reconciliation is None else {
                'id': str(reconciliation.pk), 'outcome': reconciliation.outcome,
                'evidence': reconciliation.evidence, 'evidence_sha256': reconciliation.evidence_sha256,
                'actor': reconciliation.actor_snapshot, 'created_at': reconciliation.created_at.isoformat(),
            },
        }))
    if request.body and len(request.body) > 1024:
        return _no_store(JsonResponse({'error': 'request_too_large'}, status=413))
    try:
        body = json.loads(request.body or b'{}')
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _no_store(JsonResponse({'error': 'invalid_json'}, status=400))
    if body != {}:
        return _no_store(JsonResponse({'error': 'invalid_request'}, status=400))
    try:
        record, created = reconcile_software_operation(request.user, operation_id)
    except PermissionDenied:
        return _no_store(JsonResponse({'error': 'forbidden'}, status=403))
    except SoftwareReconciliationBlocked as exc:
        return _no_store(JsonResponse({'error': exc.code}, status=409))
    except (AgentJob.DoesNotExist, AgentMachine.DoesNotExist):
        return _no_store(JsonResponse({'error': 'software_operation_not_found'}, status=404))
    except RuntimeError:
        return _no_store(JsonResponse({'error': 'audit_unavailable'}, status=503))
    return _no_store(JsonResponse({
        'reconciliation_id': str(record.pk),
        'operation_id': str(record.operation_id),
        'job_id': str(record.job_id),
        'package_id': str(record.package_id),
        'endpoint_id': str(record.endpoint_uuid_snapshot),
        'machine_id': record.machine_id_snapshot,
        'outcome': record.outcome,
        'evidence': record.evidence,
        'evidence_sha256': record.evidence_sha256,
        'actor': record.actor_snapshot,
        'created_at': record.created_at.isoformat(),
        'created': created,
        'job_history_preserved': True,
    }, status=201 if created else 200))


@require_GET
@never_cache
def software_operation_options(request, endpoint_id):
    """Read-only, endpoint-scoped options. Job creation revalidates every gate."""
    if not _operator_allowed(request.user):
        return _no_store(JsonResponse({'error': 'forbidden'}, status=403))
    endpoint = get_object_or_404(AgentMachine, pk=endpoint_id)
    now = timezone.now()
    heartbeat = InventorySnapshot.objects.filter(
        machine=endpoint, raw_payload__snapshot_source='heartbeat',
        received_at__gte=now - timedelta(minutes=15),
    ).order_by('-received_at', '-created_at', '-pk').first()
    raw = heartbeat.raw_payload if heartbeat and isinstance(heartbeat.raw_payload, dict) else {}
    agent = raw.get('agent') if isinstance(raw.get('agent'), dict) else {}
    raw_capabilities = agent.get('capabilities', [])
    capabilities = {value for value in raw_capabilities if isinstance(value, str)} if isinstance(raw_capabilities, list) else set()
    # Keep physical endpoint identity separate from agent-version/capability
    # confirmation. A rollout can briefly leave a fresh heartbeat reporting
    # the previous version; that must block dispatch, but it is not evidence
    # that the endpoint UUID or machine_id is ambiguous.
    identity_ok = bool(endpoint.is_active and not endpoint.has_terminal_lifecycle and endpoint.machine_id
                       and AgentMachine.objects.filter(machine_id__iexact=endpoint.machine_id).count() == 1
                       and heartbeat and raw.get('machine_id') == endpoint.machine_id)
    heartbeat_agent_version = raw.get('agent_version') if isinstance(raw.get('agent_version'), str) else ''
    agent_version_matches = bool(heartbeat and heartbeat_agent_version == endpoint.agent_version)
    online = bool(endpoint.status == AgentMachine.STATUS_ONLINE and endpoint.last_seen_at
                  and endpoint.last_seen_at >= now - timedelta(minutes=15))
    active_job = AgentJob.objects.filter(endpoint=endpoint, status__in=(
        AgentJob.STATUS_QUEUED, AgentJob.STATUS_SENT, AgentJob.STATUS_RUNNING,
    )).exists()
    items = []
    packages = SoftwarePackageRecord.objects.filter(
        approval_status=SoftwarePackageRecord.STATUS_APPROVED,
        artifact_key__gt='',
    ).select_related('approved_by', 'execution_profile_approved_by').order_by('friendly_name', 'pk')
    for package in packages:
        operations = {}
        for operation in ('install', 'update', 'uninstall'):
            capability = operation_capability(package.package_type, operation)
            reason = ''
            if not identity_ok:
                reason = 'endpoint_identity_invalid'
            elif not online:
                reason = 'endpoint_offline'
            elif active_job:
                reason = 'endpoint_job_conflict'
            elif not package_profile_binding_matches(package) or not package_operation_is_ready(package, operation):
                reason = 'operation_not_configured'
            elif not agent_version_matches or not capability or capability not in capabilities:
                reason = 'agent_capability_unconfirmed'
            elif profile_capability(package.execution_profile) and profile_capability(package.execution_profile) not in capabilities:
                reason = 'agent_profile_capability_unconfirmed'
            else:
                try:
                    operation_policy_snapshot(endpoint, package.package_type, operation)
                except (PublisherPolicyError, ValueError):
                    reason = 'publisher_policy_not_current'
            operations[operation] = {'available': not reason, 'reason': reason, 'capability': capability or ''}
        items.append({
            'id': str(package.pk), 'friendly_name': package.friendly_name,
            'original_filename': package.original_filename, 'package_type': package.package_type,
            'version': package.version or None, 'artifact_sha256': package.sha256,
            'artifact_revision': package.artifact_revision,
            'profile_revision': package.execution_profile_revision,
            'profile_sha256': package.execution_profile_sha256,
            'profile_status': package.execution_profile_status,
            'operations': operations,
        })
    return _no_store(JsonResponse({
        'endpoint': {'id': str(endpoint.pk), 'hostname': endpoint.hostname,
                     'machine_id': endpoint.machine_id, 'status': endpoint.status,
                     'identity_valid': identity_ok, 'online': online, 'active_job': active_job,
                     'registered_agent_version': endpoint.agent_version,
                     'heartbeat_agent_version': heartbeat_agent_version or None,
                     'agent_version_matches': agent_version_matches,
                     'heartbeat_received_at': heartbeat.received_at.isoformat() if heartbeat else None},
        'publisher_policy': (agent.get('software_publisher_policy')
                             if isinstance(agent.get('software_publisher_policy'), dict) else {}),
        'items': items,
    }))


@require_GET
@never_cache
def software_operation_endpoints(request):
    """Bounded, read-only endpoint search for the manual operation form."""
    if not _operator_allowed(request.user):
        return _no_store(JsonResponse({'error': 'forbidden'}, status=403))
    query = str(request.GET.get('q', '')).strip()[:120]
    try:
        page_number = max(1, min(int(request.GET.get('page', '1')), 100000))
    except (TypeError, ValueError):
        return _no_store(JsonResponse({'error': 'invalid_page'}, status=400))
    endpoints = AgentMachine.objects.filter(is_active=True).order_by('hostname', 'pk')
    if query:
        from django.db.models import Q
        try:
            # UUID lookup is exact: never collapse duplicate hostnames or use
            # a partial UUID as an endpoint identity. Both the endpoint UUID
            # and the agent's machine_id use UUID syntax, so check both fields.
            endpoint_uuid = uuid.UUID(query)
        except (TypeError, ValueError, AttributeError):
            endpoints = endpoints.filter(Q(hostname__icontains=query) | Q(machine_id__icontains=query))
        else:
            endpoints = endpoints.filter(Q(pk=endpoint_uuid) | Q(machine_id__iexact=str(endpoint_uuid)))
    page = Paginator(endpoints.only('id', 'hostname', 'machine_id', 'status'), 50).get_page(page_number)
    return _no_store(JsonResponse({
        'items': [{'id': str(endpoint.pk), 'hostname': endpoint.hostname,
                   'machine_id': endpoint.machine_id, 'status': endpoint.status}
                  for endpoint in page.object_list],
        'page': page.number, 'pages': page.paginator.num_pages,
        'has_next': page.has_next(),
    }))


class AgentSoftwareOperationArtifactView(APIView):
    """Machine bearer-authenticated, job-scoped streaming download; no URL credentials."""

    authentication_classes = []
    permission_classes = []

    @transaction.atomic
    def get(self, request, job_id):
        machine = authenticate_agent_token(request)
        if request.GET:
            # The download contract has no query parameters, especially no token.
            return _no_store(Response({'error': 'invalid_request'}, status=400))
        try:
            job, operation, package, handle = validate_software_operation_download(machine, job_id)
        except (SoftwareOperationBlocked, ValueError):
            # Avoid disclosing whether another endpoint owns the job.
            return _no_store(Response({'error': 'operation_artifact_not_found'}, status=404))
        except (ImproperlyConfigured, OSError):
            return _no_store(Response({'error': 'operation_artifact_unavailable'}, status=503))
        event = create_audit_event(
            event_type='software_package.operation_artifact_downloaded',
            title='Agente autenticado baixou artefato da operação',
            description='Download privado associado ao job e à identidade do endpoint.',
            actor_type=AuditEvent.ACTOR_AGENT,
            actor_name='NightOwlAgent', endpoint=machine,
            metadata={
                'job_id': str(job.pk), 'operation_id': str(operation.pk),
                'package_uuid': str(package.pk), 'artifact_sha256': operation.artifact_sha256,
                'artifact_revision': operation.artifact_revision,
            },
        )
        if event is None:
            handle.close()
            return _no_store(Response({'error': 'audit_unavailable'}, status=503))
        response = FileResponse(handle, as_attachment=True,
                                filename=f'{package.pk}.{package.package_type}')
        response['Content-Type'] = 'application/octet-stream'
        response['Content-Length'] = str(package.size_bytes or 0)
        response['X-Software-Artifact-SHA256'] = operation.artifact_sha256
        response['X-Software-Artifact-Revision'] = str(operation.artifact_revision)
        return _no_store(response)


class AgentSoftwareOperationProfileView(APIView):
    """Bearer-authenticated immutable job profile, reauthorized at read time."""

    authentication_classes = []
    permission_classes = []

    @transaction.atomic
    def get(self, request, job_id):
        machine = authenticate_agent_token(request)
        if request.GET:
            return _no_store(Response({'error': 'invalid_request'}, status=400))
        try:
            _job, _operation, profile = validate_software_operation_profile(machine, job_id)
        except (SoftwareOperationBlocked, ValueError):
            return _no_store(Response({'error': 'operation_profile_not_found'}, status=404))
        return _no_store(Response(profile, status=200))


class AgentSoftwareOperationReconciliationView(APIView):
    """Return the latest audited decision for one operation to its owning agent."""

    authentication_classes = []
    permission_classes = []

    def get(self, request, operation_id):
        machine = authenticate_agent_token(request)
        if request.GET:
            return _no_store(Response({'error': 'invalid_request'}, status=400))
        operation = (SoftwarePackageOperation.objects
                     .select_related('job')
                     .filter(pk=operation_id, endpoint_uuid_snapshot=machine.pk,
                             machine_id_snapshot=machine.machine_id,
                             job__endpoint_id=machine.pk)
                     .first())
        if operation is None or operation.job_id is None:
            return _no_store(Response({'error': 'operation_not_found'}, status=404))
        reconciliation = (SoftwareOperationReconciliation.objects
                          .filter(operation=operation)
                          .order_by('-created_at', '-pk')
                          .first())
        evidence_digest = ''
        if reconciliation is not None:
            evidence_digest = hashlib.sha256(json.dumps(
                reconciliation.evidence, sort_keys=True, separators=(',', ':'), ensure_ascii=True,
            ).encode('utf-8')).hexdigest()
        if reconciliation is not None and (
                reconciliation.job_id != operation.job_id
                or reconciliation.package_id != operation.package_id
                or reconciliation.endpoint_uuid_snapshot != operation.endpoint_uuid_snapshot
                or reconciliation.machine_id_snapshot != operation.machine_id_snapshot
                or reconciliation.outcome not in {
                    SoftwareOperationReconciliation.OUTCOME_TARGET_STATE_REACHED,
                    SoftwareOperationReconciliation.OUTCOME_TARGET_STATE_NOT_REACHED,
                }
                or len(reconciliation.evidence_sha256) != 64
                or any(character not in '0123456789abcdef' for character in reconciliation.evidence_sha256)
                or evidence_digest != reconciliation.evidence_sha256):
            return _no_store(Response({'error': 'reconciliation_binding_invalid'}, status=409))
        return _no_store(Response({
            'operation_id': str(operation.pk),
            'job_id': str(operation.job_id),
            'package_id': str(operation.package_id),
            'machine_id': operation.machine_id_snapshot,
            'operation': operation.operation,
            'reconciliation': None if reconciliation is None else {
                'id': str(reconciliation.pk),
                'outcome': reconciliation.outcome,
                'evidence_sha256': reconciliation.evidence_sha256,
            },
        }, status=200))
