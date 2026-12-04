"""Closed, repository-owned script catalog and audited governance APIs."""
import hashlib
import re
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from types import MappingProxyType

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.utils import timezone
from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from config.authz import is_nightowl_technical_user
from .models import AgentMachine, AgentJob, ApprovedScriptVersion, AuditEvent
from .services import create_audit_event


@dataclass(frozen=True)
class ScriptVersion:
    script_id: str
    version: int
    sha256: str
    name: str
    description: str
    category: str
    parameter_schema: dict
    result_schema: dict
    content_file: str
    timeout_seconds: int = 15
    max_output_bytes: int = 8192
    runtime: str = 'windows_powershell_5_1'
    risk: str = 'low'
    effect: str = 'read_only'
    permission: str = 'agents.execute_approvedscriptversion'
    automation_approved: bool = True
    execution_context: str = 'agent_service_identity'
    execution_modes: tuple = ('manual', 'automation')

    @property
    def provenance(self):
        return f'agents/approved_scripts/{self.content_file}'

    @property
    def trust_binding(self):
        return 'signed_agent_release_bundle'

    @property
    def approved(self):
        return _status(self) == ApprovedScriptVersion.STATUS_APPROVED


def _object(properties, required=()):
    return {'type': 'object', 'properties': properties, 'required': list(required),
            'additionalProperties': False}


def _string(title, **kwargs):
    return {'type': 'string', 'title': title, **kwargs}


_DEFINITIONS = (
    ScriptVersion('environment_diagnostic', 1,
        '8791bd2ddb422912abfa6c8909062b7c386fc5645bd7fc801992c4f816293521',
        'Ambiente Windows', 'Versão do PowerShell e horário UTC do endpoint.', 'diagnostics',
        _object({}), _object({'utc': _string('UTC', maxLength=40),
                              'powershell_version': _string('PowerShell', maxLength=32)},
                            ('utc', 'powershell_version')),
        'environment_diagnostic_v1.ps1', timeout_seconds=120, max_output_bytes=4096),
    ScriptVersion('connectivity_dns', 1, '1b7a6d2653d88ea2df2d76c0e1f4e87bd0e5c30c7ed48d84570a8bfe2b10d757',
        'Conectividade e DNS', 'Consulta DNS para um nome de host informado; não executa comandos remotos.',
        'network', _object({'hostname': _string('Hostname', minLength=1, maxLength=253,
                 pattern=r'^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$')},
                 ('hostname',)),
        _object({'hostname': _string('Hostname', maxLength=253),
                 'resolution': {'type': 'string', 'enum': ['resolved', 'not_resolved']},
                 'addresses': {'type': 'array', 'maxItems': 8, 'items': _string('Address', maxLength=64)}},
                 ('hostname', 'resolution', 'addresses')),
        'connectivity_dns_v1.ps1', timeout_seconds=60, max_output_bytes=8192),
    ScriptVersion('domain_secure_channel', 1, 'd2e5b9e96e15a17a5046694afe5381ac0b60da7b61df32549ebc33b36024d75f',
        'Domínio e canal seguro', 'Consulta somente leitura do domínio associado e do canal seguro.',
        'identity', _object({}),
        _object({'computer_name': _string('Computador', maxLength=128),
                 'domain': _string('Domínio', maxLength=255),
                 'secure_channel': {'type': 'string', 'enum': ['secure', 'not_secure', 'unknown']}},
                 ('computer_name', 'domain', 'secure_channel')),
        'domain_secure_channel_v1.ps1', timeout_seconds=60, max_output_bytes=4096),
    ScriptVersion('printer_spooler', 1, '15a7f939bbe761ce21108cb986966767c67c4080fa6460657f30580b15dd270d',
        'Impressão e Spooler', 'Consulta o estado do Spooler e a contagem local de filas; não altera serviços.',
        'printing', _object({}),
        _object({'spooler_state': {'type': 'string', 'enum': ['Running', 'Stopped', 'Other', 'Unknown']},
                 'startup_type': {'type': 'string', 'enum': ['Automatic', 'Manual', 'Disabled', 'Other', 'Unknown']},
                 'queue_count': {'type': 'integer', 'minimum': 0, 'maximum': 10000}},
                 ('spooler_state', 'startup_type', 'queue_count')),
        'printer_spooler_v1.ps1', timeout_seconds=60, max_output_bytes=4096),
    ScriptVersion('storage_diagnostic', 1, 'b10f0a5569e88e91b9f19c74ff8c7196443d529678f0043c0c73ca48c09a2e6c',
        'Armazenamento', 'Consulta volumes locais fixos e espaço livre, sem acessar arquivos de usuário.',
        'storage', _object({}),
        _object({'volumes': {'type': 'array', 'maxItems': 32, 'items': _object({
            'drive': _string('Unidade', minLength=2, maxLength=2, pattern=r'^[A-Z]:$'),
            'filesystem': _string('Sistema de arquivos', maxLength=32),
            'free_bytes': {'type': 'integer', 'minimum': 0},
            'total_bytes': {'type': 'integer', 'minimum': 0}},
            ('drive', 'filesystem', 'free_bytes', 'total_bytes'))}}, ('volumes',)),
        'storage_diagnostic_v1.ps1', timeout_seconds=60, max_output_bytes=16384),
    ScriptVersion('connectivity_dns', 2, '857cb587cd3ac5d5c01554e7e6ce82ed18dc8873cc3d9bcb00159354e8608031',
        'Conectividade e DNS', 'Consulta DNS com distinção entre ausência confirmada e falha de consulta.',
        'network', _object({'hostname': _string('Hostname', minLength=1, maxLength=253,
                 pattern=r'^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$')},
                 ('hostname',)),
        _object({'hostname': _string('Hostname', maxLength=253),
                 'query_status': {'type': 'string', 'enum': ['complete', 'failed']},
                 'resolution': {'type': 'string', 'enum': ['resolved', 'no_ip_records', 'indeterminate']},
                 'addresses': {'type': 'array', 'maxItems': 8, 'items': _string('Address', maxLength=64)}},
                 ('hostname', 'query_status', 'resolution', 'addresses')),
        'connectivity_dns_v2.ps1', timeout_seconds=60, max_output_bytes=8192),
    ScriptVersion('domain_secure_channel', 2, 'd79eacedbedbb56e77392c2bb30fdef0de69d1290be383d6bf7cb13c497957bf',
        'Domínio e canal seguro', 'Consulta com distinção explícita entre ausência, falha e resultado indeterminado.',
        'identity', _object({}),
        _object({'computer_name': _string('Computador', maxLength=128),
                 'query_status': {'type': 'string', 'enum': ['complete', 'partial', 'failed']},
                 'domain_membership': {'type': 'string', 'enum': ['joined', 'not_joined', 'indeterminate']},
                 'domain': {'type': ['string', 'null'], 'maxLength': 255},
                 'secure_channel': {'type': 'string', 'enum': ['secure', 'not_secure', 'not_applicable', 'indeterminate']}},
                 ('computer_name', 'query_status', 'domain_membership', 'domain', 'secure_channel')),
        'domain_secure_channel_v2.ps1', timeout_seconds=60, max_output_bytes=4096),
    ScriptVersion('printer_spooler', 2, '5496f39c28d75f37e5d61cac00546d3379846f6c199c0387e82e63ed88de4398',
        'Impressão e Spooler', 'Consulta do Spooler e filas com falhas de coleta explícitas.', 'printing', _object({}),
        _object({'collection_status': {'type': 'string', 'enum': ['complete', 'partial', 'failed']},
                 'service_query_status': {'type': 'string', 'enum': ['complete', 'failed']},
                 'spooler_state': {'type': 'string', 'enum': ['Running', 'Stopped', 'Other', 'Unknown']},
                 'startup_query_status': {'type': 'string', 'enum': ['complete', 'failed']},
                 'startup_type': {'type': 'string', 'enum': ['Automatic', 'Manual', 'Disabled', 'Other', 'Unknown']},
                 'queue_query_status': {'type': 'string', 'enum': ['complete', 'failed']},
                 'queue_count': {'type': ['integer', 'null'], 'minimum': 0, 'maximum': 10000}},
                 ('collection_status', 'service_query_status', 'spooler_state', 'startup_query_status',
                  'startup_type', 'queue_query_status', 'queue_count')),
        'printer_spooler_v2.ps1', timeout_seconds=60, max_output_bytes=4096),
    ScriptVersion('storage_diagnostic', 2, '222a0e78f0c3a914b412d6dffd881d520140f52bc33e8f099f07650e8355bf91',
        'Armazenamento', 'Consulta de volumes com distinção entre lista vazia confirmada e falha.', 'storage', _object({}),
        _object({'query_status': {'type': 'string', 'enum': ['complete', 'failed']},
                 'volumes': {'type': ['array', 'null'], 'maxItems': 32, 'items': _object({
                     'drive': _string('Unidade', minLength=2, maxLength=2, pattern=r'^[A-Z]:$'),
                     'filesystem': _string('Sistema de arquivos', maxLength=32),
                     'free_bytes': {'type': 'integer', 'minimum': 0},
                     'total_bytes': {'type': 'integer', 'minimum': 0}},
                     ('drive', 'filesystem', 'free_bytes', 'total_bytes'))}}, ('query_status', 'volumes')),
        'storage_diagnostic_v2.ps1', timeout_seconds=60, max_output_bytes=16384),
)

CATALOG = MappingProxyType({(item.script_id, item.version): item for item in _DEFINITIONS})
DEMO = CATALOG[('environment_diagnostic', 1)]
SCRIPT_ROOT = Path(__file__).parent / 'approved_scripts'


def _status(script):
    try:
        status = ApprovedScriptVersion.objects.get(script_id=script.script_id, version=script.version).status
    except ApprovedScriptVersion.DoesNotExist:
        status = ApprovedScriptVersion.STATUS_PENDING
    if f'{script.script_id}:{script.version}' in getattr(settings, 'NIGHTOWL_REVOKED_SCRIPT_VERSIONS', ()):
        return ApprovedScriptVersion.STATUS_REVOKED
    return status


def _record(script):
    return ApprovedScriptVersion.objects.filter(script_id=script.script_id, version=script.version).first()


def resolve(script_id, version, *, require_approved=True):
    if not isinstance(script_id, str) or type(version) is not int:
        raise ValueError('invalid_script_identity')
    script = CATALOG.get((script_id, version))
    if script is None:
        raise ValueError('unknown_script_version')
    record = _record(script)
    status = _status(script)
    if require_approved and status != ApprovedScriptVersion.STATUS_APPROVED:
        raise ValueError('script_revoked' if status == ApprovedScriptVersion.STATUS_REVOKED else 'script_not_approved')
    try:
        digest = hashlib.sha256((SCRIPT_ROOT / script.content_file).read_bytes()).hexdigest()
    except OSError:
        raise ValueError('script_content_unavailable') from None
    if digest != script.sha256 or (record and (
            record.sha256 != script.sha256 or record.name != script.name
            or record.description != script.description or record.category != script.category
            or record.content_path != script.content_file or record.provenance != script.provenance
            or record.trust_binding != script.trust_binding or record.runtime != script.runtime
            or record.execution_context != script.execution_context
            or tuple(record.execution_modes) != tuple(script.execution_modes)
            or record.parameter_schema != script.parameter_schema or record.result_schema != script.result_schema
            or record.timeout_seconds != script.timeout_seconds or record.max_output_bytes != script.max_output_bytes
            or record.risk != script.risk or record.effect != script.effect
            or record.automation_approved != script.automation_approved)):
        raise ValueError('script_integrity_mismatch')
    return script


def validate_parameters(script, parameters):
    schema = script.parameter_schema
    if not isinstance(parameters, dict) or set(parameters) - set(schema.get('properties', {})):
        raise ValueError('invalid_script_parameters')
    normalized = {}
    for name, definition in schema.get('properties', {}).items():
        if name not in parameters:
            if name in schema.get('required', ()):
                raise ValueError('invalid_script_parameters')
            continue
        value = parameters[name]
        kind = definition.get('type')
        if kind == 'string':
            valid = isinstance(value, str) and definition.get('minLength', 0) <= len(value) <= definition.get('maxLength', 65535)
            pattern = definition.get('pattern')
            if valid and pattern:
                valid = re.fullmatch(pattern, value) is not None
            if valid and 'enum' in definition:
                valid = value in definition['enum']
        elif kind == 'integer':
            valid = type(value) is int and value >= definition.get('minimum', 0) and value <= definition.get('maximum', 2**63-1)
        elif kind == 'boolean':
            valid = type(value) is bool
        else:
            valid = False
        if not valid:
            raise ValueError('invalid_script_parameters')
        normalized[name] = value
    return normalized


def validate_reference(value):
    if not isinstance(value, dict) or set(value) != {'script_id', 'script_version', 'sha256', 'parameters'}:
        raise ValueError('invalid_script_reference')
    script = resolve(value['script_id'], value['script_version'])
    if value['sha256'] != script.sha256:
        raise ValueError('script_integrity_mismatch')
    return {'script_id': script.script_id, 'script_version': script.version,
            'sha256': script.sha256, 'parameters': validate_parameters(script, value['parameters'])}


def validate_dispatch(job, value):
    script = resolve(value['script_id'], value['script_version'])
    if not getattr(settings, 'NIGHTOWL_APPROVED_SCRIPTS_ENABLED', False):
        raise ValueError('approved_scripts_disabled')
    try:
        occurrence = job.automation_occurrence
    except ObjectDoesNotExist:
        occurrence = None
    if occurrence is not None and not script.automation_approved:
        raise ValueError('script_automation_not_approved')
    from .automation import endpoint_identity
    from .internal_jobs import internal_capability
    endpoint_identity(job.endpoint)
    if not internal_capability(job.endpoint, capability(script)):
        raise ValueError('script_capability_unconfirmed')


def capability(script):
    return f'approved_script:{script.script_id}:{script.version}:{script.sha256}'


def _validate_result(script, diagnostic):
    def valid(field, value):
        kind = field.get('type')
        if isinstance(kind, list):
            if value is None:
                return 'null' in kind
            return any(valid({**field, 'type': option}, value) for option in kind if option != 'null')
        if kind == 'null':
            return value is None
        if kind == 'object':
            props = field.get('properties', {})
            return (isinstance(value, dict) and set(value) == set(props) and
                    set(field.get('required', ())) <= set(value) and
                    all(valid(props[name], item) for name, item in value.items()))
        if kind == 'array':
            return isinstance(value, list) and len(value) <= field.get('maxItems', 128) and all(valid(field['items'], item) for item in value)
        if kind == 'string':
            return (isinstance(value, str) and len(value) <= field.get('maxLength', 4096)
                    and len(value) >= field.get('minLength', 0)
                    and (not field.get('pattern') or re.fullmatch(field['pattern'], value) is not None)
                    and (not field.get('enum') or value in field['enum']))
        if kind == 'integer':
            return type(value) is int and value >= field.get('minimum', 0) and value <= field.get('maximum', 2**63-1)
        return False
    if not valid(script.result_schema, diagnostic):
        raise ValueError('invalid_script_result')
    if script.script_id == 'environment_diagnostic' and (
            not re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{7}Z', diagnostic['utc'])
            or not re.fullmatch(r'5\.1(?:\.\d{1,10}){0,2}', diagnostic['powershell_version'])):
        raise ValueError('invalid_script_result')
    if script.script_id == 'storage_diagnostic' and any(
            volume['free_bytes'] > volume['total_bytes'] for volume in (diagnostic['volumes'] or [])):
        raise ValueError('invalid_script_result')
    if script.version == 2 and script.script_id == 'connectivity_dns':
        complete = diagnostic['query_status'] == 'complete'
        resolution = diagnostic['resolution']
        addresses = diagnostic['addresses']
        if (complete and resolution == 'indeterminate'
                or not complete and (resolution != 'indeterminate' or addresses)
                or resolution == 'resolved' and not addresses
                or resolution == 'no_ip_records' and addresses):
            raise ValueError('invalid_script_result')
    if script.version == 2 and script.script_id == 'domain_secure_channel':
        membership = diagnostic['domain_membership']
        if (diagnostic['query_status'] == 'failed' and (membership != 'indeterminate'
                or diagnostic['domain'] is not None or diagnostic['secure_channel'] != 'indeterminate')
                or membership == 'not_joined' and (diagnostic['domain'] is not None
                or diagnostic['secure_channel'] != 'not_applicable')
                or membership == 'joined' and (not diagnostic['domain']
                or diagnostic['secure_channel'] == 'not_applicable')
                or diagnostic['query_status'] == 'complete' and diagnostic['secure_channel'] == 'indeterminate'):
            raise ValueError('invalid_script_result')
    if script.version == 2 and script.script_id == 'printer_spooler':
        statuses = (diagnostic['service_query_status'], diagnostic['startup_query_status'], diagnostic['queue_query_status'])
        expected = 'failed' if all(item == 'failed' for item in statuses) else ('partial' if 'failed' in statuses else 'complete')
        if (diagnostic['collection_status'] != expected
                or (diagnostic['service_query_status'] == 'failed') != (diagnostic['spooler_state'] == 'Unknown')
                or (diagnostic['startup_query_status'] == 'failed') != (diagnostic['startup_type'] == 'Unknown')
                or (diagnostic['queue_query_status'] == 'failed') != (diagnostic['queue_count'] is None)):
            raise ValueError('invalid_script_result')
    if script.version == 2 and script.script_id == 'storage_diagnostic':
        if (diagnostic['query_status'] == 'failed') != (diagnostic['volumes'] is None):
            raise ValueError('invalid_script_result')
    return diagnostic


def validate_completion(value, output):
    # Revocation blocks new starts but must not discard a valid historical receipt.
    if not isinstance(value, dict) or set(value) != {'script_id', 'script_version', 'sha256', 'parameters'}:
        raise ValueError('invalid_script_reference')
    script = resolve(value['script_id'], value['script_version'], require_approved=False)
    if value['sha256'] != script.sha256:
        raise ValueError('script_integrity_mismatch')
    validate_parameters(script, value['parameters'])
    if (not isinstance(output, dict) or set(output) != {'schema_version', 'action_id', 'action_version',
            'success', 'script_id', 'script_version', 'sha256', 'runtime', 'diagnostic'}
            or type(output['schema_version']) is not int or output['schema_version'] != 1
            or output['action_id'] != 'run_approved_script' or type(output['action_version']) is not int
            or output['action_version'] != 1 or output['success'] is not True
            or output['script_id'] != script.script_id or type(output['script_version']) is not int
            or output['script_version'] != script.version or output['sha256'] != script.sha256
            or output['runtime'] != script.runtime):
        raise ValueError('invalid_script_confirmation')
    _validate_result(script, output['diagnostic'])
    if (script.script_id == 'connectivity_dns'
            and output['diagnostic']['hostname'] != value['parameters'].get('hostname')):
        raise ValueError('invalid_script_result')


def _serialize(script, record):
    data = asdict(script)
    data.pop('content_file')
    data['provenance'] = script.provenance
    data['trust_binding'] = script.trust_binding
    data['status'] = (ApprovedScriptVersion.STATUS_REVOKED
                      if f'{script.script_id}:{script.version}' in getattr(settings, 'NIGHTOWL_REVOKED_SCRIPT_VERSIONS', ())
                      else record.status if record else ApprovedScriptVersion.STATUS_PENDING)
    data['approved'] = data['status'] == ApprovedScriptVersion.STATUS_APPROVED
    data['revoked'] = data['status'] == ApprovedScriptVersion.STATUS_REVOKED
    return data


class ApprovedScriptCatalogView(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if (not request.user.is_active or not is_nightowl_technical_user(request.user)
                or not request.user.has_perm('agents.view_approvedscriptversion')):
            return Response({'error': 'script_catalog_forbidden'}, status=403)
        records = {(x.script_id, x.version): x for x in ApprovedScriptVersion.objects.all()}
        response = Response({'scripts': [_serialize(script, records.get(key)) for key, script in CATALOG.items()],
                             'catalog_version': 2, 'content_editing': False})
        response['Cache-Control'] = 'no-store'
        return response

    @transaction.atomic
    def post(self, request):
        if not request.user.is_active or not is_nightowl_technical_user(request.user):
            return Response({'error': 'forbidden'}, status=403)
        data = request.data if isinstance(request.data, dict) else {}
        if set(data) != {'action', 'script_id', 'version', 'reason'}:
            return Response({'error': 'invalid_request'}, status=400)
        action, script_id, version, reason = (data.get('action'), data.get('script_id'), data.get('version'), data.get('reason'))
        if action not in {'approve', 'revoke'} or type(version) is not int or not isinstance(reason, str) or not 8 <= len(reason.strip()) <= 500:
            return Response({'error': 'invalid_request'}, status=400)
        permission = 'agents.approve_approvedscriptversion' if action == 'approve' else 'agents.revoke_approvedscriptversion'
        if not request.user.has_perm(permission):
            return Response({'error': 'forbidden'}, status=403)
        try:
            script = resolve(script_id, version, require_approved=False)
        except ValueError as error:
            return Response({'error': str(error)}, status=409)
        record = ApprovedScriptVersion.objects.select_for_update().filter(script_id=script_id, version=version).first()
        if record is None:
            return Response({'error': 'script_version_not_registered'}, status=404)
        if action == 'approve':
            if record.status != ApprovedScriptVersion.STATUS_PENDING:
                return Response({'error': 'script_version_not_pending'}, status=409)
            record.status = ApprovedScriptVersion.STATUS_APPROVED
            record.approved_by = request.user
            record.approved_by_snapshot = request.user.get_username()[:150]
            record.approved_at = timezone.now()
            event = 'approved_script.version_approved'
        else:
            if record.status != ApprovedScriptVersion.STATUS_APPROVED:
                return Response({'error': 'script_version_not_approved'}, status=409)
            record.status = ApprovedScriptVersion.STATUS_REVOKED
            record.revoked_by = request.user
            record.revoked_by_snapshot = request.user.get_username()[:150]
            record.revoked_at = timezone.now()
            event = 'approved_script.version_revoked'
        record.save(update_fields=['status', 'approved_by', 'approved_by_snapshot', 'approved_at',
                                   'revoked_by', 'revoked_by_snapshot', 'revoked_at'])
        create_audit_event(event_type=event, title=f'Script aprovado: {script_id} v{version}',
            description=reason.strip(), actor_type=AuditEvent.ACTOR_USER,
            actor_name=request.user.get_username(), metadata={'script_id': script_id, 'version': version,
                'sha256': script.sha256, 'action': action})
        return Response({'status': record.status, 'script_id': script_id, 'version': version,
                         'sha256': script.sha256})


class ApprovedScriptBatchExecuteView(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        if set(data) != {'endpoint_ids', 'script'} or not isinstance(data.get('endpoint_ids'), list) or not 1 <= len(data['endpoint_ids']) <= 50:
            return Response({'error': 'invalid_request'}, status=400)
        if (not request.user.is_active or not is_nightowl_technical_user(request.user)
                or not request.user.has_perm('agents.add_agentjob')
                or not request.user.has_perm('agents.execute_approvedscriptversion')):
            return Response({'error': 'script_execution_forbidden'}, status=403)
        try:
            reference = validate_reference(data['script'])
        except ValueError as error:
            return Response({'error': str(error)}, status=400)
        ids = data['endpoint_ids']
        try:
            parsed_ids = [str(uuid.UUID(str(value))) for value in ids]
        except (TypeError, ValueError, AttributeError):
            return Response({'error': 'invalid_endpoint_id'}, status=400)
        if len(set(parsed_ids)) != len(parsed_ids):
            return Response({'error': 'duplicate_endpoint'}, status=400)
        endpoints = list(AgentMachine.objects.select_for_update().filter(pk__in=parsed_ids).order_by('pk'))
        if len(endpoints) != len(parsed_ids) or any(str(endpoint.pk) not in set(parsed_ids) for endpoint in endpoints):
            return Response({'error': 'endpoint_not_found'}, status=404)
        from .operational_actions import create_action_job
        request_id = request.headers.get('Idempotency-Key', '')
        if not re.fullmatch(r'[A-Za-z0-9_-]{16,80}', request_id):
            return Response({'error': 'idempotency_key_required'}, status=400)
        jobs = []
        try:
            with transaction.atomic():
                for endpoint in endpoints:
                    payload = {'action_id': 'run_approved_script', 'action_version': 1, 'parameters': reference}
                    endpoint_request_id = hashlib.sha256(f'{request_id}:{endpoint.pk}'.encode()).hexdigest()
                    job = create_action_job(request.user, endpoint.pk, payload, request_id=endpoint_request_id)
                    jobs.append({'endpoint_id': str(endpoint.pk), 'job_id': str(job.pk), 'status': job.status})
        except PermissionError:
            return Response({'error': 'script_execution_forbidden'}, status=403)
        except ValueError as error:
            return Response({'error': str(error)}, status=409)
        return Response({'jobs': jobs}, status=201)


class ApprovedScriptEndpointsView(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if (not request.user.is_active or not is_nightowl_technical_user(request.user)
                or not request.user.has_perm('agents.view_agentmachine')
                or not request.user.has_perm('agents.execute_approvedscriptversion')):
            return Response({'error': 'script_execution_forbidden'}, status=403)
        query = str(request.query_params.get('q', '')).strip()[:120]
        if len(query) < 2:
            return Response({'endpoints': [], 'minimum_query_length': 2})
        items = AgentMachine.objects.filter(hostname__icontains=query).order_by('hostname', 'pk')[:50]
        return Response({'endpoints': [{'id': str(item.pk), 'hostname': item.hostname,
            'domain': item.domain, 'status': item.status, 'machine_id_confirmed': bool(item.machine_id)}
            for item in items]})


class ApprovedScriptHistoryView(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if (not request.user.is_active or not is_nightowl_technical_user(request.user)
                or not request.user.has_perm('agents.view_approvedscriptversion')):
            return Response({'error': 'script_history_forbidden'}, status=403)
        try:
            limit = min(100, max(1, int(request.query_params.get('limit', 30))))
            offset = max(0, int(request.query_params.get('offset', 0)))
        except (TypeError, ValueError):
            return Response({'error': 'invalid_pagination'}, status=400)
        jobs = AgentJob.objects.filter(job_type=AgentJob.TYPE_OPERATIONAL_ACTION,
            payload__action_id='run_approved_script').select_related('endpoint').order_by('-created_at')
        page = list(jobs[offset:offset + limit])
        rows = []
        for job in page:
            ref = (job.payload or {}).get('parameters') or {}
            output = ((job.result or {}).get('output') or {}).get('diagnostic')
            rows.append({'job_id': str(job.pk), 'endpoint': job.endpoint.hostname,
                'endpoint_id': str(job.endpoint_id), 'script_id': ref.get('script_id'),
                'script_version': ref.get('script_version'), 'status': job.status,
                'created_at': job.created_at.isoformat(),
                'started_at': job.started_at.isoformat() if job.started_at else None,
                'completed_at': job.finished_at.isoformat() if job.finished_at else None,
                'duration_seconds': job.duration_seconds,
                'diagnostic': output if isinstance(output, dict) else None})
        return Response({'results': rows, 'limit': limit, 'offset': offset, 'has_more': jobs.count() > offset + limit})
