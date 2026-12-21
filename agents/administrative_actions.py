"""Closed administrative contracts; no passwords, shell or domain operations."""
import re
import uuid

from django.conf import settings
from config.authz import has_homologated_operations_access, has_policy_execution_access

from .automation import endpoint_identity
from .models import AuditEvent
from .native_actions import OPERATIONAL_ACTIONS, validate_schema


PERMISSIONS = {
    'start_service': 'start_windows_service', 'stop_service': 'stop_windows_service',
    'restart_service': 'restart_windows_service', 'gpupdate': 'refresh_computer_policy',
    'create_local_user': 'create_local_account', 'set_local_user_enabled': 'set_local_account_enabled',
    'reset_local_password': 'reset_local_account_password',
}
SERVICES = frozenset(('start_service', 'stop_service', 'restart_service'))
ACCOUNTS = frozenset(('create_local_user', 'set_local_user_enabled', 'reset_local_password'))
PROTECTED_SERVICES = frozenset(name.casefold() for name in (
    'RpcSs', 'RpcEptMapper', 'DcomLaunch', 'SamSs', 'EventLog', 'WinDefend', 'Sense', 'WdNisSvc',
    'SecurityHealthService', 'wscsvc', 'MpsSvc', 'BFE', 'Winmgmt', 'Schedule', 'WinRM', 'Netlogon',
    'Dnscache', 'Dhcp', 'NlaSvc', 'nsi', 'ProfSvc', 'LSM', 'UserManager', 'Power', 'PlugPlay',
    'EventSystem', 'Appinfo', 'KeyIso', 'CryptSvc', 'gpsvc', 'TrustedInstaller', 'WaaSMedicSvc',
    'wuauserv', 'TermService', 'RemoteRegistry'))
PROTECTED_USERS = frozenset(('administrator', 'administrador', 'guest', 'convidado', 'defaultaccount',
    'wdagutilityaccount', 'krbtgt', 'system', 'localservice', 'networkservice'))


def validate_parameters(action, params):
    definition = OPERATIONAL_ACTIONS.get(action)
    if definition is None:
        raise ValueError('invalid_admin_parameters')
    params = validate_schema(definition.parameter_schema, params, error_code='invalid_admin_parameters')
    if action in SERVICES:
        name = params['service_name']
        if name.casefold() in PROTECTED_SERVICES or name.casefold().startswith('nightowl'):
            raise ValueError('protected_service')
    if action in ACCOUNTS:
        name = params['user_name']
        if name.casefold() in PROTECTED_USERS:
            raise ValueError('protected_or_invalid_local_account')
        if 'account_sid' in params:
            sid = params['account_sid']
            if (any(int(part) > 4294967295 for part in sid.split('-')[4:])
                    or int(sid.rsplit('-', 1)[1]) <= 1000):
                raise ValueError('protected_or_invalid_account_sid')
        if 'secret_reference' in params:
            try:
                if str(uuid.UUID(params['secret_reference'])) != params['secret_reference']:
                    raise ValueError
            except ValueError:
                raise ValueError('invalid_secret_reference') from None
    return dict(params)


def binding(job, operator):
    return {'operator_id': str(operator.pk), 'operator': operator.get_username(),
        'target': endpoint_identity(job.endpoint), 'payload': job.payload,
        'timeout_seconds': job.timeout_seconds, 'expires_at': job.expires_at.isoformat() if job.expires_at else None}


def validate_dispatch(job, operator, creating=False):
    action = job.payload['action_id']
    if not getattr(settings, 'NIGHTOWL_ADMIN_ACTIONS_ENABLED', False):
        raise ValueError('administrative_actions_disabled')
    if action in ACCOUNTS:
        # No credential is issued, queued, resolved or executed until these gates exist.
        raise ValueError('local_account_isolation_unavailable' if action == 'set_local_user_enabled'
                         else 'protected_secret_delivery_unavailable')
    policy_context = isinstance(job.payload.get('policy_context'), dict)
    if policy_context:
        authorized_operator = has_policy_execution_access(operator, (PERMISSIONS.get(action, ''),))
    else:
        authorized_operator = has_homologated_operations_access(operator)
    if not authorized_operator:
        raise PermissionError('administrative_operation_forbidden')
    if action in SERVICES:
        endpoint = job.endpoint
        if not getattr(settings, 'NIGHTOWL_SERVICE_CONTROL_ENABLED', False):
            raise ValueError('service_control_disabled')
        if not endpoint.is_active or endpoint.has_terminal_lifecycle:
            raise ValueError('endpoint_inactive')
        if endpoint.status != endpoint.STATUS_ONLINE:
            raise ValueError('service_endpoint_ineligible')
        if (not endpoint.machine_id
                or endpoint.__class__.objects.filter(machine_id__iexact=endpoint.machine_id).count() != 1):
            raise ValueError('identity_unavailable')
        if endpoint.jobs.filter(status__in=('queued', 'sent', 'running')).exclude(pk=job.pk).exists():
            raise ValueError('job_conflict')
        name = job.payload['parameters']['service_name']
        if name.casefold() in PROTECTED_SERVICES or name.casefold().startswith('nightowl'):
            raise ValueError('admin_resource_not_authorized')
        from .internal_jobs import internal_capability
        if not internal_capability(endpoint, f'operational_action:{action}:1'):
            raise ValueError('action_capability_unconfirmed')
    expected = binding(job, operator)
    if not creating:
        evidence = list(AuditEvent.objects.filter(event_type='job.created', endpoint=job.endpoint,
            metadata__job_id=str(job.pk)).values_list('metadata', flat=True)[:2])
        if len(evidence) != 1 or evidence[0].get('authorization') != expected:
            raise ValueError('admin_authorization_binding_changed')


def validate_completion(action, params, output):
    if action in ACCOUNTS:
        raise ValueError('local_account_execution_blocked')
    common = {'schema_version', 'action_id', 'action_version', 'success'}
    fields = {'service_name', 'state', 'changed'} if action in SERVICES else {'request_accepted', 'processing_confirmed'}
    if (not isinstance(output, dict) or set(output) != common | fields
            or type(output['schema_version']) is not int or output['schema_version'] != 1
            or output['action_id'] != action or type(output['action_version']) is not int
            or output['action_version'] != 1 or output['success'] is not True):
        raise ValueError('invalid_admin_confirmation')
    if action in SERVICES:
        if (output['service_name'] != params['service_name'] or type(output['changed']) is not bool
                or output['state'] != ('Stopped' if action == 'stop_service' else 'Running')):
            raise ValueError('invalid_service_confirmation')
    elif output['request_accepted'] is not True or output['processing_confirmed'] is not False:
        raise ValueError('invalid_policy_confirmation')
