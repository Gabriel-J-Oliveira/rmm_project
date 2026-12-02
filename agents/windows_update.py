"""Fail-closed contracts for Windows Update previews and typed installs."""
import hashlib
import json
import re
from datetime import datetime, timedelta

from django.conf import settings
from django.utils import timezone
from django.db import transaction
from django.contrib.auth import get_user_model
from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from config.authz import is_nightowl_technical_user

UPDATE_ID = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.I | re.ASCII)
RESULT_STATES = {
    'available', 'download_completed', 'installed_verified', 'reboot_pending',
    'recoverable_failure', 'permanent_failure', 'result_unknown', 'already_current',
}
PREVIEW_MAX_AGE = timedelta(minutes=30)
MAX_SELECTED_UPDATES = 50


def validate_install_parameters(value):
    manual_fields = {'preview_job_id', 'selected_updates', 'confirm_install', 'reboot_behavior'}
    policy_fields = {'selection_mode', 'categories', 'reboot_behavior'}
    if not isinstance(value, dict):
        raise ValueError('invalid_windows_update_parameters')
    if set(value) == policy_fields:
        categories = value['categories']
        if (value['selection_mode'] != 'categories' or value['reboot_behavior'] != 'report_only'
                or not isinstance(categories, list) or not 1 <= len(categories) <= 3
                or any(item not in {'security', 'critical', 'quality'} for item in categories)
                or len(set(categories)) != len(categories)):
            raise ValueError('invalid_windows_update_policy_parameters')
        return {'selection_mode': 'categories', 'categories': sorted(categories),
                'reboot_behavior': 'report_only'}
    if set(value) != manual_fields:
        raise ValueError('invalid_windows_update_parameters')
    preview_id = value['preview_job_id']
    if not isinstance(preview_id, str) or not UPDATE_ID.fullmatch(preview_id):
        raise ValueError('invalid_windows_update_preview')
    selected = value['selected_updates']
    if (not isinstance(selected, list) or not 1 <= len(selected) <= MAX_SELECTED_UPDATES
            or type(value['confirm_install']) is not bool or value['confirm_install'] is not True
            or value['reboot_behavior'] != 'report_only'):
        raise ValueError('invalid_windows_update_selection')
    normalized, seen = [], set()
    for row in selected:
        if (not isinstance(row, dict) or set(row) != {'update_id', 'revision', 'category'}
                or not isinstance(row['update_id'], str) or not UPDATE_ID.fullmatch(row['update_id'])
                or type(row['revision']) is not int or not 1 <= row['revision'] <= 2147483647
                or row['category'] not in {'security', 'critical', 'quality'}):
            raise ValueError('invalid_windows_update_selection')
        identity = row['update_id'].lower()
        if identity in seen:
            raise ValueError('duplicate_windows_update')
        seen.add(identity)
        normalized.append({'update_id': identity, 'revision': row['revision'], 'category': row['category']})
    return {'preview_job_id': preview_id.lower(), 'selected_updates': normalized,
            'confirm_install': True, 'reboot_behavior': 'report_only'}


def preview_updates(job, *, require_fresh=True):
    """Extract a bounded, identity-bound update preview from a completed scan job."""
    if (not job or job.job_type != 'windows_update_scan' or job.status != 'completed'
            or job.output_truncated or not job.result_received_at
            or (require_fresh and job.result_received_at < timezone.now() - PREVIEW_MAX_AGE)
            or not isinstance(job.result, dict)):
        raise ValueError('windows_update_preview_stale_or_unconfirmed')
    envelope = job.result
    output = envelope.get('output') if isinstance(envelope.get('output'), dict) else envelope
    if envelope.get('machine_id') != job.endpoint.machine_id or output.get('machine_id') != job.endpoint.machine_id:
        raise ValueError('identity_unavailable')
    if output.get('available_updates_error'):
        raise ValueError('windows_update_source_unavailable')
    rows = output.get('available_updates')
    if not isinstance(rows, list) or len(rows) > 200:
        raise ValueError('windows_update_preview_invalid')
    normalized = {}
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get('update_id'), str)
                or not UPDATE_ID.fullmatch(row['update_id']) or type(row.get('revision')) is not int
                or row['revision'] < 1 or row.get('category') not in {'security', 'critical', 'quality'}
                or row.get('excluded') is not False):
            continue
        key = row['update_id'].lower()
        if key in normalized:
            raise ValueError('windows_update_preview_conflict')
        normalized[key] = {'update_id': key, 'revision': row['revision'],
                           'category': row['category'], 'title': str(row.get('title') or '')[:300],
                           'kb_ids': [str(kb)[:20] for kb in row.get('kb_ids', [])[:10]
                                      if isinstance(kb, str)] if isinstance(row.get('kb_ids'), list) else []}
    return normalized


def validate_preview_binding(endpoint, parameters, *, actor_name=''):
    from .models import AgentJob
    params = validate_install_parameters(parameters)
    preview = AgentJob.objects.filter(pk=params['preview_job_id'], endpoint=endpoint).first()
    if actor_name and (not preview or preview.created_by != actor_name):
        raise ValueError('windows_update_preview_not_owned')
    available = preview_updates(preview)
    for selected in params['selected_updates']:
        observed = available.get(selected['update_id'])
        if (not observed or observed['revision'] != selected['revision']
                or observed['category'] != selected['category']):
            raise ValueError('windows_update_selection_changed')
    if (not getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED', False)
            or not getattr(settings, 'NIGHTOWL_WINDOWS_UPDATE_INSTALL_ENABLED', False)):
        raise ValueError('windows_update_install_disabled')
    allowed = {str(item) for item in getattr(settings, 'NIGHTOWL_WINDOWS_UPDATE_INSTALL_ALLOWED_ENDPOINT_IDS', ())}
    if str(endpoint.pk) not in allowed:
        raise ValueError('windows_update_endpoint_not_allowed')


def validate_policy_parameters(parameters):
    normalized = validate_install_parameters(parameters)
    if normalized.get('selection_mode') != 'categories':
        raise ValueError('invalid_windows_update_policy_parameters')
    if (not getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED', False)
            or not getattr(settings, 'NIGHTOWL_WINDOWS_UPDATE_INSTALL_ENABLED', False)):
        raise ValueError('windows_update_install_disabled')
    return normalized


def validate_policy_context(value, *, allow_expired=False):
    if not isinstance(value, dict) or set(value) != {
            'occurrence_id', 'revision', 'expires_at', 'conditions', 'condition_handling'}:
        raise ValueError('invalid_windows_update_policy_context')
    if (not isinstance(value['occurrence_id'], str) or not UPDATE_ID.fullmatch(value['occurrence_id'])
            or type(value['revision']) is not int or value['revision'] < 1
            or value['condition_handling'] not in {'wait', 'ignore'}):
        raise ValueError('invalid_windows_update_policy_context')
    try:
        expiry = datetime.fromisoformat(value['expires_at'].replace('Z', '+00:00'))
        if timezone.is_naive(expiry) or (not allow_expired and expiry <= timezone.now()):
            raise ValueError('invalid_windows_update_policy_context')
        from .execution_policies import validate_conditions
        conditions = validate_conditions(value['conditions'])
    except (AttributeError, TypeError, ValueError):
        raise ValueError('invalid_windows_update_policy_context') from None
    return {'occurrence_id': value['occurrence_id'].lower(), 'revision': value['revision'],
            'expires_at': expiry.isoformat(), 'conditions': conditions,
            'condition_handling': value['condition_handling']}


def _known_install_result(job, result):
    if not isinstance(result, dict) or not isinstance(result.get('output'), dict):
        return False
    try:
        validate_install_result(job, result['output'])
    except (ValueError, TypeError, AttributeError, KeyError):
        return False
    return not any(row.get('status') == 'result_unknown' for row in result['output']['updates'])


def _late_receipt_reconciles(job):
    from .models import AgentJobResultReceipt
    receipts = list(AgentJobResultReceipt.objects.filter(job=job).order_by('received_at'))
    if not receipts or any(receipt.conflict_count or receipt.last_conflict_at for receipt in receipts):
        return False
    for receipt in receipts:
        payloads = [receipt.first_payload]
        payloads.extend(receipt.progressions.order_by('received_at').values_list('payload', flat=True))
        for payload in payloads:
            if isinstance(payload, dict) and payload.get('status') == 'completed':
                if _known_install_result(job, payload.get('result')):
                    return True
    return False


def windows_update_unreconciled_job(endpoint, *, exclude_job_id=None):
    """Return an unresolved WUA install, including uncertain late results."""
    from .models import AgentJob
    jobs = AgentJob.objects.filter(endpoint=endpoint, job_type=AgentJob.TYPE_OPERATIONAL_ACTION,
        payload__action_id='windows_update_install').order_by('created_at', 'pk')
    if exclude_job_id:
        jobs = jobs.exclude(pk=exclude_job_id)
    active = {AgentJob.STATUS_QUEUED, AgentJob.STATUS_SENT, AgentJob.STATUS_RUNNING}
    uncertain = {AgentJob.STATUS_TIMED_OUT, AgentJob.STATUS_INTERRUPTED, AgentJob.STATUS_EXPIRED,
                 AgentJob.STATUS_FAILED, AgentJob.STATUS_CANCELLED}
    for job in jobs:
        if job.status in active:
            return job
        if job.status == AgentJob.STATUS_COMPLETED:
            if _known_install_result(job, job.result) or _late_receipt_reconciles(job):
                continue
            return job
        if job.status in uncertain and (job.dispatched_at or job.started_at):
            if _known_install_result(job, job.result) or _late_receipt_reconciles(job):
                continue
            return job
    return None


def assert_no_unreconciled_windows_update(endpoint, *, exclude_job_id=None):
    if windows_update_unreconciled_job(endpoint, exclude_job_id=exclude_job_id):
        raise ValueError('windows_update_result_reconciliation_required')


def validate_install_result(job, output):
    from .models import AgentJob
    params = validate_install_parameters(job.payload.get('parameters', {}))
    common = {'schema_version', 'action_id', 'action_version', 'success', 'machine_id',
              'preview_job_id', 'selection_state', 'updates', 'reboot_pending',
              'reboot_pending_reasons', 'policy_condition'}
    if (not isinstance(output, dict) or set(output) != common
            or output.get('schema_version') != 1 or output.get('action_id') != 'windows_update_install'
            or output.get('action_version') != 1 or output.get('success') is not True
            or output.get('machine_id') != job.endpoint.machine_id
            or output.get('preview_job_id') != params.get('preview_job_id', '')
            or output.get('selection_state') not in {'updates_selected', 'no_updates_available'}
            or (params.get('selected_updates') and output.get('selection_state') != 'updates_selected')
            or type(output.get('reboot_pending')) is not bool
            or not isinstance(output.get('reboot_pending_reasons'), list)
            or len(output['reboot_pending_reasons']) > 20
            or not isinstance(output.get('updates'), list)):
        raise ValueError('windows_update_result_invalid')
    policy_context = job.payload.get('policy_context') if isinstance(job.payload, dict) else None
    policy_condition = output.get('policy_condition')
    if policy_context:
        if (not isinstance(policy_condition, dict)
                or set(policy_condition) != {'state', 'reason', 'evaluated_at', 'operator', 'rules'}
                or policy_condition.get('state') not in {'met', 'not_met', 'indeterminate'}
                or policy_condition.get('operator') not in {'all', 'any'}
                or not isinstance(policy_condition.get('rules'), list)):
            raise ValueError('windows_update_result_invalid')
        if policy_condition['state'] != 'met' and any(
                not isinstance(row, dict) or row.get('status') not in {'available', 'download_completed'}
                for row in output['updates']):
            raise ValueError('windows_update_result_invalid')
    elif policy_condition is not None:
        raise ValueError('windows_update_result_invalid')
    expected = ({(item['update_id'], item['revision']) for item in params['selected_updates']}
                if 'selected_updates' in params else None)
    manual_preview = None
    if expected is not None:
        manual_preview = AgentJob.objects.filter(pk=params['preview_job_id'], endpoint=job.endpoint).first()
        if (not manual_preview or manual_preview.created_by != job.created_by
                or manual_preview.result_received_at > job.created_at):
            raise ValueError('windows_update_result_mismatch')
        # A valid install may take hours; result reconciliation must remain bound to
        # the preview authorized at job creation, not reject it merely for aging.
        manual_preview_rows = preview_updates(manual_preview, require_fresh=False)
    received = set()
    for row in output['updates']:
        if (not isinstance(row, dict) or set(row) != {'update_id', 'revision', 'category', 'status', 'hresult'}
                or not isinstance(row.get('update_id'), str) or type(row.get('revision')) is not int
                or row.get('category') not in {'security', 'critical', 'quality'}
                or row.get('status') not in RESULT_STATES
                or not isinstance(row.get('hresult'), str) or len(row['hresult']) > 20):
            raise ValueError('windows_update_result_invalid')
        identity = (row['update_id'].lower(), row['revision'])
        if ((expected is not None and identity not in expected) or identity in received):
            raise ValueError('windows_update_result_mismatch')
        if expected is None and row['category'] not in params['categories']:
            raise ValueError('windows_update_result_invalid')
        if expected is not None:
            selected_preview = manual_preview_rows.get(identity[0])
            if (not selected_preview or selected_preview['revision'] != identity[1]
                    or selected_preview['category'] != row['category']):
                raise ValueError('windows_update_result_mismatch')
        received.add(identity)
    if expected is not None and received != expected:
        raise ValueError('windows_update_result_incomplete')


def preview_digest(rows):
    """Stable digest useful for audit and UI concurrency checks; contains no secrets."""
    canonical = json.dumps(rows, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


class WindowsUpdateView(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def _endpoint(self, request, endpoint_id):
        from .models import AgentMachine
        if (not request.user.is_active or not is_nightowl_technical_user(request.user)
                or not request.user.has_perm('agents.view_agentmachine')
                or not request.user.has_perm('agents.add_agentjob')):
            return None, Response({'error': 'windows_update_forbidden'}, status=403)
        endpoint = AgentMachine.objects.filter(pk=endpoint_id).first()
        if endpoint is None:
            return None, Response({'error': 'endpoint_not_found'}, status=404)
        return endpoint, None

    def get(self, request, endpoint_id, job_id=None):
        endpoint, denied = self._endpoint(request, endpoint_id)
        if denied:
            return denied
        from .models import AgentJob
        if not job_id:
            return Response({'endpoint_id': str(endpoint.pk), 'machine_id': endpoint.machine_id,
                'install_enabled': bool(getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED', False)
                    and getattr(settings, 'NIGHTOWL_WINDOWS_UPDATE_INSTALL_ENABLED', False)
                    and request.user.has_perm('agents.change_agentmachine')
                    and str(endpoint.pk) in {str(value) for value in getattr(settings, 'NIGHTOWL_WINDOWS_UPDATE_INSTALL_ALLOWED_ENDPOINT_IDS', ())}),
                'install_capability': __import__('agents.internal_jobs', fromlist=['internal_capability'])
                    .internal_capability(endpoint, 'windows_update_install:1')})
        job = AgentJob.objects.filter(pk=job_id, endpoint=endpoint,
            created_by=request.user.get_username()).first()
        if not job or (job.job_type != 'windows_update_scan' and not (
                job.job_type == 'operational_action' and isinstance(job.payload, dict)
                and job.payload.get('action_id') == 'windows_update_install')):
            return Response({'error': 'windows_update_job_not_found'}, status=404)
        if job.created_by != request.user.get_username():
            return Response({'error': 'windows_update_job_not_found'}, status=404)
        body = {'job_id': str(job.pk), 'status': job.status,
                'created_at': job.created_at.isoformat(),
                'started_at': job.started_at.isoformat() if job.started_at else None,
                'finished_at': job.finished_at.isoformat() if job.finished_at else None,
                'error_code': job.error_code or ''}
        if job.status == AgentJob.STATUS_COMPLETED:
            try:
                if job.job_type == 'windows_update_scan':
                    rows = preview_updates(job)
                    body.update({'updates': list(rows.values()), 'preview_sha256': preview_digest(list(rows.values())),
                                 'reboot_pending': bool((job.result.get('output') or {}).get('reboot_pending'))})
                else:
                    from .operational_actions import validate_completion
                    validate_completion(job, job.result)
                    body['result'] = job.result.get('output')
            except (ValueError, TypeError, AttributeError):
                body.update({'status': AgentJob.STATUS_FAILED, 'error_code': 'WINDOWS_UPDATE_RESULT_UNCONFIRMED'})
        return Response(body)

    @transaction.atomic
    def post(self, request, endpoint_id):
        endpoint, denied = self._endpoint(request, endpoint_id)
        if denied:
            return denied
        # Serialize preview idempotency and installs for this endpoint across DB sessions.
        from .models import AgentMachine
        endpoint = AgentMachine.objects.select_for_update().get(pk=endpoint.pk)
        body = request.data
        if not isinstance(body, dict) or body.get('action') not in {'preview', 'install'}:
            return Response({'error': 'invalid_windows_update_request'}, status=400)
        try:
            request_id = str(__import__('uuid').UUID(body.get('request_id', '')))
            if request_id != body.get('request_id'):
                raise ValueError('invalid_request_id')
            from .automation import endpoint_identity, known_v2
            endpoint_identity(endpoint)
            if not known_v2(endpoint):
                return Response({'error': 'jobs_v2_capability_unconfirmed'}, status=409)
            if body['action'] == 'preview':
                if set(body) != {'action', 'request_id'}:
                    raise ValueError('invalid_windows_update_request')
                from .models import AgentJob, AuditEvent
                existing = AgentJob.objects.filter(endpoint=endpoint, job_type='windows_update_scan',
                    created_by=request.user.get_username(), correlation_id=request_id).first()
                if existing:
                    return Response({'job_id': str(existing.pk), 'status': existing.status}, status=200)
                if endpoint.jobs.filter(status__in=('queued', 'sent', 'running')).exists():
                    return Response({'error': 'job_conflict'}, status=409)
                from .automation import endpoint_identity, known_v2
                endpoint_identity(endpoint)
                if not known_v2(endpoint):
                    return Response({'error': 'jobs_v2_capability_unconfirmed'}, status=409)
                job = AgentJob.objects.create(endpoint=endpoint, job_type='windows_update_scan',
                    payload={}, created_by=request.user.get_username(), correlation_id=request_id,
                    timeout_seconds=900, expires_at=timezone.now() + timedelta(minutes=30))
                from .services import create_audit_event
                create_audit_event(event_type='windows_update.preview_requested',
                    title='Prévia Windows Update solicitada', description='Consulta de atualizações sem instalação.',
                    endpoint=endpoint, actor_type=AuditEvent.ACTOR_USER,
                    actor_name=request.user.get_username(), metadata={'job_id': str(job.pk), 'request_id': request_id})
                return Response({'job_id': str(job.pk), 'status': job.status}, status=202)

            allowed = {str(item) for item in getattr(settings, 'NIGHTOWL_WINDOWS_UPDATE_INSTALL_ALLOWED_ENDPOINT_IDS', ())}
            if (set(body) != {'action', 'request_id', 'preview_job_id', 'preview_sha256', 'selected_updates', 'confirm_install'}
                    or not getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED', False)
                    or not getattr(settings, 'NIGHTOWL_WINDOWS_UPDATE_INSTALL_ENABLED', False)
                    or not request.user.has_perm('agents.change_agentmachine')
                    or str(endpoint.pk) not in allowed):
                return Response({'error': 'windows_update_install_disabled'}, status=409)
            params = validate_install_parameters({'preview_job_id': body['preview_job_id'],
                'selected_updates': body['selected_updates'], 'confirm_install': body['confirm_install'],
                'reboot_behavior': 'report_only'})
            from .models import AgentJob
            preview = AgentJob.objects.select_for_update().filter(pk=params['preview_job_id'], endpoint=endpoint,
                created_by=request.user.get_username()).first()
            rows = preview_updates(preview)
            payload_rows = list(rows.values())
            digest = body.get('preview_sha256')
            if not isinstance(digest, str) or digest != preview_digest(payload_rows):
                return Response({'error': 'windows_update_preview_changed'}, status=409)
            from .operational_actions import create_action_job
            job = create_action_job(request.user, endpoint.pk, {
                'action_id': 'windows_update_install', 'action_version': 1, 'parameters': params,
            }, request_id=request_id)
            return Response({'job_id': str(job.pk), 'status': job.status,
                'action_id': 'windows_update_install', 'preview_job_id': params['preview_job_id']}, status=202)
        except PermissionError:
            return Response({'error': 'windows_update_forbidden'}, status=403)
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            code = str(error)
            if code not in {'invalid_windows_update_request', 'invalid_request_id',
                    'invalid_windows_update_parameters', 'invalid_windows_update_preview',
                    'invalid_windows_update_selection', 'duplicate_windows_update',
                    'windows_update_preview_stale_or_unconfirmed', 'identity_unavailable',
                    'windows_update_preview_not_owned',
                    'windows_update_preview_invalid', 'windows_update_preview_conflict',
                    'windows_update_source_unavailable',
                    'windows_update_selection_changed', 'windows_update_install_disabled',
                    'windows_update_endpoint_not_allowed', 'operational_actions_disabled',
                    'action_capability_unconfirmed', 'job_conflict', 'request_id_conflict'}:
                code = 'invalid_windows_update_request'
            return Response({'error': code}, status=409 if code not in {
                'invalid_windows_update_request', 'invalid_request_id', 'invalid_windows_update_parameters',
                'invalid_windows_update_selection', 'duplicate_windows_update'} else 400)
