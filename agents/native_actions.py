"""Closed, versioned registry for executable native actions.

This is metadata for contracts that already have an executor. It is not a
command runner and never accepts operator-defined executable content.
"""
from dataclasses import dataclass
from types import MappingProxyType

from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView


def _freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


def to_plain(value):
    if hasattr(value, 'items'):
        return {key: to_plain(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [to_plain(item) for item in value]
    return value


@dataclass(frozen=True)
class NativeAction:
    action_id: str
    version: int
    name: str
    description: str
    category: str
    execution_modes: tuple
    parameter_schema: object
    required_capabilities: tuple
    capability_any_of: tuple
    dynamic_capability: str
    mode_capabilities: object
    required_permissions: tuple
    risk: str
    confirmation_required: bool
    timeout_seconds: int
    concurrency: str
    idempotency: str
    result_schema: object
    evidence: tuple
    aliases: tuple = ()
    icon: str = 'circle'
    display_in_quick_actions: bool = False
    available: bool = True
    validator: str = 'schema'


def _schema(properties=None, required=()):
    return _freeze({'type': 'object', 'properties': properties or {},
                    'required': list(required), 'additionalProperties': False})


def _field(kind, title, **options):
    return {'type': kind, 'title': title, **options}


def _action(action_id, version, name, description, category, modes, properties=None,
            required=(), capabilities=(), permissions=('agents.add_agentjob',),
            risk='low', confirmation=False, timeout=300, idempotency='request_id_or_occurrence',
            validator='schema', available=True, icon='circle', display_in_quick_actions=False,
            capability_any_of=(), dynamic_capability='', aliases=()):
    mode_capabilities = {mode: tuple(capabilities) for mode in modes}
    if 'automation' in modes:
        mode_capabilities['automation'] = ('jobs_protocol_v2', *capabilities)
    return NativeAction(
        action_id=action_id, version=version, name=name, description=description,
        category=category, execution_modes=tuple(modes),
        parameter_schema=_schema(properties, required),
        required_capabilities=tuple(capabilities),
        capability_any_of=tuple(tuple(group) for group in capability_any_of),
        dynamic_capability=dynamic_capability, mode_capabilities=_freeze(mode_capabilities),
        required_permissions=tuple(permissions),
        risk=risk, confirmation_required=confirmation, timeout_seconds=timeout,
        concurrency='one_active_job_per_endpoint', idempotency=idempotency,
        result_schema=_freeze({'type': 'object', 'description': 'Resultado validado pelo contrato existente do AgentJob.'}),
        evidence=('job_id', 'endpoint_identity', 'result_received_at', 'validated_result'), aliases=tuple(aliases),
        icon=icon, display_in_quick_actions=display_in_quick_actions,
        available=available, validator=validator)


_actions = [
    _action('force_inventory', 1, 'Inventário completo', 'Solicita o inventário suportado pelo agente.',
            'inventory', ('manual', 'automation'), capabilities=(), icon='package-search',
            display_in_quick_actions=True),
    _action('collect_disks', 1, 'Coletar discos', 'Atualiza os dados de volumes e discos.',
            'inventory', ('manual', 'automation'), capabilities=(), icon='hard-drive',
            timeout=120, display_in_quick_actions=True, aliases=('check_disk',)),
    _action('collect_security', 1, 'Coletar segurança', 'Consulta o estado de segurança disponível.',
            'inventory', ('manual', 'automation'), capabilities=(), icon='shield-check',
            timeout=120, display_in_quick_actions=True, aliases=('check_defender',)),
    _action('collect_software', 1, 'Inventário de software', 'Atualiza o inventário de software instalado.',
            'inventory', ('manual', 'automation'), capabilities=(), icon='package-search',
            display_in_quick_actions=True),
    _action('collect_logs', 1, 'Coletar logs', 'Coleta um número limitado de linhas de log.',
            'diagnostics', ('manual', 'automation'),
            {'max_lines': _field('integer', 'Linhas de log', minimum=1, maximum=500, default=120)},
            capabilities=(),
            timeout=180, validator='log_limit', icon='file-text', display_in_quick_actions=True),
    _action('ping', 1, 'Ping do endpoint', 'Executa ping vinculado ao endpoint selecionado.',
            'diagnostics', ('manual', 'automation'),
            {'count': _field('integer', 'Quantidade', minimum=1, maximum=10, default=2)},
            capabilities=(),
            timeout=30, validator='ping_count', icon='activity', display_in_quick_actions=True),
    _action('windows_update_scan', 1, 'Consulta Windows Update', 'Consulta atualizações; não instala nem reinicia.',
            'updates', ('manual', 'automation'), capabilities=(), timeout=900, icon='badge-check',
            display_in_quick_actions=True),
    _action('windows_update_install', 1, 'Instalar atualizações autorizadas',
            'Instala atualizações de segurança, críticas ou de qualidade selecionadas após prévia; não reinicia.',
            'updates', ('manual', 'automation'), properties={
                'selection_mode': _field('enum', 'Modo de seleção', choices=['categories']),
                'categories': _field('multiselect', 'Categorias autorizadas',
                                     choices=['security', 'critical', 'quality'], minItems=1, maxItems=3),
                'reboot_behavior': _field('enum', 'Reinicialização', choices=['report_only'], default='report_only'),
                'preview_job_id': _field('string', 'Job de prévia', minLength=36, maxLength=36,
                                         pattern=r'^[0-9a-f-]{36}$'),
                'preview_sha256': _field('string', 'Hash da prévia', minLength=64, maxLength=64,
                                         pattern=r'^[0-9a-f]{64}$'),
                'selected_updates': {'type': 'array', 'title': 'Atualizações selecionadas',
                    'minItems': 1, 'maxItems': 50,
                    'items': {'type': 'object', 'additionalProperties': False,
                        'required': ['update_id', 'revision', 'category'], 'properties': {
                            'update_id': _field('string', 'Windows Update ID', minLength=36, maxLength=36,
                                                pattern=r'^[0-9a-f-]{36}$'),
                            'revision': _field('integer', 'Revisão', minimum=1, maximum=2147483647),
                            'category': _field('enum', 'Categoria', choices=['security', 'critical', 'quality'])}}},
                'confirm_install': _field('boolean', 'Confirmo a instalação'),
            }, required=('reboot_behavior',),
            capabilities=('windows_update_install:1',), permissions=('agents.change_agentmachine',),
            risk='high', confirmation=True, timeout=14400, idempotency='job_id_and_exact_update_revision',
            validator='windows_update_install', icon='download-cloud'),
    _action('disk_cleanup', 1, 'Limpeza de disco',
            'Pré-visualiza e remove arquivos antigos somente em categorias Windows autorizadas.',
            'maintenance', ('manual', 'automation'), properties={
                'mode': _field('enum', 'Modo', choices=['preview', 'execute', 'policy'], default='preview'),
                'categories': _field('multiselect', 'Categorias', choices=[
                    'windows_temp', 'user_temp', 'wer_reports', 'crash_dumps'], minItems=1, maxItems=4),
                'min_age_days': _field('integer', 'Idade mínima (dias)', minimum=1, maximum=3650, default=15),
                'max_bytes': _field('integer', 'Limite por execução (bytes)', minimum=1, maximum=10737418240,
                                    default=1073741824),
                'volume': _field('string', 'Volume', minLength=2, maxLength=2,
                                 pattern=r'^[A-Za-z]:$', default='C:'),
            }, required=('mode', 'categories', 'min_age_days', 'max_bytes', 'volume'),
            capabilities=('disk_cleanup:1',), permissions=('agents.view_agentmachine',),
            risk='high', confirmation=True, timeout=900, idempotency='request_id_and_preview_digest',
            validator='disk_cleanup', icon='hard-drive-download'),
    _action('windows_restart', 1, 'Gerenciar reinicialização',
            'Informa, agenda ou solicita uma reinicialização Windows autorizada; nunca força o fechamento de aplicações.',
            'maintenance', ('manual', 'automation'), properties={
                'mode': _field('enum', 'Modalidade', choices=[
                    'inform', 'when_no_users', 'notify_defer', 'authorized_window', 'technician_approval']),
                'reason': _field('string', 'Motivo', minLength=5, maxLength=500),
                'maintenance_authorized': _field('boolean', 'Manutenção programada autorizada', default=False),
                'notice_minutes': _field('integer', 'Aviso antes do reinício (minutos)', minimum=5, maximum=60, default=15),
                'defer_minutes': _field('integer', 'Adiamento (minutos)', minimum=5, maximum=180, default=30),
                'max_deferrals': _field('integer', 'Limite de adiamentos', minimum=0, maximum=3, default=3),
                'window_start': _field('string', 'Início da janela', pattern=r'^(?:[01][0-9]|2[0-3]):[0-5][0-9]$', default='19:00'),
                'window_end': _field('string', 'Fim da janela', pattern=r'^(?:[01][0-9]|2[0-3]):[0-5][0-9]$', default='23:00'),
                'timezone': _field('string', 'Fuso horário', minLength=1, maxLength=80, default='America/Sao_Paulo'),
                'confirm_restart': _field('boolean', 'Confirmo a solicitação de reinicialização', default=False),
            }, required=('mode', 'reason', 'maintenance_authorized', 'notice_minutes',
                         'defer_minutes', 'max_deferrals', 'window_start', 'window_end',
                         'timezone', 'confirm_restart'),
            capabilities=('windows_restart:1',), permissions=('agents.request_endpoint_restart',),
            risk='high', confirmation=True, timeout=3900, idempotency='restart_intent_request_id',
            validator='windows_restart', icon='power'),
    _action('collect_services', 1, 'Consultar serviços', 'Consulta serviços pela coleta paginada autorizada.',
            'inventory', ('manual',), capabilities=(),
            capability_any_of=(('collect_services_paged:2', 'collect_services_paged:3'),), timeout=120),
    _action('flush_dns', 1, 'Limpar cache DNS', 'Limpa o cache DNS local do endpoint.',
            'operations', ('manual',), properties={}, capabilities=('operational_action:flush_dns:1',),
            permissions=('agents.change_agentmachine',), risk='medium', confirmation=True, timeout=15,
            icon='network', display_in_quick_actions=True),
    _action('query_service', 1, 'Consultar serviço', 'Consulta o estado de um serviço permitido.',
            'operations', ('manual',),
            {'service_name': _field('string', 'Nome do serviço', minLength=1, maxLength=256,
                                    pattern=r'^[A-Za-z0-9_.-]+$')}, ('service_name',),
            capabilities=('operational_action:query_service:1',), permissions=('agents.view_agentmachine',), timeout=15,
            icon='search', display_in_quick_actions=True),
    _action('gpupdate', 1, 'Atualizar políticas', 'Solicita atualização da política de computador.',
            'operations', ('manual',), capabilities=('operational_action:gpupdate:1',),
            permissions=('agents.refresh_computer_policy',), risk='medium', confirmation=True, timeout=15,
            icon='refresh-cw', display_in_quick_actions=True),
    _action('printer_profile_operation', 2, 'Gerenciar fila de impressão',
            'Aplica ou verifica um perfil de impressão aprovado no endpoint selecionado.',
            'printers', ('manual',), {
                'operation': _field('enum', 'Operação', choices=['install', 'update', 'repair', 'remove', 'verify']),
                'request_id': _field('string', 'Identificador idempotente', minLength=36, maxLength=36,
                                     pattern=r'^[0-9a-f-]{36}$'),
                'confirmed_endpoint_id': _field('string', 'UUID confirmado do endpoint', minLength=36, maxLength=36,
                                                pattern=r'^[0-9a-f-]{36}$'),
                'profile_snapshot_json': _field('string', 'Snapshot aprovado do perfil', minLength=2, maxLength=16384),
                'endpoint_machine_id': _field('string', 'Machine ID congelado', minLength=1, maxLength=120),
                'operator_snapshot': _field('string', 'Operador solicitante', minLength=1, maxLength=150),
            }, required=('operation', 'request_id', 'confirmed_endpoint_id', 'profile_snapshot_json',
                         'endpoint_machine_id', 'operator_snapshot'),
            capabilities=('operational_action:printer_profile_operation:2',),
            permissions=('agents.change_printerprofile',), risk='high', confirmation=True,
            timeout=120, idempotency='request_id_and_approved_profile_revision',
            validator='printer_profile_operation', icon='printer'),
    _action('printer_operation_campaign', 1, 'Aplicar perfil de impressão',
            'Agenda uma operação de impressão aprovada através das campanhas existentes.',
            'printers', ('automation',), {
                'profile_id': _field('string', 'Perfil de impressão aprovado', minLength=36, maxLength=36,
                                     pattern=r'^[0-9a-f-]{36}$'),
                'profile_revision': _field('integer', 'Revisão aprovada', minimum=1, maximum=2147483647),
                'operation': _field('enum', 'Operação', choices=['install', 'update', 'repair', 'remove']),
            }, ('profile_id', 'profile_revision', 'operation'),
            capabilities=('operational_action:printer_profile_operation:2',),
            permissions=('agents.execute_printeroperationcampaign', 'agents.view_printerprofile',
                         'agents.change_printerprofile', 'agents.change_agentmachine',
                         'agents.add_agentjob'),
            risk='high', confirmation=False, timeout=120,
            validator='printer_policy_campaign', icon='printer'),
]

for action_id, permission, label, icon in (
        ('start_service', 'start_windows_service', 'Iniciar serviço', 'play'),
        ('stop_service', 'stop_windows_service', 'Parar serviço', 'square'),
        ('restart_service', 'restart_windows_service', 'Reiniciar serviço', 'rotate-cw')):
    _actions.append(_action(action_id, 1, label, 'Altera um serviço autorizado no endpoint.',
        'operations', ('manual',),
        {'service_name': _field('string', 'Serviço autorizado', minLength=1, maxLength=128,
                                pattern=r'^[A-Za-z0-9_.-]+$')}, ('service_name',),
        capabilities=(f'operational_action:{action_id}:1',), permissions=(f'agents.{permission}',),
        risk='high', confirmation=True, timeout=15, icon=icon, display_in_quick_actions=True))

_actions.extend((
    _action('run_approved_script', 1, 'Executar script aprovado',
        'Executa somente uma versão imutável já aprovada no catálogo de scripts.',
        'operations', ('manual', 'automation'), {
            'script_id': _field('string', 'Identificador aprovado', minLength=1, maxLength=80,
                                pattern=r'^[a-z0-9_]+$'),
            'script_version': _field('integer', 'Versão', minimum=1, maximum=2147483647),
            'sha256': _field('string', 'Hash aprovado', minLength=64, maxLength=64,
                             pattern=r'^[0-9a-f]{64}$'),
            'parameters': _field('object', 'Parâmetros do script', properties={}, additionalProperties=False,
                                 default={}),
        }, ('script_id', 'script_version', 'sha256'),
        capabilities=(), permissions=('agents.view_approvedscriptversion', 'agents.execute_approvedscriptversion'),
        risk='medium', confirmation=True, timeout=15, validator='approved_script',
        display_in_quick_actions=False,
        dynamic_capability='approved_script:{script_id}:{script_version}:{sha256}'),
    # Account-management contracts currently have no safe credential-delivery executor.
    # Keep their wire definitions for legacy rejection/audit semantics but never publish them.
    _action('create_local_user', 1, 'Criar conta local', 'Indisponível: entrega segura de segredo não implementada.',
        'accounts', (), {'user_name': _field('string', 'Nome de usuário', minLength=1, maxLength=20,
                                            pattern=r'^[A-Za-z][A-Za-z0-9_-]*$'),
                         'secret_reference': _field('string', 'Referência de segredo', minLength=36, maxLength=36,
                                                     pattern=r'^[0-9a-f-]{36}$')},
        ('user_name', 'secret_reference'), permissions=('agents.create_local_account',),
        available=False, validator='administrative'),
    _action('set_local_user_enabled', 1, 'Alterar conta local', 'Indisponível: isolamento de contas não implementado.',
        'accounts', (), {'user_name': _field('string', 'Nome de usuário', minLength=1, maxLength=20,
                                            pattern=r'^[A-Za-z][A-Za-z0-9_-]*$'),
                         'account_sid': _field('string', 'SID da conta', minLength=1, maxLength=184,
                                               pattern=r'^S-1-5-21-(?:[0-9]{1,10}-){3}[0-9]{1,10}$'),
                         'enabled': _field('boolean', 'Conta habilitada')},
        ('user_name', 'account_sid', 'enabled'), permissions=('agents.set_local_account_enabled',),
        available=False, validator='administrative'),
    _action('reset_local_password', 1, 'Redefinir senha local', 'Indisponível: entrega segura de segredo não implementada.',
        'accounts', (), {'user_name': _field('string', 'Nome de usuário', minLength=1, maxLength=20,
                                            pattern=r'^[A-Za-z][A-Za-z0-9_-]*$'),
                         'account_sid': _field('string', 'SID da conta', minLength=1, maxLength=184,
                                               pattern=r'^S-1-5-21-(?:[0-9]{1,10}-){3}[0-9]{1,10}$'),
                         'secret_reference': _field('string', 'Referência de segredo', minLength=36, maxLength=36,
                                                     pattern=r'^[0-9a-f-]{36}$')},
        ('user_name', 'account_sid', 'secret_reference'), permissions=('agents.reset_local_account_password',),
        available=False, validator='administrative'),
))

NATIVE_ACTIONS = MappingProxyType({(item.action_id, item.version): item for item in _actions})
CURRENT_ACTIONS = MappingProxyType({item.action_id: item for item in _actions if item.available})
AUTOMATION_ACTIONS = tuple(item for item in _actions if item.available and 'automation' in item.execution_modes)
OPERATIONAL_ACTIONS = MappingProxyType({item.action_id: item for item in _actions
    if (item.category in ('operations', 'accounts') and item.validator in ('schema', 'approved_script', 'administrative'))
    or item.action_id in {'windows_update_install', 'printer_profile_operation', 'disk_cleanup', 'windows_restart'}})


def get_action(action_id, version=None):
    if version is None:
        return CURRENT_ACTIONS.get(action_id)
    return NATIVE_ACTIONS.get((action_id, version))


def materialized_action_timeout(job):
    """Use catalog timeouts only for jobs explicitly materialized to that contract."""
    payload = job.payload if isinstance(job.payload, dict) else {}
    occurrence = getattr(job, 'automation_occurrence', None)
    if occurrence:
        snapshot = occurrence.snapshot if isinstance(occurrence.snapshot, dict) else {}
        action_id = snapshot.get('action_id', snapshot.get('job_type'))
        version = snapshot.get('action_version', 1)
    elif job.job_type == 'operational_action':
        action_id = payload.get('action_id')
        version = payload.get('action_version')
    else:
        action_id, version = job.job_type, None
    action = get_action(action_id, version)
    if action_id == 'windows_restart' and isinstance(payload, dict):
        timeout = getattr(job, 'timeout_seconds', None)
        return timeout if type(timeout) is int and 5 <= timeout <= 3900 else None
    if action_id == 'run_approved_script' and isinstance(payload.get('parameters'), dict):
        from .script_library import resolve
        reference = payload['parameters']
        try:
            return resolve(reference.get('script_id'), reference.get('script_version')).timeout_seconds
        except (TypeError, ValueError):
            return None
    if action and job.timeout_seconds == action.timeout_seconds:
        return action.timeout_seconds
    return None


def serialize_action(action, mode=None):
    mode_caps = action.mode_capabilities.get(mode, action.required_capabilities) if mode else action.required_capabilities
    schema = to_plain(action.parameter_schema)
    if action.action_id == 'disk_cleanup' and mode == 'automation':
        schema['properties']['mode']['choices'] = ['policy']
        schema['properties']['mode']['default'] = 'policy'
    return {
        'id': action.action_id, 'version': action.version, 'name': action.name,
        'description': action.description, 'category': action.category,
        'execution_modes': list(action.execution_modes),
        'parameter_schema': schema,
        'required_capabilities': list(mode_caps),
        'capability_any_of': [list(group) for group in action.capability_any_of],
        'dynamic_capability': action.dynamic_capability,
        'mode_capabilities': to_plain(action.mode_capabilities),
        'required_permissions': list(action.required_permissions), 'risk': action.risk,
        'confirmation_required': action.confirmation_required, 'timeout_seconds': action.timeout_seconds,
        'concurrency': action.concurrency, 'idempotency': action.idempotency,
        'result_schema': to_plain(action.result_schema), 'evidence': list(action.evidence),
        'icon': action.icon, 'aliases': list(action.aliases),
        'display_in_quick_actions': action.display_in_quick_actions,
    }


def _matches_condition(value, condition):
    if not hasattr(condition, 'items') or set(condition) != {'field', 'equals'}:
        raise ValueError('invalid_action_schema')
    return value.get(condition['field']) == condition['equals']


def _validate_value(field, value):
    kind = field.get('type')
    if kind == 'string':
        if not isinstance(value, str):
            return False
        if len(value) < field.get('minLength', 0) or len(value) > field.get('maxLength', 1000000):
            return False
        import re
        return not field.get('pattern') or re.fullmatch(field['pattern'], value, flags=re.ASCII) is not None
    if kind == 'integer':
        return (type(value) is int and value >= field.get('minimum', value)
                and value <= field.get('maximum', value))
    if kind == 'number':
        import math
        return (type(value) in (int, float) and math.isfinite(value)
                and value >= field.get('minimum', value) and value <= field.get('maximum', value))
    if kind == 'boolean':
        return type(value) is bool
    if kind == 'enum':
        return isinstance(value, str) and value in field.get('choices', ())
    if kind == 'multiselect':
        choices = field.get('choices', ())
        return (isinstance(value, list) and all(isinstance(item, str) for item in value)
                and len(value) == len(set(value))
                and field.get('minItems', 0) <= len(value) <= field.get('maxItems', len(choices))
                and all(isinstance(item, str) and item in choices for item in value))
    if kind == 'object':
        nested = {'type': 'object', 'properties': field.get('properties', {}),
                  'required': field.get('required', []),
                  'additionalProperties': field.get('additionalProperties', False)}
        return isinstance(value, dict) and validate_schema(nested, value) == value
    if kind == 'array':
        items = field.get('items')
        return (isinstance(value, list) and field.get('minItems', 0) <= len(value)
                <= field.get('maxItems', 100) and all(_validate_value(items, item) for item in value))
    return False


def validate_schema(schema, parameters, *, error_code='invalid_action_parameters'):
    if not isinstance(parameters, dict) or schema.get('type') != 'object':
        raise ValueError(error_code)
    properties = schema.get('properties', {})
    if not schema.get('additionalProperties', False) and set(parameters) - set(properties):
        raise ValueError(error_code)
    normalized = {}
    required = set(schema.get('required', ()))
    for name, field in properties.items():
        visible_when = field.get('visible_when')
        condition_values = {**parameters, **normalized}
        visible = (not visible_when or all(_matches_condition(condition_values, condition) for condition in visible_when))
        supplied = name in parameters
        if not visible:
            if supplied and parameters[name] not in (None, '', []):
                raise ValueError(error_code)
            continue
        if not supplied:
            if 'default' in field:
                value = to_plain(field['default'])
            elif name in required:
                raise ValueError(error_code)
            else:
                continue
        else:
            value = parameters[name]
        if not _validate_value(field, value):
            raise ValueError(error_code)
        normalized[name] = value
    return normalized


class NativeActionCatalogView(APIView):
    """Session-authenticated, permission-filtered read-only action catalog."""
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request, endpoint_id=None):
        from config.authz import is_nightowl_technical_user
        from .automation import authorize
        from .models import AgentMachine
        if not request.user.is_active or not is_nightowl_technical_user(request.user):
            return Response({'error': 'forbidden'}, status=403)
        mode = request.query_params.get('mode', 'manual')
        if mode not in {'manual', 'automation'}:
            return Response({'error': 'invalid_mode'}, status=400)
        try:
            authorize(request.user, 'add_agentjob')
            if mode == 'automation':
                authorize(request.user, 'add_automationdefinition')
        except PermissionError:
            return Response({'error': 'forbidden'}, status=403)
        endpoint = None
        if endpoint_id:
            try:
                endpoint = AgentMachine.objects.get(pk=endpoint_id)
            except AgentMachine.DoesNotExist:
                return Response({'error': 'endpoint_not_found'}, status=404)
            if not request.user.has_perm('agents.view_agentmachine'):
                return Response({'error': 'forbidden'}, status=403)

        entries = [action for action in CURRENT_ACTIONS.values()
                   if mode in action.execution_modes and
                   all(request.user.has_perm(permission) for permission in action.required_permissions)]
        if mode == 'automation':
            entries = [action for action in entries if 'automation' in action.execution_modes]
        serialized = []
        for action in entries:
            item = serialize_action(action, mode)
            if endpoint:
                item['availability'] = self._availability(request.user, endpoint, action, mode)
            serialized.append(item)
        response = Response({'actions': serialized, 'mode': mode,
                              'catalog_version': 1, 'read_only': True})
        response['Cache-Control'] = 'no-store'
        return response

    @staticmethod
    def _availability(user, endpoint, action, mode):
        if action.action_id == 'run_approved_script':
            from django.conf import settings
            from .automation import endpoint_identity, known_v2
            from .internal_jobs import internal_capability
            from .script_library import CATALOG, resolve, capability
            if not getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED', False):
                return {'enabled': False, 'reason': 'operational_actions_disabled'}
            if not getattr(settings, 'NIGHTOWL_APPROVED_SCRIPTS_ENABLED', False):
                return {'enabled': False, 'reason': 'approved_scripts_disabled'}
            if mode == 'automation':
                try:
                    endpoint_identity(endpoint)
                except ValueError as error:
                    return {'enabled': False, 'reason': str(error)}
                if not known_v2(endpoint):
                    return {'enabled': False, 'reason': 'jobs_v2_capability_unconfirmed'}
            available = []
            for script in CATALOG.values():
                try:
                    resolve(script.script_id, script.version)
                except ValueError:
                    continue
                if mode != 'automation' or (script.automation_approved and script.effect == 'read_only'):
                    if internal_capability(endpoint, capability(script)):
                        available.append(script.script_id)
            return {'enabled': bool(available), 'reason': '' if available else 'script_capability_unconfirmed',
                    'available_scripts': available}
        if action.action_id == 'windows_restart':
            from .restart_management import endpoint_allowed
            allowed, reason = endpoint_allowed(endpoint)
            if not allowed:
                return {'enabled': False, 'reason': reason}
            if not user.has_perm('agents.request_endpoint_restart'):
                return {'enabled': False, 'reason': 'action_forbidden'}
            if mode == 'automation' and not user.has_perm('agents.execute_policy'):
                return {'enabled': False, 'reason': 'policy_execution_forbidden'}
        elif mode == 'automation':
            from .automation import endpoint_identity, known_v2
            try:
                endpoint_identity(endpoint)
            except ValueError as error:
                return {'enabled': False, 'reason': str(error)}
            if not known_v2(endpoint):
                return {'enabled': False, 'reason': 'jobs_v2_capability_unconfirmed'}
            if action.action_id == 'disk_cleanup':
                from django.conf import settings
                from .internal_jobs import internal_capability
                if (not getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED', False)
                        or not getattr(settings, 'NIGHTOWL_DISK_CLEANUP_ENABLED', False)):
                    return {'enabled': False, 'reason': 'disk_cleanup_disabled'}
                allowed = {str(value) for value in getattr(settings, 'NIGHTOWL_DISK_CLEANUP_ALLOWED_ENDPOINT_IDS', ())}
                if str(endpoint.pk) not in allowed:
                    return {'enabled': False, 'reason': 'endpoint_not_allowed'}
                if not internal_capability(endpoint, 'disk_cleanup:1'):
                    return {'enabled': False, 'reason': 'action_capability_unconfirmed'}
        elif action.action_id == 'disk_cleanup':
            from django.conf import settings
            from .internal_jobs import internal_capability
            if not getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED', False):
                return {'enabled': False, 'reason': 'operational_actions_disabled'}
            if not getattr(settings, 'NIGHTOWL_DISK_CLEANUP_ENABLED', False):
                return {'enabled': False, 'reason': 'disk_cleanup_disabled'}
            allowed = {str(value) for value in getattr(settings, 'NIGHTOWL_DISK_CLEANUP_ALLOWED_ENDPOINT_IDS', ())}
            if str(endpoint.pk) not in allowed:
                return {'enabled': False, 'reason': 'endpoint_not_allowed'}
            if not internal_capability(endpoint, 'disk_cleanup:1'):
                return {'enabled': False, 'reason': 'action_capability_unconfirmed'}
            return {'enabled': True, 'reason': '',
                    'can_execute': user.has_perm('agents.change_agentmachine')}
        elif action.action_id in OPERATIONAL_ACTIONS:
            from dashboard.views import operational_action_availability
            current = operational_action_availability(endpoint, user).get(action.action_id, {})
            return {'enabled': bool(current.get('enabled')), 'reason': current.get('reason', ''),
                    'allowed_values': list(current.get('services') or [])}
        elif action.action_id == 'collect_services':
            from django.conf import settings
            from .internal_jobs import internal_capability
            from .service_collection_policy import service_collection_endpoint_allowed
            if not getattr(settings, 'NIGHTOWL_SERVICE_COLLECTION_ENABLED', False):
                return {'enabled': False, 'reason': 'service_collection_disabled'}
            allowed, reason = service_collection_endpoint_allowed(
                endpoint.pk, getattr(settings, 'NIGHTOWL_SERVICE_COLLECTION_ALLOWED_ENDPOINT_IDS', ()))
            if not allowed:
                return {'enabled': False, 'reason': reason}
            if not (internal_capability(endpoint, 'collect_services_paged:2')
                    or internal_capability(endpoint, 'collect_services_paged:3')):
                return {'enabled': False, 'reason': 'service_collection_capability_unconfirmed'}
            return {'enabled': True, 'reason': ''}
        elif action.action_id == 'windows_update_install':
            from django.conf import settings
            from .internal_jobs import internal_capability
            allowed_ids = getattr(settings, 'NIGHTOWL_WINDOWS_UPDATE_INSTALL_ALLOWED_ENDPOINT_IDS', ())
            if not getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED', False):
                return {'enabled': False, 'reason': 'operational_actions_disabled'}
            if not getattr(settings, 'NIGHTOWL_WINDOWS_UPDATE_INSTALL_ENABLED', False):
                return {'enabled': False, 'reason': 'windows_update_install_disabled'}
            if str(endpoint.pk) not in {str(value) for value in allowed_ids}:
                return {'enabled': False, 'reason': 'endpoint_not_allowed'}
            if not internal_capability(endpoint, 'windows_update_install:1'):
                return {'enabled': False, 'reason': 'action_capability_unconfirmed'}
        elif action.action_id == 'printer_profile_operation':
            from django.conf import settings
            from .printer_operations import _endpoint_allowed, unreconciled_printer_operation
            if not getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED', False):
                return {'enabled': False, 'reason': 'operational_actions_disabled'}
            allowed, reason = _endpoint_allowed(endpoint)
            if not allowed:
                return {'enabled': False, 'reason': reason}
            if unreconciled_printer_operation(endpoint):
                return {'enabled': False, 'reason': 'printer_operation_reconciliation_required'}
        elif action.dynamic_capability:
            return {'enabled': False, 'reason': 'action_parameters_required_for_capability'}
        elif action.required_capabilities or action.capability_any_of:
            from .internal_jobs import internal_capability
            if any(not internal_capability(endpoint, capability) for capability in action.required_capabilities):
                return {'enabled': False, 'reason': 'action_capability_unconfirmed'}
            if any(not any(internal_capability(endpoint, capability) for capability in group)
                   for group in action.capability_any_of):
                return {'enabled': False, 'reason': 'action_capability_unconfirmed'}
        return {'enabled': True, 'reason': ''}
