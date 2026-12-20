"""Authenticated read-only printer inventory requests for one endpoint."""
import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from config.authz import has_homologated_operations_access, is_nightowl_operator
from .internal_jobs import (create_internal_job, internal_capability, required_internal_capability,
                            validate_internal_completion, validate_internal_payload)
from .models import AgentJob, AgentMachine, InventorySnapshot
from .lifecycle_jobs import job_contract_parameters

FINAL_STATUSES = {AgentJob.STATUS_COMPLETED, AgentJob.STATUS_FAILED, AgentJob.STATUS_EXPIRED,
                  AgentJob.STATUS_CANCELLED, AgentJob.STATUS_TIMED_OUT, AgentJob.STATUS_UNSUPPORTED,
                  AgentJob.STATUS_INVALID_PARAMETERS, AgentJob.STATUS_INTERRUPTED}


def get_saved_printer_inventory(endpoint):
    snapshot = (InventorySnapshot.objects.filter(machine=endpoint)
        .exclude(raw_payload__collections__printer_inventory__isnull=True)
        .order_by('-received_at').first())
    if snapshot is None or not isinstance(snapshot.raw_payload, dict):
        return None, None, None
    collections = snapshot.raw_payload.get('collections')
    inventory = collections.get('printer_inventory') if isinstance(collections, dict) else None
    if not isinstance(inventory, dict):
        return None, None, snapshot.received_at
    if inventory.get('machine_id') != endpoint.machine_id:
        return {'collection_status': 'identity_mismatch', 'error_code': 'PRINTER_IDENTITY_CHANGED',
                'printers': [], 'total_printers': 0}, None, snapshot.received_at
    collected_at = parse_datetime(inventory.get('collected_at', '')) if isinstance(inventory.get('collected_at'), str) else None
    if (collected_at is None or not timezone.is_aware(collected_at)
            or collected_at > timezone.now() + timedelta(minutes=5)):
        return {'collection_status': 'failed', 'error_code': 'PRINTER_TIMESTAMP_INVALID',
                'printers': [], 'total_printers': 0}, None, snapshot.received_at
    return inventory, collected_at, snapshot.received_at


def validate_printer_inventory_dispatch(job, endpoint, *, protocol_v2):
    """Revalidate the original operator, identity and current authorization at pull time."""
    payload = job_contract_parameters(job)
    if job.job_type != AgentJob.TYPE_COLLECT_PRINTERS or job.endpoint_id != endpoint.pk:
        raise ValueError('printer_job_binding_invalid')
    if not protocol_v2:
        raise ValueError('printer_jobs_v2_required')
    try:
        validate_internal_payload(job.job_type, payload)
    except ValueError as exc:
        raise ValueError('printer_payload_invalid') from exc
    machine_id = str(endpoint.machine_id or '')
    if not machine_id or payload.get('endpoint_machine_id') != machine_id:
        raise ValueError('printer_identity_changed')
    if AgentMachine.objects.filter(machine_id__iexact=machine_id).count() != 1:
        raise ValueError('printer_identity_ambiguous')
    if (not endpoint.is_active or endpoint.has_terminal_lifecycle
            or endpoint.status != AgentMachine.STATUS_ONLINE):
        raise ValueError('printer_endpoint_lifecycle_changed')
    operator = get_user_model().objects.filter(username=job.created_by).first()
    if not _operator_allowed(operator, create=True):
        raise ValueError('printer_operator_authorization_revoked')
    if not getattr(settings, 'NIGHTOWL_PRINTER_INVENTORY_ENABLED', False):
        raise ValueError('printer_collection_disabled')
    if not internal_capability(endpoint, required_internal_capability(job.job_type, payload)):
        raise ValueError('printer_capability_unconfirmed')
    if not (internal_capability(endpoint, 'jobs_protocol_v2')
            or internal_capability(endpoint, 'job_protocol_v2')):
        raise ValueError('printer_jobs_v2_unconfirmed')


def _private(response):
    response['Cache-Control'] = 'no-store, private'
    return response


def _operator_allowed(user, *, create=False):
    return bool(user and user.is_active and is_nightowl_operator(user)
                and user.has_perm('agents.view_agentmachine')
                and user.has_perm('agents.view_agentjob')
                and (not create or has_homologated_operations_access(user)))


def _availability(endpoint):
    if not getattr(settings, 'NIGHTOWL_PRINTER_INVENTORY_ENABLED', False):
        return False, 'collection_disabled'
    if not endpoint.is_active or endpoint.has_terminal_lifecycle:
        return False, 'endpoint_inactive'
    if endpoint.status != AgentMachine.STATUS_ONLINE:
        return False, 'endpoint_offline'
    if (not endpoint.machine_id or AgentMachine.objects.filter(machine_id__iexact=endpoint.machine_id).count() != 1):
        return False, 'identity_unavailable'
    if (not internal_capability(endpoint, required_internal_capability('collect_printers', {'schema_version': 1}))
            or not (internal_capability(endpoint, 'jobs_protocol_v2')
                    or internal_capability(endpoint, 'job_protocol_v2'))):
        return False, 'capability_unconfirmed'
    return True, ''


class PrinterInventoryView(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def _endpoint(self, request, endpoint_id, *, create=False):
        if not _operator_allowed(request.user, create=create):
            return None, _private(Response({'error': 'printer_inventory_forbidden'}, status=403))
        endpoint = AgentMachine.objects.filter(pk=endpoint_id).first()
        if endpoint is None:
            return None, _private(Response({'error': 'endpoint_not_found'}, status=404))
        return endpoint, None

    def get(self, request, endpoint_id, job_id=None):
        endpoint, denied = self._endpoint(request, endpoint_id)
        if denied:
            return denied
        if job_id is not None:
            job = AgentJob.objects.filter(pk=job_id, endpoint=endpoint,
                job_type=AgentJob.TYPE_COLLECT_PRINTERS, created_by=request.user.get_username()).first()
            if job is None:
                return _private(Response({'error': 'printer_inventory_job_not_found'}, status=404))
            response = {'job_id': str(job.pk), 'status': job.status,
                        'created_at': job.created_at.isoformat(),
                        'dispatched_at': job.dispatched_at.isoformat() if job.dispatched_at else None,
                        'finished_at': job.finished_at.isoformat() if job.finished_at else None}
            if job.status in FINAL_STATUSES:
                if job.status == AgentJob.STATUS_COMPLETED and not job.output_truncated:
                    try:
                        result = job.result if isinstance(job.result, dict) else {}
                        validate_internal_completion(job, result)
                        response['inventory'] = result['output']
                    except (ValueError, TypeError, KeyError):
                        return _private(Response({'error': 'printer_inventory_result_invalid'}, status=502))
                else:
                    response['error_code'] = job.error_code or job.status.upper()
            return _private(Response(response))

        allowed, reason = _availability(endpoint)
        allowed = allowed and has_homologated_operations_access(request.user)
        if not allowed and reason == '' and not has_homologated_operations_access(request.user):
            reason = 'printer_operator_forbidden'
        saved, collected_at, received_at = get_saved_printer_inventory(endpoint)
        return _private(Response({'available': allowed, 'reason_code': reason,
            'can_request': has_homologated_operations_access(request.user),
            'machine_id': endpoint.machine_id, 'inventory': saved,
            'collected_at': collected_at.isoformat() if saved and collected_at else None,
            'received_at': received_at.isoformat() if saved and received_at else None}))

    def post(self, request, endpoint_id):
        endpoint, denied = self._endpoint(request, endpoint_id, create=True)
        if denied:
            return denied
        body = request.data
        if not isinstance(body, dict) or set(body) != {'request_id'}:
            return _private(Response({'error': 'invalid_request'}, status=400))
        try:
            request_id = str(uuid.UUID(body['request_id']))
            if request_id != body['request_id']:
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            return _private(Response({'error': 'invalid_request'}, status=400))
        payload = {'schema_version': 1, 'endpoint_machine_id': endpoint.machine_id}
        try:
            with transaction.atomic():
                locked = AgentMachine.objects.select_for_update().get(pk=endpoint.pk)
                duplicate = AgentJob.objects.filter(endpoint=locked, job_type=AgentJob.TYPE_COLLECT_PRINTERS,
                    correlation_id=request_id, created_by=request.user.get_username()).first()
                if duplicate:
                    if duplicate.payload != payload:
                        return _private(Response({'error': 'request_id_conflict'}, status=409))
                    job = duplicate
                else:
                    allowed, reason = _availability(locked)
                    if not allowed:
                        return _private(Response({'error': reason}, status=409))
                    job = create_internal_job(request.user, locked.pk, AgentJob.TYPE_COLLECT_PRINTERS,
                                              payload, request_id=request_id)
        except (ValueError, PermissionError) as exc:
            code = str(exc)
            status_code = 403 if isinstance(exc, PermissionError) else 409
            return _private(Response({'error': code if code in {
                'internal_job_disabled', 'identity_unavailable', 'capability_unconfirmed', 'job_conflict'
            } else 'printer_inventory_unavailable'}, status=status_code))
        except AgentMachine.DoesNotExist:
            return _private(Response({'error': 'endpoint_not_found'}, status=404))
        return _private(Response({'job_id': str(job.pk), 'status': job.status,
                                  'request_id': request_id}, status=202))
