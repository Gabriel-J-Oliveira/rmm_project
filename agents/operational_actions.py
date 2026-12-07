"""DEC-04C.1: closed, versioned actions over the existing jobs protocol."""
import re
from datetime import timedelta
from types import MappingProxyType

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from config.authz import is_nightowl_technical_user
from .internal_jobs import internal_capability
from .models import AgentJob, AgentMachine, AuditEvent
from .services import create_audit_event
from . import administrative_actions as admin
from .native_actions import OPERATIONAL_ACTIONS, validate_schema

CATALOG = MappingProxyType({
    action_id: (action.version, action.required_permissions[0], action.parameter_schema)
    for action_id, action in OPERATIONAL_ACTIONS.items()
})
TIMEOUT_SECONDS = 15


def validate_payload(payload, *, allow_expired_policy_context=False):
    if (not isinstance(payload, dict)
            or set(payload) not in ({'action_id', 'action_version', 'parameters'},
                                    {'action_id', 'action_version', 'parameters', 'policy_context'},
                                    {'action_id', 'action_version', 'parameters', 'restart_context'},
                                    {'action_id', 'action_version', 'parameters', 'restart_context', 'policy_context'})):
        raise ValueError('invalid_action_envelope')
    action = payload['action_id']
    if not isinstance(action, str) or action not in CATALOG:
        raise ValueError('unknown_action')
    version, _, schema = CATALOG[action]
    if type(payload['action_version']) is not int or payload['action_version'] != version:
        raise ValueError('unsupported_action_version')
    params = payload['parameters']
    if action in admin.PERMISSIONS:
        return {'action_id': action, 'action_version': version, 'parameters': admin.validate_parameters(action, params)}
    if action == 'windows_update_install':
        from .windows_update import validate_install_parameters
        normalized = {'action_id': action, 'action_version': version,
                      'parameters': validate_install_parameters(params)}
        if 'policy_context' in payload:
            from .windows_update import validate_policy_context
            normalized['policy_context'] = validate_policy_context(
                payload['policy_context'], allow_expired=allow_expired_policy_context)
        return normalized
    if action == 'windows_restart':
        from .restart_management import normalize_parameters
        policy_context = payload.get('policy_context')
        normalized = {'action_id': action, 'action_version': version,
                      'parameters': normalize_parameters(params, policy=bool(policy_context))}
        if policy_context:
            from .windows_update import validate_policy_context
            normalized['policy_context'] = validate_policy_context(
                policy_context, allow_expired=allow_expired_policy_context)
        if 'restart_context' in payload:
            context = payload['restart_context']
            if not isinstance(context, dict) or set(context) != {
                    'intent_id', 'phase', 'sequence', 'machine_id', 'mode', 'actor', 'session_snapshot', 'expires_at'}:
                raise ValueError('restart_context_invalid')
            normalized['restart_context'] = context
        return normalized
    if action == 'printer_profile_operation':
        normalized = {'action_id': action, 'action_version': version,
                      'parameters': validate_schema(schema, params)}
        from .printer_operations import validate_parameters
        normalized['parameters'] = validate_parameters(normalized['parameters'])
        return normalized
    if action == 'disk_cleanup':
        from .disk_cleanup import normalize_parameters
        context = payload.get('policy_context')
        params = normalize_parameters(payload['parameters'])
        if params['mode'] == 'policy':
            if not isinstance(context, dict):
                raise ValueError('disk_cleanup_policy_context_missing')
            from .windows_update import validate_policy_context
            normalized = {'action_id': action, 'action_version': version, 'parameters': params,
                          'policy_context': validate_policy_context(
                              context, allow_expired=allow_expired_policy_context)}
            return normalized
        if 'policy_context' in payload:
            raise ValueError('disk_cleanup_invalid_policy_context')
        return {'action_id': action, 'action_version': version, 'parameters': params}
    if action == 'run_approved_script':
        from .script_library import validate_reference
        normalized = {'action_id': action, 'action_version': version, 'parameters': validate_reference(params)}
        if 'policy_context' in payload:
            from .windows_update import validate_policy_context
            normalized['policy_context'] = validate_policy_context(
                payload['policy_context'], allow_expired=allow_expired_policy_context)
        return normalized
    if 'policy_context' in payload:
        raise ValueError('invalid_action_envelope')
    return {'action_id': action, 'action_version': version,
            'parameters': validate_schema(schema, params)}


def authorize(operator, action):
    if (not operator or not operator.is_active or not is_nightowl_technical_user(operator)
            or not operator.has_perm('agents.add_agentjob') or not operator.has_perm(CATALOG[action][1])):
        raise PermissionError('action_forbidden')


def authorize_scope(operator, endpoint, action, parameters=None):
    """When enabled, scope every action to an explicit endpoint, identity and operator."""
    if not getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTION_SCOPED_ONLY', False):
        return
    scopes = getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTION_SCOPES', {})
    scope = scopes.get(str(endpoint.pk)) if isinstance(scopes, dict) else None
    if (not isinstance(scope, dict) or not {'machine_id', 'operator_ids', 'actions'} <= set(scope)
            or set(scope) - {'machine_id', 'operator_ids', 'actions', 'scripts'}):
        raise PermissionError('action_scope_forbidden')
    if action == 'run_approved_script':
        scripts = scope.get('scripts')
        params = parameters if isinstance(parameters, dict) else {}
        identity = f"{params.get('script_id')}:{params.get('script_version')}:{params.get('sha256')}"
        if (not isinstance(scripts, list) or not scripts or
                any(not isinstance(item, str) or not re.fullmatch(r'[a-z0-9_]+:[1-9][0-9]*:[0-9a-f]{64}', item) for item in scripts)
                or identity not in scripts):
            raise PermissionError('action_scope_forbidden')
    operators, actions = scope['operator_ids'], scope['actions']
    if (not isinstance(scope['machine_id'], str) or not scope['machine_id'] or
            scope['machine_id'] != endpoint.machine_id or
            not isinstance(operators, list) or not operators or
            any(not isinstance(item, str) or not item.isascii() or not item.isdecimal() for item in operators) or
            not isinstance(actions, list) or not actions or
            any(not isinstance(item, str) or item not in CATALOG for item in actions) or
            str(operator.pk) not in operators or action not in actions):
        raise PermissionError('action_scope_forbidden')


def validate_dispatch(job, *, creating=False):
    payload = validate_payload(job.payload)
    operator = get_user_model().objects.filter(username=job.created_by).first()
    authorize(operator, payload['action_id'])
    if not getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED', False):
        raise ValueError('operational_actions_disabled')
    authorize_scope(operator, job.endpoint, payload['action_id'], payload['parameters'])
    if payload['action_id'] != 'windows_restart':
        from .restart_management import has_active_restart, job_mutates_endpoint
        if job_mutates_endpoint(job) and has_active_restart(job.endpoint):
            raise ValueError('restart_operation_conflict')
    if payload['action_id'] in admin.PERMISSIONS:
        admin.validate_dispatch(job, operator, creating)
    if payload['action_id'] == 'disk_cleanup':
        if (payload['parameters']['mode'] in {'execute', 'policy'}
                and not operator.has_perm('agents.change_agentmachine')):
            raise PermissionError('action_forbidden')
        from .disk_cleanup import validate_dispatch as validate_disk_cleanup_dispatch
        validate_disk_cleanup_dispatch(job, creating=creating)
    endpoint = job.endpoint
    capability = ('windows_update_install:1' if payload['action_id'] == 'windows_update_install'
                  else 'disk_cleanup:1' if payload['action_id'] == 'disk_cleanup'
                  else 'windows_restart:1' if payload['action_id'] == 'windows_restart'
                  else f"operational_action:{payload['action_id']}:{payload['action_version']}")
    if payload['action_id'] == 'run_approved_script':
        from .script_library import capability as script_capability, resolve
        capability = script_capability(resolve(payload['parameters']['script_id'], payload['parameters']['script_version']))
    if (not endpoint.machine_id or AgentMachine.objects.filter(machine_id__iexact=endpoint.machine_id).count() != 1
            or not internal_capability(endpoint, capability)):
        raise ValueError('action_capability_unconfirmed')
    maximum_timeout = (14400 if payload['action_id'] == 'windows_update_install'
                       else 120 if payload['action_id'] == 'printer_profile_operation'
                       else 3900 if payload['action_id'] == 'windows_restart'
                       else 900 if payload['action_id'] == 'disk_cleanup' else TIMEOUT_SECONDS)
    if payload['action_id'] == 'run_approved_script':
        from .script_library import resolve
        maximum_timeout = resolve(payload['parameters']['script_id'], payload['parameters']['script_version']).timeout_seconds
    if job.timeout_seconds is None or not 5 <= job.timeout_seconds <= maximum_timeout:
        raise ValueError('invalid_action_timeout')
    if payload['action_id'] == 'windows_update_install':
        from .windows_update import (assert_no_unreconciled_windows_update,
                                     validate_policy_parameters, validate_preview_binding)
        assert_no_unreconciled_windows_update(endpoint, exclude_job_id=job.pk)
        if 'policy_context' in payload:
            try:
                occurrence = job.automation_occurrence
            except Exception:
                raise ValueError('execution_policy_occurrence_missing') from None
            if str(occurrence.pk) != payload['policy_context']['occurrence_id']:
                raise ValueError('execution_policy_occurrence_mismatch')
            validate_policy_parameters(payload['parameters'])
        else:
            validate_preview_binding(job.endpoint, payload['parameters'], actor_name=job.created_by)
    if payload['action_id'] == 'disk_cleanup':
        from .disk_cleanup import assert_no_unresolved_cleanup
        if payload['parameters']['mode'] in {'execute', 'policy'}:
            assert_no_unresolved_cleanup(endpoint, exclude_job_id=job.pk)
    if payload['action_id'] == 'windows_restart':
        from .restart_management import validate_job_dispatch
        validate_job_dispatch(job, creating=creating)
    if payload['action_id'] == 'run_approved_script':
        from .script_library import validate_dispatch as validate_script_dispatch
        validate_script_dispatch(job, payload['parameters'])
    if payload['action_id'] == 'printer_profile_operation':
        from .printer_operations import validate_printer_dispatch
        validate_printer_dispatch(job, creating=creating)


@transaction.atomic
def create_action_job(operator, endpoint_id, payload, *, request_id=''):
    payload = validate_payload(payload)
    authorize(operator, payload['action_id'])
    endpoint = AgentMachine.objects.select_for_update().get(pk=endpoint_id)
    if request_id:
        existing = AgentJob.objects.filter(endpoint=endpoint, job_type='operational_action',
            correlation_id=request_id, created_by=operator.get_username()).first()
        if existing:
            if existing.payload != payload:
                raise ValueError('request_id_conflict')
            return existing
    from .native_actions import get_action
    action = get_action(payload['action_id'], payload['action_version'])
    timeout_seconds = action.timeout_seconds if action else TIMEOUT_SECONDS
    if payload['action_id'] == 'run_approved_script':
        from .script_library import resolve
        timeout_seconds = resolve(payload['parameters']['script_id'], payload['parameters']['script_version']).timeout_seconds
    job = AgentJob(endpoint=endpoint, job_type='operational_action', payload=payload,
        created_by=operator.get_username(), timeout_seconds=timeout_seconds,
        expires_at=timezone.now() + timedelta(minutes=15), correlation_id=request_id)
    validate_dispatch(job, creating=True)
    if endpoint.jobs.filter(status__in=('queued', 'sent', 'running')).exists():
        raise ValueError('job_conflict')
    job.save()
    create_audit_event(event_type='job.created', title='Acao operacional autorizada',
        description=payload['action_id'], endpoint=endpoint, actor_type=AuditEvent.ACTOR_USER,
        actor_name=operator.get_username(), metadata={'job_id': str(job.pk), 'request_id': request_id, **payload,
            **({'authorization': admin.binding(job, operator)} if payload['action_id'] in admin.PERMISSIONS else {})})
    return job


def validate_completion(job, result):
    if not isinstance(job.payload, dict):
        raise ValueError('invalid_action_envelope')
    # A revoked script cannot start again, but its final evidence must still ACK.
    if job.payload.get('action_id') == 'run_approved_script':
        from .script_library import validate_completion as validate_script_completion
        if (set(job.payload) != {'action_id', 'action_version', 'parameters'}
                or type(job.payload['action_version']) is not int or job.payload['action_version'] != 1):
            raise ValueError('invalid_action_envelope')
        if not isinstance(result, dict) or result.get('machine_id') != job.endpoint.machine_id or result.get('output_truncated'):
            raise ValueError('invalid_action_confirmation')
        validate_script_completion(job.payload['parameters'], result.get('output'))
        return
    payload = validate_payload(job.payload, allow_expired_policy_context=True)
    if not isinstance(result, dict) or result.get('machine_id') != job.endpoint.machine_id or result.get('output_truncated'):
        raise ValueError('invalid_action_confirmation')
    output = result.get('output')
    if payload['action_id'] in admin.PERMISSIONS:
        admin.validate_completion(payload['action_id'], payload['parameters'], output)
        return
    if payload['action_id'] == 'windows_update_install':
        from .windows_update import validate_install_result
        validate_install_result(job, output)
        return
    if payload['action_id'] == 'printer_profile_operation':
        from .printer_operations import validate_printer_completion
        validate_printer_completion(job, result)
        return
    if payload['action_id'] == 'disk_cleanup':
        from .disk_cleanup import validate_result
        validate_result(job, output)
        return
    if payload['action_id'] == 'windows_restart':
        from .restart_management import _validate_agent_output
        _validate_agent_output(job, output)
        return
    common = {'schema_version', 'action_id', 'action_version', 'success'}
    fields = {'service_name', 'state'} if payload['action_id'] == 'query_service' else set()
    if (not isinstance(output, dict) or set(output) != common | fields
            or type(output['schema_version']) is not int or output['schema_version'] != 1
            or output['action_id'] != payload['action_id'] or type(output['action_version']) is not int
            or output['action_version'] != payload['action_version'] or output['success'] is not True):
        raise ValueError('invalid_action_confirmation')
    if fields and (output['service_name'] != payload['parameters']['service_name'] or
            output['state'] not in ('Stopped', 'StartPending', 'StopPending', 'Running', 'ContinuePending', 'PausePending', 'Paused')):
        raise ValueError('invalid_service_confirmation')


class OperationalActionView(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request, endpoint_id):
        body = request.data if isinstance(request.data, dict) else {}
        if body.get('action_id') == 'windows_restart':
            from .restart_management import create_restart_intent
            request_id = body.get('request_id')
            if not request_id:
                import uuid
                request_id = str(uuid.uuid4())
            try:
                intent, job = create_restart_intent(request.user, endpoint_id,
                    body.get('parameters'), request_id, request=request)
            except PermissionError:
                return Response({'error': 'action_forbidden'}, status=403)
            except AgentMachine.DoesNotExist:
                return Response({'error': 'endpoint_not_found'}, status=404)
            except ValueError as exc:
                return Response({'error': str(exc)}, status=409)
            return Response({'intent_id': str(intent.pk), 'job_id': str(job.pk) if job else None,
                             'status': intent.status}, status=201)
        try:
            job = create_action_job(request.user, endpoint_id, request.data)
        except PermissionError:
            return Response({'error': 'action_forbidden'}, status=403)
        except AgentMachine.DoesNotExist:
            return Response({'error': 'endpoint_not_found'}, status=404)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)
        return Response({'job_id': str(job.pk), 'status': job.status}, status=201)
