"""Fail-closed dispatch and reconciliation for approved printer profiles."""
import hashlib
import json
import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from django.db.models import F
from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from config.authz import is_nightowl_technical_user
from .internal_jobs import internal_capability
from .models import AgentJob, AgentMachine, AuditEvent, AgentJobResultReceipt
from .printer_profiles import PrinterProfileError, approved_printer_profile_snapshot
from .services import create_audit_event

ACTION_ID = 'printer_profile_operation'
ACTION_VERSION = 2
OPERATIONS = {'install', 'update', 'repair', 'remove', 'verify'}
ACTIVE = {AgentJob.STATUS_QUEUED, AgentJob.STATUS_SENT, AgentJob.STATUS_RUNNING}
UNCERTAIN = {AgentJob.STATUS_TIMED_OUT, AgentJob.STATUS_INTERRUPTED, AgentJob.STATUS_EXPIRED,
             AgentJob.STATUS_FAILED, AgentJob.STATUS_CANCELLED}


def _authorized_operator(operator, *, read=False):
    return bool(operator and operator.is_active and is_nightowl_technical_user(operator)
                and (operator.has_perm('agents.view_agentmachine') and operator.has_perm('agents.view_agentjob')
                     and operator.has_perm('agents.view_printerprofile') if read
                     else operator.has_perm('agents.add_agentjob'))
                and (read or operator.has_perm('agents.change_agentmachine')
                     and operator.has_perm('agents.view_printerprofile')))


def _endpoint_allowed(endpoint):
    if not getattr(settings, 'NIGHTOWL_PRINTER_OPERATIONS_ENABLED', False):
        return False, 'printer_operations_disabled'
    allowed_ids = getattr(settings, 'NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS', ())
    try:
        allowed = {str(uuid.UUID(str(value))) for value in allowed_ids}
    except (ValueError, TypeError, AttributeError):
        return False, 'printer_operations_configuration_invalid'
    if not allowed or str(endpoint.pk) not in allowed:
        return False, 'printer_endpoint_not_allowed'
    machine_id = str(endpoint.machine_id or '')
    if not machine_id or AgentMachine.objects.filter(machine_id__iexact=machine_id).count() != 1:
        return False, 'printer_identity_ambiguous'
    if not endpoint.is_active or endpoint.has_terminal_lifecycle:
        return False, 'printer_endpoint_inactive'
    if endpoint.status != AgentMachine.STATUS_ONLINE:
        return False, 'printer_endpoint_offline'
    if not internal_capability(endpoint, f'operational_action:{ACTION_ID}:{ACTION_VERSION}'):
        return False, 'printer_operation_capability_unconfirmed'
    if not (internal_capability(endpoint, 'jobs_protocol_v2')
            or internal_capability(endpoint, 'job_protocol_v2')):
        return False, 'printer_operation_jobs_v2_unconfirmed'
    return True, ''


def _snapshot(profile_id, revision, *, lock=False):
    try:
        profile_id = str(uuid.UUID(str(profile_id)))
    except (ValueError, TypeError, AttributeError):
        raise ValueError('printer_profile_reference_invalid') from None
    if type(revision) is not int or revision < 1:
        raise ValueError('printer_profile_reference_invalid')
    if lock:
        from .models import PrinterProfile
        profile = PrinterProfile.objects.select_for_update().filter(pk=profile_id).first()
        if profile is None:
            raise ValueError('printer_profile_not_found')
    try:
        item = approved_printer_profile_snapshot(profile_id, revision)
    except PrinterProfileError as exc:
        raise ValueError(exc.code) from None
    config = item['configuration']
    connection = config.get('connection', {})
    driver = config.get('driver', {})
    # The agent service cannot impersonate an interactive user. Never silently
    # turn a user-scoped profile into a machine-scoped operation.
    if connection.get('scope') != 'machine':
        raise ValueError('printer_user_scope_unsupported')
    if driver.get('strategy') == 'approved_package':
        # Driver package execution is a separate, signed software operation.
        raise ValueError('printer_driver_package_execution_not_supported')
    if connection.get('type') == 'tcp_ip' and driver.get('strategy') != 'preinstalled':
        raise ValueError('printer_tcp_driver_must_be_preinstalled')
    if (connection.get('type') == 'tcp_ip' and connection.get('protocol') == 'lpr'
            and connection.get('protocol_parameters', {}).get('port') != 515):
        raise ValueError('printer_lpr_port_unsupported')
    if connection.get('type') == 'shared_unc' and driver.get('strategy') not in {'server_managed', 'preinstalled'}:
        raise ValueError('printer_driver_strategy_unsupported')
    return item


def _validate_profile_binding(job):
    try:
        params = job.payload['parameters']
        snapshot = json.loads(params['profile_snapshot_json'])
        current = _snapshot(snapshot['profile_id'], snapshot['revision'], lock=True)
    except (KeyError, TypeError, ValueError):
        raise ValueError('printer_profile_authorization_revoked') from None
    if current != snapshot:
        raise ValueError('printer_profile_snapshot_changed')
    return snapshot


def validate_parameters(parameters):
    if (not isinstance(parameters, dict) or set(parameters) != {
            'operation', 'request_id', 'confirmed_endpoint_id', 'profile_snapshot_json',
            'endpoint_machine_id', 'operator_snapshot'}
            or not isinstance(parameters.get('operation'), str) or parameters['operation'] not in OPERATIONS
            or not isinstance(parameters.get('request_id'), str)
            or not isinstance(parameters.get('confirmed_endpoint_id'), str)
            or not isinstance(parameters.get('endpoint_machine_id'), str) or not parameters['endpoint_machine_id']
            or not isinstance(parameters.get('operator_snapshot'), str) or not parameters['operator_snapshot']
            or not isinstance(parameters.get('profile_snapshot_json'), str)
            or len(parameters['profile_snapshot_json'].encode('utf-8')) > 16384):
        raise ValueError('printer_operation_parameters_invalid')
    try:
        request_id = str(uuid.UUID(parameters['request_id']))
        endpoint_id = str(uuid.UUID(parameters['confirmed_endpoint_id']))
        snapshot = json.loads(parameters['profile_snapshot_json'])
    except (ValueError, TypeError, AttributeError, json.JSONDecodeError):
        raise ValueError('printer_operation_parameters_invalid') from None
    if (request_id != parameters['request_id'] or endpoint_id != parameters['confirmed_endpoint_id']
            or not isinstance(snapshot, dict)
            or set(snapshot) != {'profile_id', 'revision', 'configuration_sha256', 'configuration'}
            or _canonical_snapshot(snapshot) != parameters['profile_snapshot_json']):
        raise ValueError('printer_operation_snapshot_invalid')
    return parameters


def _canonical_snapshot(snapshot):
    return json.dumps(snapshot, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def validate_printer_dispatch(job, *, creating=False):
    payload = job.payload if isinstance(job.payload, dict) else {}
    if (job.job_type != AgentJob.TYPE_OPERATIONAL_ACTION
            or payload.get('action_id') != ACTION_ID or payload.get('action_version') != ACTION_VERSION
            or set(payload) != {'action_id', 'action_version', 'parameters'}):
        raise ValueError('printer_operation_binding_invalid')
    params = payload.get('parameters')
    if (not isinstance(params, dict) or set(params) != {'operation', 'request_id', 'confirmed_endpoint_id',
                                                        'profile_snapshot_json', 'endpoint_machine_id', 'operator_snapshot'}
            or params.get('operation') not in OPERATIONS
            or params.get('confirmed_endpoint_id') != str(job.endpoint_id)
            or params.get('request_id') != job.correlation_id):
        raise ValueError('printer_operation_parameters_invalid')
    validate_parameters(params)
    endpoint = job.endpoint
    if params.get('endpoint_machine_id') != endpoint.machine_id:
        raise ValueError('printer_identity_changed')
    operator = get_user_model().objects.filter(username=job.created_by).first()
    read_only_verify = params.get('operation') == 'verify'
    if (not _authorized_operator(operator, read=read_only_verify)
            or params.get('operator_snapshot') != job.created_by):
        raise ValueError('printer_operator_authorization_revoked')
    if not getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED', False):
        raise ValueError('operational_actions_disabled')
    # Scoped-only deployments still bind read-only verification to the same
    # endpoint/operator/action tuple; the operation value remains `verify`.
    from .operational_actions import authorize_scope
    authorize_scope(operator, endpoint, ACTION_ID, params)
    allowed, reason = _endpoint_allowed(endpoint)
    if not allowed:
        raise ValueError(reason)
    _validate_profile_binding(job)
    # Campaign control and pull share the printer scheduler row lock. This
    # serializes pause/cancel against the exact instant a campaign job is sent.
    from .printer_campaigns import validate_printer_campaign_job_for_dispatch
    validate_printer_campaign_job_for_dispatch(job)
    if endpoint.jobs.filter(status__in=ACTIVE).exclude(pk=job.pk).exists():
        raise ValueError('job_conflict')


@transaction.atomic
def create_printer_operation_job(operator, endpoint_id, profile_id, revision, operation,
                                 request_id, confirmed_endpoint_id, *, read_only_campaign_verification=False):
    read_only_verify = bool(read_only_campaign_verification and operation == 'verify')
    if (read_only_verify and not _authorized_operator(operator, read=True)) or (
            not read_only_verify and not _authorized_operator(operator)):
        raise PermissionError('printer_operation_forbidden')
    try:
        request_uuid = uuid.UUID(str(request_id))
        endpoint_uuid = uuid.UUID(str(endpoint_id))
    except (TypeError, ValueError, AttributeError):
        raise ValueError('printer_request_invalid') from None
    if str(request_uuid) != request_id or operation not in OPERATIONS or confirmed_endpoint_id != str(endpoint_uuid):
        raise ValueError('printer_confirmation_invalid')
    from .printer_campaigns import lock_printer_scheduler_state, printer_campaign_limits
    lock_printer_scheduler_state()
    endpoint = AgentMachine.objects.select_for_update().filter(pk=endpoint_uuid).first()
    if endpoint is None:
        raise AgentMachine.DoesNotExist
    existing = AgentJob.objects.filter(endpoint=endpoint, job_type=AgentJob.TYPE_OPERATIONAL_ACTION,
        correlation_id=request_id, created_by=operator.get_username()).first()
    profile = _snapshot(profile_id, revision, lock=True)
    params = {'operation': operation, 'request_id': request_id,
              'confirmed_endpoint_id': confirmed_endpoint_id,
              'profile_snapshot_json': _canonical_snapshot(profile),
              'endpoint_machine_id': endpoint.machine_id,
              'operator_snapshot': operator.get_username()}
    if existing:
        if (existing.payload.get('action_id') != ACTION_ID
                or existing.payload.get('parameters') != params):
            raise ValueError('request_id_conflict')
        return existing
    campaign_limits = printer_campaign_limits()
    if operation == 'verify':
        active_verifications = AgentJob.objects.filter(job_type=AgentJob.TYPE_OPERATIONAL_ACTION,
            payload__action_id=ACTION_ID, payload__parameters__operation='verify', status__in=ACTIVE).count()
        if active_verifications >= campaign_limits['verification_concurrency']:
            raise ValueError('printer_verification_concurrency_limit')
    else:
        active_printer_jobs = AgentJob.objects.filter(job_type=AgentJob.TYPE_OPERATIONAL_ACTION,
            payload__action_id=ACTION_ID, payload__parameters__operation__in=['install', 'update', 'repair', 'remove'],
            status__in=ACTIVE).count()
        if active_printer_jobs >= campaign_limits['global_concurrency']:
            raise ValueError('printer_global_concurrency_limit')
    allowed, reason = _endpoint_allowed(endpoint)
    if not allowed:
        raise ValueError(reason)
    if not getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED', False):
        raise ValueError('operational_actions_disabled')
    # A read-only verification is the only safe way to reconcile an uncertain
    # mutation. It may run while a conflict receipt exists, but never authorizes
    # a second state-changing operation.
    if operation == 'verify':
        # Verification has its own bounded read-only pool, but remains mutually
        # exclusive with every other active job for the same endpoint.
        if endpoint.jobs.filter(status__in=ACTIVE).exists():
            raise ValueError('job_conflict')
    else:
        assert_no_unreconciled_printer_operation(endpoint)
        if endpoint.jobs.filter(status__in=ACTIVE).exists():
            raise ValueError('job_conflict')
    payload = {'action_id': ACTION_ID, 'action_version': ACTION_VERSION, 'parameters': params}
    job = AgentJob(endpoint=endpoint, job_type=AgentJob.TYPE_OPERATIONAL_ACTION,
        payload=payload, created_by=operator.get_username(), timeout_seconds=120,
        expires_at=timezone.now() + timedelta(minutes=15), correlation_id=request_id)
    validate_printer_dispatch(job, creating=True)
    job.save()
    audit = create_audit_event(event_type='printer.operation.requested',
        title='Operação de impressão solicitada', description=operation,
        endpoint=endpoint, actor_type=AuditEvent.ACTOR_USER,
        actor_name=operator.get_username(), metadata={'job_id': str(job.pk),
            'request_id': request_id, 'profile_id': profile['profile_id'],
            'revision': profile['revision'], 'configuration_sha256': profile['configuration_sha256'],
            'operation': operation})
    if audit is None:
        raise ValueError('printer_operation_audit_persist_failed')
    return job


def validate_printer_completion(job, result):
    payload = job.payload if isinstance(job.payload, dict) else {}
    params = payload.get('parameters') if isinstance(payload.get('parameters'), dict) else {}
    try:
        snapshot = json.loads(params.get('profile_snapshot_json', '{}'))
    except (TypeError, ValueError):
        snapshot = {}
    output = result.get('output') if isinstance(result, dict) else None
    configuration = snapshot.get('configuration') if isinstance(snapshot, dict) else None
    connection = configuration.get('connection') if isinstance(configuration, dict) else None
    expected_queue = ((connection or {}).get('path') if (connection or {}).get('type') == 'shared_unc'
                      else (connection or {}).get('queue_name'))
    operation = params.get('operation')
    connection_type = (connection or {}).get('type')
    allowed_states = ({
        'install': {'verified', 'pending_install', 'partial', 'divergent', 'inconclusive'},
        'update': {'verified', 'pending_install', 'partial', 'divergent', 'inconclusive'},
        'repair': {'verified', 'pending_install', 'partial', 'divergent', 'inconclusive'},
        'remove': {'removed', 'not_present', 'pending_remove', 'partial', 'divergent', 'inconclusive'},
        'verify': {'verified', 'removed', 'not_present', 'pending_install', 'pending_remove',
                   'partial', 'divergent', 'inconclusive'},
    }.get(operation, set()))
    output_state = output.get('state') if isinstance(output, dict) else None
    valid_success_states = {'verified', 'removed', 'not_present', 'pending_install', 'pending_remove'}
    valid_error_codes = {'printer_operation_partial', 'printer_state_inconclusive',
                         'printer_external_management_conflict'}
    evidence = output.get('evidence') if isinstance(output, dict) else None
    def valid_observation(value):
        if not isinstance(value, dict) or set(value) != {
                'observation', 'context', 'session_effectiveness', 'queue', 'port'}:
            return False
        if (value.get('observation') not in {'present', 'absent', 'divergent', 'partial', 'unavailable'}
                or value.get('context') not in {'service', 'unavailable'}
                or value.get('session_effectiveness') not in {'unknown', 'unavailable', 'not_applicable'}):
            return False
        queue = value.get('queue')
        if queue is not None and (not isinstance(queue, dict) or set(queue) != {
                'name', 'driver_name', 'driver_architecture', 'port_name', 'computer_name', 'shared', 'share_name'}
                or any(item is not None and (not isinstance(item, str) or len(item) > 512)
                       for key, item in queue.items() if key != 'shared')
                or type(queue.get('shared')) is not bool):
            return False
        port = value.get('port')
        if port is not None and (not isinstance(port, dict) or set(port) != {
                'name', 'port_monitor', 'protocol', 'address', 'port_number',
                'lpr_queue_name', 'lpr_byte_counting'}
                or any(port.get(key) is not None and (not isinstance(port.get(key), str)
                    or len(port[key]) > 512) for key in ('name', 'port_monitor', 'protocol', 'address', 'lpr_queue_name'))
                or (port.get('port_number') is not None and type(port['port_number']) is not int)
                or (port.get('lpr_byte_counting') is not None and type(port['lpr_byte_counting']) is not bool)):
            return False
        return True
    evidence_valid = (isinstance(evidence, dict) and set(evidence) == {'before', 'after'}
                      and valid_observation(evidence.get('before')) and valid_observation(evidence.get('after')))
    before = evidence.get('before') if evidence_valid else {}
    after = evidence.get('after') if evidence_valid else {}
    state_contract_valid = False
    if evidence_valid and output_state in allowed_states:
        if output_state in {'pending_install', 'pending_remove'}:
            expected_pending_state = 'pending_remove' if operation == 'remove' else 'pending_install'
            state_contract_valid = (connection_type == 'shared_unc' and output_state == expected_pending_state
                and output.get('requires_logon') is True
                and after.get('session_effectiveness') == 'unavailable'
                and after.get('context') == 'service')
        elif output_state == 'verified':
            expected_port_name = 'NW-' + hashlib.sha256(
                params.get('profile_snapshot_json', '').encode('utf-8')).hexdigest().upper()[:24]
            state_contract_valid = (connection_type == 'tcp_ip' and after.get('observation') == 'present'
                and after.get('session_effectiveness') == 'not_applicable'
                and isinstance(after.get('queue'), dict)
                and after['queue'].get('name', '').casefold() == (expected_queue or '').casefold()
                and after['queue'].get('driver_name') == (configuration.get('driver') or {}).get('name')
                and after['queue'].get('driver_architecture') == ({'x64': 'Windows x64', 'x86': 'Windows NT x86',
                    'arm64': 'Windows ARM64'}.get((configuration.get('driver') or {}).get('architecture')))
                and after['queue'].get('port_name') == expected_port_name
                and isinstance(after.get('port'), dict)
                and after['port'].get('port_monitor') == 'Standard TCP/IP Port'
                and after['port'].get('protocol') == connection.get('protocol')
                and after['port'].get('address') == connection.get('address')
                and (connection.get('protocol') != 'raw' or
                     after['port'].get('port_number') == (connection.get('protocol_parameters') or {}).get('port'))
                and (connection.get('protocol') != 'lpr' or
                     (after['port'].get('port_number') == 515
                      and after['port'].get('lpr_queue_name') == (connection.get('protocol_parameters') or {}).get('remote_queue_name')
                      and after['port'].get('lpr_byte_counting') is (connection.get('protocol_parameters') or {}).get('byte_counting'))))
        elif output_state == 'removed':
            state_contract_valid = (connection_type == 'tcp_ip' and after.get('observation') == 'absent'
                and after.get('session_effectiveness') == 'not_applicable'
                and operation == 'remove' and before.get('observation') == 'present')
        elif output_state == 'not_present':
            state_contract_valid = (connection_type == 'tcp_ip' and after.get('observation') == 'absent'
                and after.get('session_effectiveness') == 'not_applicable' and operation in {'verify', 'remove'})
        else:
            state_contract_valid = (output.get('success') is False
                and output.get('error_code') in valid_error_codes
                and output.get('requires_logon') is False)
    if (payload.get('action_id') != ACTION_ID or not isinstance(result, dict)
            or result.get('machine_id') != params.get('endpoint_machine_id')
            or not isinstance(output, dict)
            or set(output) != {'schema_version', 'action_id', 'action_version', 'success', 'machine_id',
                               'profile_id', 'revision', 'configuration_sha256', 'operation', 'state',
                               'queue_name', 'changed', 'requires_logon', 'error_code', 'evidence'}
            or output.get('schema_version') != 2 or output.get('action_id') != ACTION_ID
            or output.get('action_version') != ACTION_VERSION or type(output.get('success')) is not bool
            or output.get('machine_id') != params.get('endpoint_machine_id')
            or output.get('profile_id') != snapshot.get('profile_id')
            or output.get('revision') != snapshot.get('revision')
            or output.get('configuration_sha256') != snapshot.get('configuration_sha256')
            or output.get('operation') != operation
            or output_state not in allowed_states or not state_contract_valid
            or not isinstance(expected_queue, str) or not isinstance(output.get('queue_name'), str)
            or len(output['queue_name']) > 512
            or output['queue_name'].casefold() != expected_queue.casefold()
            or (output.get('success') is True) != (output_state in valid_success_states)
            or (output.get('error_code') != '' if output.get('success') else output.get('error_code') not in valid_error_codes)
            or type(output.get('changed')) is not bool
            or output.get('requires_logon') is not (output_state in {'pending_install', 'pending_remove'})):
        raise ValueError('printer_operation_confirmation_invalid')
    return True


def _valid_result(job, result):
    try:
        validate_printer_completion(job, result)
        return True
    except (ValueError, TypeError, AttributeError):
        return False


def _late_receipt_reconciles(job):
    for receipt in AgentJobResultReceipt.objects.filter(job=job).order_by('received_at'):
        if receipt.conflict_count or receipt.last_conflict_at:
            return False
        candidates = [receipt.first_payload, *receipt.progressions.order_by('received_at').values_list('payload', flat=True)]
        if any(isinstance(item, dict) and item.get('status') == AgentJob.STATUS_COMPLETED
               and _valid_result(job, item.get('result')) for item in candidates):
            return True
    return False


def can_accept_late_result(job, result):
    if (job.status not in UNCERTAIN or not (job.dispatched_at or job.started_at)
            or not _valid_result(job, result)):
        return False
    receipts = AgentJobResultReceipt.objects.filter(job=job)
    return not receipts.filter(conflict_count__gt=0).exists() and not receipts.filter(last_conflict_at__isnull=False).exists()


def unreconciled_printer_operation(endpoint, *, exclude_job_id=None):
    jobs = AgentJob.objects.filter(endpoint=endpoint, job_type=AgentJob.TYPE_OPERATIONAL_ACTION,
        payload__action_id=ACTION_ID).order_by('created_at', 'pk')
    if exclude_job_id:
        jobs = jobs.exclude(pk=exclude_job_id)
    for job in jobs:
        receipts = AgentJobResultReceipt.objects.filter(job=job)
        if receipts.filter(conflict_count__gt=0).exists() or receipts.filter(last_conflict_at__isnull=False).exists():
            return job
        if job.status in ACTIVE:
            return job
        if job.status == AgentJob.STATUS_COMPLETED and (_valid_result(job, job.result) or _late_receipt_reconciles(job)):
            continue
        if job.status in UNCERTAIN and (job.dispatched_at or job.started_at):
            if _valid_result(job, job.result) or _late_receipt_reconciles(job):
                continue
            return job
    return None


def assert_no_unreconciled_printer_operation(endpoint, *, exclude_job_id=None):
    if unreconciled_printer_operation(endpoint, exclude_job_id=exclude_job_id):
        raise ValueError('printer_operation_reconciliation_required')


def _private(response):
    response['Cache-Control'] = 'no-store, private'
    return response


class PrinterOperationView(APIView):
    """Session-authenticated, CSRF-protected endpoint operations over AgentJob."""
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def _endpoint(self, request, endpoint_id, *, mutate=False):
        if not _authorized_operator(request.user, read=not mutate):
            from rest_framework.response import Response
            return None, _private(Response({'error': 'printer_operation_forbidden'}, status=403))
        endpoint = AgentMachine.objects.filter(pk=endpoint_id).first()
        if endpoint is None:
            from rest_framework.response import Response
            return None, _private(Response({'error': 'endpoint_not_found'}, status=404))
        return endpoint, None

    def get(self, request, endpoint_id, job_id=None):
        endpoint, denied = self._endpoint(request, endpoint_id)
        if denied:
            return denied
        if job_id:
            job = AgentJob.objects.filter(pk=job_id, endpoint=endpoint,
                job_type=AgentJob.TYPE_OPERATIONAL_ACTION, payload__action_id=ACTION_ID,
                created_by=request.user.get_username()).first()
            if job is None:
                return _private(Response({'error': 'printer_operation_not_found'}, status=404))
            body = {'job_id': str(job.pk), 'status': job.status, 'error_code': job.error_code or '',
                    'created_at': job.created_at.isoformat(),
                    'dispatched_at': job.dispatched_at.isoformat() if job.dispatched_at else None,
                    'started_at': job.started_at.isoformat() if job.started_at else None,
                    'finished_at': job.finished_at.isoformat() if job.finished_at else None,
                    'result': job.result if job.status == AgentJob.STATUS_COMPLETED else None,
                    'reconciliation_required': bool(unreconciled_printer_operation(endpoint))}
            return _private(Response(body))
        allowed, reason = _endpoint_allowed(endpoint)
        if allowed and getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTION_SCOPED_ONLY', False):
            from .operational_actions import authorize_scope
            try:
                authorize_scope(request.user, endpoint, ACTION_ID, {})
            except PermissionError:
                allowed, reason = False, 'action_scope_forbidden'
        profiles = []
        if request.user.has_perm('agents.view_printerprofile'):
            from .models import PrinterProfile, PrinterProfileRevision
            rows = PrinterProfileRevision.objects.select_related('profile').filter(
                status=PrinterProfileRevision.STATUS_APPROVED,
                profile__status=PrinterProfile.STATUS_APPROVED,
                profile__current_revision=F('revision')).order_by('friendly_name', 'profile_id')[:500]
            for revision in rows:
                try:
                    snapshot = _snapshot(revision.profile_id, revision.revision)
                except ValueError:
                    continue
                profiles.append({'profile_id': snapshot['profile_id'], 'revision': snapshot['revision'],
                    'friendly_name': revision.friendly_name,
                    'configuration_sha256': snapshot['configuration_sha256'],
                    'configuration': snapshot['configuration']})
        recent = AgentJob.objects.filter(endpoint=endpoint, job_type=AgentJob.TYPE_OPERATIONAL_ACTION,
            payload__action_id=ACTION_ID).order_by('-created_at')[:20]
        return _private(Response({'available': allowed, 'reason_code': reason,
            'machine_id': endpoint.machine_id, 'profiles': profiles,
            'reconciliation_required': bool(unreconciled_printer_operation(endpoint)),
            'reconciliation_verify_allowed': True,
            'history': [{'job_id': str(job.pk), 'status': job.status, 'error_code': job.error_code or '',
                         'created_at': job.created_at.isoformat(), 'operation':
                         (job.payload.get('parameters') or {}).get('operation', '')}
                        for job in recent]}))

    def post(self, request, endpoint_id):
        endpoint, denied = self._endpoint(request, endpoint_id, mutate=True)
        if denied:
            return denied
        body = request.data
        required = {'profile_id', 'revision', 'operation', 'request_id', 'confirmed_endpoint_id'}
        if not isinstance(body, dict) or set(body) != required:
            return _private(Response({'error': 'printer_request_invalid'}, status=400))
        try:
            job = create_printer_operation_job(request.user, endpoint.pk, body['profile_id'],
                body['revision'], body['operation'], body['request_id'], body['confirmed_endpoint_id'])
        except PermissionError:
            return _private(Response({'error': 'printer_operation_forbidden'}, status=403))
        except AgentMachine.DoesNotExist:
            return _private(Response({'error': 'endpoint_not_found'}, status=404))
        except ValueError as exc:
            code = str(exc)
            return _private(Response({'error': code}, status=409 if code in {
                'printer_operations_disabled', 'printer_endpoint_not_allowed', 'printer_endpoint_offline',
                'printer_identity_ambiguous', 'printer_operation_capability_unconfirmed', 'job_conflict',
                'printer_operation_reconciliation_required', 'printer_profile_snapshot_changed',
                'printer_profile_authorization_revoked'} else 400))
        return _private(Response({'job_id': str(job.pk), 'status': job.status,
                                  'request_id': job.correlation_id}, status=202))
