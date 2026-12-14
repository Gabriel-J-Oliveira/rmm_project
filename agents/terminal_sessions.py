"""DEC-04D.1 control plane. Tickets are never persisted in plaintext or URLs."""
import hashlib
import hmac
import secrets
import re
import uuid
from datetime import timedelta
from ipaddress import ip_address

from django.conf import settings
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction, IntegrityError, OperationalError
from django.db.models import Q
from django.utils import timezone
from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from config.authz import is_nightowl_technical_user
from .authentication import authenticate_agent_token
from .identity import validate_runtime_identity
from .internal_jobs import internal_capability
from .models import AgentMachine, TerminalSession, TerminalAccessGrant, AdminTerminalAccessGrant, AuditEvent
from .services import create_audit_event

MAX_SESSIONS = 4
LIFETIME_SECONDS = 300
CONSENT_SECONDS = 120
TICKET_SECONDS = 30
INLINE_AUTHORIZATION_MINUTES = frozenset({15, 30, 60})


def enabled():
    return (getattr(settings, 'NIGHTOWL_TERMINAL_ENABLED', False) and
            getattr(settings, 'NIGHTOWL_TERMINAL_SINGLE_PROCESS', False))


def loopback_allowed(address):
    try:
        return getattr(settings, 'NIGHTOWL_TERMINAL_TEST_LOOPBACK', False) and ip_address(address).is_loopback
    except ValueError:
        return False


def require_control(request):
    if not enabled():
        raise ValueError('terminal_disabled')
    if not request.is_secure() and not loopback_allowed(request.META.get('REMOTE_ADDR', '')):
        raise PermissionError('tls_required')


def audit(session, event, reason=''):
    actor = (AuditEvent.ACTOR_USER if event in ('requested', 'operator_connected', 'cancelled') else
             AuditEvent.ACTOR_AGENT if event == 'agent_connected' else AuditEvent.ACTOR_SYSTEM)
    metadata = {'session_id': str(session.pk), 'operator_id': session.operator_id, 'mode': session.mode}
    if session.grant_ttl_minutes is not None:
        metadata['authorization_duration_minutes'] = session.grant_ttl_minutes
    if event == 'ready' and session.consent_at:
        metadata.update(consent_to_ready_ms=round((timezone.now()-session.consent_at).total_seconds()*1000, 3),
            identity_sid=session.identity_sid, integrity=session.identity_integrity, elevated=False,
            windows_account_name=session.windows_account_name)
    if event == 'ready' and session.mode == 'admin_auth':
        metadata.update(identity_sid=session.identity_sid, integrity=session.identity_integrity, elevated=True,
            windows_account_name=session.windows_account_name)
    create_audit_event(event_type='terminal.' + event, title='Terminal transport ' + event,
        description=reason, endpoint=session.endpoint, actor_type=actor,
        actor_name=session.operator.get_username() if actor == AuditEvent.ACTOR_USER else
            'NightOwlAgent' if actor == AuditEvent.ACTOR_AGENT else 'Sistema',
        metadata=metadata)


def record_rejection(session_id):
    session = TerminalSession.objects.select_related('operator', 'endpoint').filter(pk=session_id).first()
    if session:
        audit(session, 'connection_rejected', 'credential_or_transport_rejected')


def authorize(operator, endpoint, mode=None, *, inline_authorization=False):
    has_mode_permission = (has_explicit_admin_permission(operator, 'open_admin_terminalsession')
        if mode == 'admin_auth' else operator.has_perm('agents.open_terminalsession'))
    if (not operator.is_active or not is_nightowl_technical_user(operator) or
            not has_mode_permission or
            (mode != 'admin_auth' and not inline_authorization and not TerminalAccessGrant.objects.filter(operator=operator,
                endpoint=endpoint, enabled=True, expires_at__gt=timezone.now()).exists())):
        raise PermissionError('terminal_forbidden')
    if (not endpoint.is_active or endpoint.has_terminal_lifecycle or not endpoint.machine_id or
            AgentMachine.objects.filter(machine_id__iexact=endpoint.machine_id).count() != 1):
        raise PermissionError('endpoint_unavailable')


def has_explicit_admin_permission(operator, codename='open_admin_terminalsession'):
    """Admin terminal permission must be assigned directly or through a group.

    Django's has_perm() grants every permission to superusers implicitly. This
    capability intentionally requires an auditable assignment even for them.
    """
    if not operator.is_active:
        return False
    permission = Permission.objects.filter(
        content_type__app_label='agents',
        content_type__model='terminalsession',
        codename=codename,
    ).first()
    if permission is None:
        return False
    return (operator.user_permissions.filter(pk=permission.pk).exists() or
            operator.groups.filter(permissions__pk=permission.pk).exists())


def _inline_admin_scope_allowed(operator, endpoint):
    if not getattr(settings, 'NIGHTOWL_TERMINAL_ADMIN_PILOT_ONLY', True):
        return False
    from .terminal_grants import PILOT_ENDPOINT_ID, PILOT_MACHINE_ID, PILOT_OPERATOR_USERNAME
    return (endpoint.pk == PILOT_ENDPOINT_ID and
        str(endpoint.machine_id or '').casefold() == PILOT_MACHINE_ID.casefold() and
        str(operator.get_username()).strip().casefold() == PILOT_OPERATOR_USERNAME.casefold())


def validate_session(session):
    if not enabled() or session.status not in TerminalSession.ACTIVE:
        raise PermissionError('session_closed')
    if session.expires_at <= timezone.now():
        raise PermissionError('session_expired')
    if session.status == 'awaiting_consent' and session.consent_deadline <= timezone.now():
        raise PermissionError('consent_expired')
    inline_admin_attempt = (session.mode == 'admin_auth' and
        session.grant_ttl_minutes in INLINE_AUTHORIZATION_MINUTES and
        session.admin_auth_attempt_status in ('pending', 'submitted', 'accepted'))
    authorize(session.operator, session.endpoint, session.mode)
    validate_mode(session.operator, session.endpoint, session.mode,
        inline_authorization=inline_admin_attempt, session=session)
    if (session.machine_id != session.endpoint.machine_id or
            not hmac.compare_digest(session.agent_identity, session.endpoint.agent_token_hash)):
        raise PermissionError('identity_changed')


def issue_ticket(session, role):
    ticket = secrets.token_urlsafe(32)
    setattr(session, role + '_ticket_hash', hashlib.sha256(ticket.encode()).hexdigest())
    setattr(session, role + '_ticket_expires', timezone.now() + timedelta(seconds=TICKET_SECONDS))
    return ticket


def connection_info(session, role, ticket):
    return {'session_id': str(session.pk), 'credential': ticket, 'expires_at': session.expires_at.isoformat(),
        'ticket_seconds': TICKET_SECONDS, 'websocket_path': f'/ws/terminal/{session.pk}/{role}/',
        'mode': session.mode, 'execution': session.mode in ('conpty', 'admin_auth'), 'protocol': 1,
        'machine_id': session.machine_id, 'operator_id': str(session.operator_id)}


def validate_mode(operator, endpoint, mode, *, inline_authorization=False, session=None):
    if mode not in ('synthetic', 'conpty', 'admin_auth'):
        raise ValueError('terminal_mode_invalid')
    expiry = Q(expires_at__gt=timezone.now())
    if not settings.NIGHTOWL_TERMINAL_ADMIN_PILOT_ONLY:
        expiry |= Q(expires_at__isnull=True)
    if mode == 'admin_auth':
        revoked_admin_grant = AdminTerminalAccessGrant.objects.filter(
            operator=operator, endpoint=endpoint, enabled=False).exists()
        pending_inline = (inline_authorization and _inline_admin_scope_allowed(operator, endpoint) and
            not revoked_admin_grant and
            (session is None or (session.grant_ttl_minutes in INLINE_AUTHORIZATION_MINUTES and
                session.admin_auth_attempt_status in ('pending', 'submitted', 'accepted'))))
        existing_grant = AdminTerminalAccessGrant.objects.filter(expiry, operator=operator,
            endpoint=endpoint, enabled=True, machine_id=endpoint.machine_id).exists()
        if (not getattr(settings, 'NIGHTOWL_TERMINAL_ADMIN_AUTH_ENABLED', False) or
                not has_explicit_admin_permission(operator) or not (existing_grant or pending_inline) or
                not internal_capability(endpoint, 'remote_terminal_admin_auth:1')):
            raise PermissionError('terminal_execution_not_authorized')
    if mode == 'conpty' and inline_authorization:
        existing_grant = TerminalAccessGrant.objects.filter(operator=operator, endpoint=endpoint).first()
        if existing_grant and (not existing_grant.enabled or existing_grant.allow_admin_auth):
            raise PermissionError('terminal_assisted_grant_revoked_or_mixed')
    if mode == 'conpty' and (not getattr(settings, 'NIGHTOWL_TERMINAL_CONPTY_ENABLED', False) or
            not inline_authorization and not TerminalAccessGrant.objects.filter(operator=operator,
                endpoint=endpoint, enabled=True, allow_conpty=True, expires_at__gt=timezone.now()).exists() or
            not internal_capability(endpoint, 'remote_terminal_conpty:1')):
        raise PermissionError('terminal_execution_not_authorized')


def _mode_availability(available=False, code='', reason='', inline=False):
    return {'available': available, 'inline_authorization': inline,
        'reason_code': code, 'reason': reason}


def _mode_configuration_block(endpoint, mode):
    if not enabled():
        return _mode_availability(code='terminal_disabled',
            reason='Terminal remoto ou modo de processo único está desativado no backend.')
    if mode == 'conpty' and not getattr(settings, 'NIGHTOWL_TERMINAL_BROWSER_ENABLED', False):
        return _mode_availability(code='terminal_browser_disabled',
            reason='A interface de terminal no navegador está desativada no backend.')
    if mode == 'conpty' and not getattr(settings, 'NIGHTOWL_TERMINAL_CONPTY_ENABLED', False):
        return _mode_availability(code='conpty_disabled', reason='Terminal ConPTY está desativado no backend.')
    if mode == 'admin_auth' and not getattr(settings, 'NIGHTOWL_TERMINAL_ADMIN_AUTH_ENABLED', False):
        return _mode_availability(code='admin_auth_disabled', reason='Terminal administrativo está desativado no backend.')
    if not endpoint.is_active or endpoint.has_terminal_lifecycle:
        return _mode_availability(code='endpoint_unavailable',
            reason='Endpoint inativo ou em ciclo de vida terminal.')
    if (not endpoint.machine_id or
            AgentMachine.objects.filter(machine_id__iexact=endpoint.machine_id).count() != 1):
        return _mode_availability(code='identity_unavailable',
            reason='A identidade do endpoint não está confirmada como única.')
    return None


def _admin_auth_mode_availability(operator, endpoint):
    from .models import AdminTerminalAccessGrant
    from .terminal_grants import PILOT_ENDPOINT_ID, PILOT_MACHINE_ID, PILOT_OPERATOR_USERNAME

    if not is_nightowl_technical_user(operator) or not has_explicit_admin_permission(
            operator, 'open_admin_terminalsession'):
        return _mode_availability(code='rbac_denied',
            reason='Seu usuário não possui autorização RBAC para terminal administrativo.')
    revoked = AdminTerminalAccessGrant.objects.filter(
        operator=operator, endpoint=endpoint, enabled=False).exists()
    if revoked:
        return _mode_availability(code='grant_revoked',
            reason='A autorização administrativa foi revogada e exige restauração administrativa.')
    grant = AdminTerminalAccessGrant.objects.filter(operator=operator, endpoint=endpoint,
        enabled=True, machine_id=endpoint.machine_id).first()
    grant_current = bool(grant and (grant.expires_at is None and
        not getattr(settings, 'NIGHTOWL_TERMINAL_ADMIN_PILOT_ONLY', True) or
        grant.expires_at and grant.expires_at > timezone.now()))
    inline = (getattr(settings, 'NIGHTOWL_TERMINAL_ADMIN_PILOT_ONLY', True) and
        endpoint.pk == PILOT_ENDPOINT_ID and
        str(endpoint.machine_id or '').casefold() == PILOT_MACHINE_ID.casefold() and
        str(operator.get_username()).strip().casefold() == PILOT_OPERATOR_USERNAME.casefold())
    if not grant_current and not inline:
        return _mode_availability(code='grant_missing', inline=inline,
            reason='Não existe grant administrativo vigente para este operador e endpoint.')
    for capability in ('remote_terminal_transport:1', 'remote_terminal_admin_auth:1'):
        if not internal_capability(endpoint, capability):
            return _mode_availability(code='capability_unconfirmed', inline=inline,
                reason=f'O heartbeat recente não confirmou {capability}.')
    try:
        authorize(operator, endpoint, 'admin_auth')
        validate_mode(operator, endpoint, 'admin_auth', inline_authorization=inline)
    except (ValueError, PermissionError):
        return _mode_availability(code='authorization_unavailable', inline=inline,
            reason='Outro requisito de autorização administrativa não foi atendido.')
    return _mode_availability(available=True, code='available', inline=inline)


def _conpty_mode_availability(operator, endpoint):
    from .assisted_terminal_grants import can_issue_inline_assisted_grant

    if not is_nightowl_technical_user(operator) or not has_explicit_admin_permission(
            operator, 'open_terminalsession'):
        return _mode_availability(code='rbac_denied',
            reason='Seu usuário não tem autorização RBAC para terminal assistido.')
    grant = TerminalAccessGrant.objects.filter(operator=operator, endpoint=endpoint).first()
    grant_current = bool(grant and grant.enabled and grant.allow_conpty and grant.expires_at and
        grant.expires_at > timezone.now())
    inline = can_issue_inline_assisted_grant(operator, endpoint.pk)
    if grant and not grant.enabled:
        return _mode_availability(code='grant_revoked', inline=inline,
            reason='A autorização ConPTY foi revogada e exige restauração administrativa.')
    if grant and grant.allow_admin_auth:
        return _mode_availability(code='grant_mode_conflict', inline=inline,
            reason='A autorização existente mistura modos; solicite revisão administrativa.')
    if not grant_current and not inline:
        return _mode_availability(code='grant_missing', inline=inline,
            reason='Este operador não está no escopo de autorização inline do piloto.')
    for capability in ('remote_terminal_transport:1', 'remote_terminal_conpty:1'):
        if not internal_capability(endpoint, capability):
            return _mode_availability(code='capability_unconfirmed', inline=inline,
                reason=f'O heartbeat recente não confirmou {capability}.')
    try:
        authorize(operator, endpoint, 'conpty', inline_authorization=not grant_current)
        validate_mode(operator, endpoint, 'conpty', inline_authorization=not grant_current)
    except (ValueError, PermissionError):
        return _mode_availability(code='authorization_unavailable', inline=inline,
            reason='Outro requisito de autorização do terminal não foi atendido.')
    return _mode_availability(available=True, code='available', inline=inline)


def mode_availability(operator, endpoint, mode):
    """Return page diagnostics using the same authorization gates as session creation."""
    if mode not in ('conpty', 'admin_auth'):
        return _mode_availability(code='terminal_mode_invalid', reason='Modalidade de terminal inválida.')
    blocked = _mode_configuration_block(endpoint, mode)
    if blocked:
        return blocked
    if mode == 'admin_auth':
        return _admin_auth_mode_availability(operator, endpoint)
    return _conpty_mode_availability(operator, endpoint)


@transaction.atomic
def close_session(session_id, reason, status='closed'):
    reference = TerminalSession.objects.only('endpoint_id', 'operator_id', 'mode').get(pk=session_id)
    AgentMachine.objects.select_for_update().get(pk=reference.endpoint_id)
    grant = None
    grant_model = None
    if reference.mode == 'conpty':
        grant_model = TerminalAccessGrant
    elif reference.mode == 'admin_auth':
        grant_model = AdminTerminalAccessGrant
    if grant_model:
        grant = grant_model.objects.select_for_update().filter(
            endpoint_id=reference.endpoint_id, operator_id=reference.operator_id,
            inline_session_id=session_id).first()
    session = TerminalSession.objects.select_for_update(of=('self',)).select_related(
        'endpoint', 'operator').get(pk=session_id)
    if session.status in TerminalSession.ACTIVE:
        now = timezone.now()
        auth_attempt_event = None
        if session.mode == 'admin_auth' and session.admin_auth_attempt_status in ('pending', 'submitted', 'accepted'):
            auth_attempt_event = ('cancelled' if session.admin_auth_attempt_status == 'pending' else 'indeterminate')
            session.admin_auth_attempt_status = auth_attempt_event
        authorization_result = None
        if session.inline_authorization_state in ('pending', 'active'):
            if session.inline_authorization_state == 'active' and grant is not None:
                previous_expiry = grant.expires_at.isoformat() if grant.expires_at else None
                grant.expires_at = now
                grant.save(update_fields=['expires_at', 'updated_at'] if hasattr(grant, 'updated_at') else ['expires_at'])
                session.inline_authorization_state = 'expired'
                authorization_result = 'expired'
            elif session.inline_authorization_state == 'active':
                independent = (AdminTerminalAccessGrant.objects if session.mode == 'admin_auth'
                    else TerminalAccessGrant.objects).filter(endpoint_id=session.endpoint_id,
                        operator_id=session.operator_id, enabled=True).first()
                if independent and independent.inline_session_id is None and independent.expires_at and independent.expires_at > now:
                    session.inline_authorization_state = 'independent_preserved'
                    authorization_result = 'independent_preserved'
                    previous_expiry = independent.expires_at.isoformat()
                else:
                    session.inline_authorization_state = 'not_issued'
                    authorization_result = 'not_issued'
                    previous_expiry = None
            else:
                session.inline_authorization_state = 'not_issued'
                authorization_result = 'not_issued'
                previous_expiry = None
            session.authorization_ended_at = now
            create_audit_event(event_type='terminal.inline_authorization_ended',
                title='Autorização inline encerrada com a sessão',
                description=reason, endpoint=session.endpoint,
                actor_type=AuditEvent.ACTOR_SYSTEM, actor_name='Sistema',
                metadata={'session_id': str(session.pk), 'operator_id': str(session.operator_id),
                    'endpoint_uuid': str(session.endpoint_id), 'machine_id': session.machine_id,
                    'mode': session.mode, 'status': status, 'result': authorization_result,
                    'grant_id': str(grant.pk) if grant is not None else '',
                    'grant_found': grant is not None, 'previous_expires_at': previous_expiry,
                    'authorization_ended_at': now.isoformat()})
        session.status, session.reason, session.closed_at = status, reason, now
        update_fields = ['status', 'reason', 'closed_at', 'inline_authorization_state', 'authorization_ended_at']
        if auth_attempt_event:
            update_fields.append('admin_auth_attempt_status')
        session.save(update_fields=update_fields)
        if auth_attempt_event:
            create_audit_event(event_type='terminal.admin_authentication_' + auth_attempt_event,
                title='Autenticação administrativa ' + auth_attempt_event,
                description='windows_auth_result_unavailable' if auth_attempt_event == 'indeterminate' else 'attempt_cancelled',
                endpoint=session.endpoint, actor_type=AuditEvent.ACTOR_USER,
                actor_name=session.operator.get_username(),
                metadata={'session_id': str(session.pk), 'operator_id': str(session.operator_id),
                    'endpoint_uuid': str(session.endpoint_id), 'machine_id': session.machine_id,
                    'mode': 'admin_auth', 'result': auth_attempt_event,
                    'duration_minutes': session.grant_ttl_minutes})
        audit(session, status, reason)
    return session


@transaction.atomic
def create_session(operator, endpoint_id, mode='synthetic', *, consent_required=False,
                   authorization_minutes=None, session_id=None):
    if not enabled():
        raise ValueError('terminal_disabled')
    # Serialize global admission on PostgreSQL; conditional unique constraints also
    # enforce one active session per endpoint and per operator on SQLite.
    if connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(%s)', [734625190284])
    endpoint = AgentMachine.objects.select_for_update().get(pk=endpoint_id)
    inline_authorization = authorization_minutes is not None and mode in ('conpty', 'admin_auth')
    if inline_authorization and (type(authorization_minutes) is not int or
            authorization_minutes not in INLINE_AUTHORIZATION_MINUTES):
        raise ValueError('terminal_authorization_duration_invalid')
    if authorization_minutes is not None and not inline_authorization:
        raise ValueError('terminal_authorization_duration_invalid')
    authorize(operator, endpoint, mode, inline_authorization=inline_authorization)
    validate_mode(operator, endpoint, mode, inline_authorization=inline_authorization)
    if not internal_capability(endpoint, 'remote_terminal_transport:1'):
        raise ValueError('transport_capability_unconfirmed')
    for stale in TerminalSession.objects.filter(status__in=TerminalSession.ACTIVE, expires_at__lte=timezone.now()):
        close_session(stale.pk, 'session_expired', 'expired')
    if TerminalSession.objects.filter(status__in=TerminalSession.ACTIVE).count() >= MAX_SESSIONS:
        raise ValueError('session_limit')
    session = TerminalSession(id=session_id or uuid.uuid4(), operator=operator, endpoint=endpoint,
        machine_id=endpoint.machine_id, mode=mode, grant_ttl_minutes=authorization_minutes,
        inline_authorization_state='pending' if inline_authorization else 'not_applicable',
        admin_auth_attempt_status='pending' if mode == 'admin_auth' else '',
        agent_identity=endpoint.agent_token_hash,
        expires_at=timezone.now() + timedelta(seconds=LIFETIME_SECONDS))
    if consent_required:
        session.status = 'awaiting_consent'
        session.consent_deadline = timezone.now() + timedelta(seconds=CONSENT_SECONDS)
    ticket = None if consent_required else issue_ticket(session, 'operator')
    if mode == 'conpty' and inline_authorization:
        from .assisted_terminal_grants import issue_inline_assisted_grant
        grant = issue_inline_assisted_grant(actor=operator, endpoint_id=endpoint.pk,
            machine_id=endpoint.machine_id, ttl_minutes=authorization_minutes,
            session_id=session.pk)
        session.inline_authorization_state = ('active' if grant.inline_session_id == session.pk
            else 'independent_preserved')
    session.save()
    audit(session, 'requested')
    audit(session, 'authorized')
    return operator_state(session) if consent_required else connection_info(session, 'operator', ticket)


def operator_state(session):
    return {'session_id': str(session.pk), 'status': session.status, 'mode': session.mode,
        'execution': session.mode in ('conpty', 'admin_auth'), 'machine_id': session.machine_id, 'operator_id': str(session.operator_id),
        'expires_at': session.expires_at.isoformat(), 'consent_deadline': session.consent_deadline.isoformat() if session.consent_deadline else None,
        'reason': session.reason if session.status in ('cancelled', 'expired', 'closed') else '',
        'identity': {'sid': session.identity_sid, 'windows_session_id': session.windows_session_id,
            'integrity': session.identity_integrity, 'elevated': session.mode == 'admin_auth',
            'account_name': session.windows_account_name, 'display_name': session.windows_display_name}
            if session.identity_sid else None}


def consent_request(session):
    return {'session_id': str(session.pk), 'machine_id': session.machine_id, 'operator_id': str(session.operator_id),
        'operator_name': session.operator.get_username(), 'endpoint_name': session.endpoint.hostname,
        'expires_at': session.expires_at.isoformat(), 'consent_deadline': session.consent_deadline.isoformat()}


def validate_identity(value):
    base_fields = {'sid', 'windows_session_id', 'integrity', 'elevated'}
    if (not isinstance(value, dict) or set(value) not in (base_fields, base_fields | {'account_name'}) or
            not isinstance(value.get('sid'), str) or len(value['sid']) > 184 or not re.fullmatch(r'S-1-(?:\d+-){1,14}\d+', value['sid']) or
            value['sid'] in ('S-1-5-18', 'S-1-5-19', 'S-1-5-20') or value['elevated'] is not False or
            type(value['windows_session_id']) is not int or not 1 <= value['windows_session_id'] < 2**31 or
            type(value['integrity']) is not int or not 0 < value['integrity'] <= 8192 or
            ('account_name' in value and (not isinstance(value['account_name'], str) or len(value['account_name']) > 512 or
                any(ord(character) < 32 for character in value['account_name'])))):
        raise ValueError('terminal_identity_invalid')
    return {**value, 'account_name': value.get('account_name', '')}


def _admin_identity_display(identity):
    account_name = identity.get('account_name', '')
    display_name = ''
    try:
        from access_inventory.models import ADUser
        display_name = (ADUser.objects.filter(sid=identity['sid'], enabled=True)
            .values_list('display_name', flat=True).first() or '')
    except (ImportError, LookupError):
        pass
    return {**identity, 'account_name': account_name, 'display_name': display_name or account_name}


@transaction.atomic
def accept_consent(endpoint, session_id, decision, identity=None):
    session = TerminalSession.objects.select_for_update(of=('self',)).select_related('operator', 'endpoint').get(pk=session_id, endpoint=endpoint)
    if session.status == 'awaiting_consent' and (session.expires_at <= timezone.now() or session.consent_deadline <= timezone.now()):
        return close_session(session.pk, 'consent_expired', 'expired')
    validate_session(session)
    if session.status != 'awaiting_consent' or decision not in ('approved', 'denied', 'expired'):
        raise ValueError('consent_not_pending')
    if decision != 'approved':
        return close_session(session.pk, 'consent_' + decision, 'expired' if decision == 'expired' else 'cancelled')
    identity = _admin_identity_display(validate_identity(identity))
    session.status, session.consent_at = 'authorized', timezone.now()
    session.identity_sid = identity['sid']
    session.windows_session_id, session.identity_integrity = identity['windows_session_id'], identity['integrity']
    session.windows_account_name = identity['account_name']
    session.windows_display_name = identity['display_name'][:256]
    session.save(update_fields=['status', 'consent_at', 'identity_sid', 'windows_session_id',
        'identity_integrity', 'windows_account_name', 'windows_display_name'])
    audit(session, 'consent_approved')
    return session


@transaction.atomic
def consume_ticket(session_id, role, ticket, owner):
    session = TerminalSession.objects.select_for_update(of=('self',)).select_related('operator', 'endpoint').get(pk=session_id)
    validate_session(session)
    if session.status == 'awaiting_consent':
        raise PermissionError('consent_required')
    if session.transport_owner and session.transport_owner != owner:
        raise PermissionError('wrong_transport_worker')
    digest = hashlib.sha256(ticket.encode()).hexdigest()
    expires = getattr(session, role + '_ticket_expires')
    if (getattr(session, role + '_ticket_used') or not expires or expires <= timezone.now() or
            not hmac.compare_digest(digest, getattr(session, role + '_ticket_hash'))):
        raise PermissionError('invalid_credential')
    # Conditional update prevents concurrent replay even where row locks are unavailable.
    updated = TerminalSession.objects.filter(Q(transport_owner='') | Q(transport_owner=owner),
        pk=session.pk, status__in=TerminalSession.ACTIVE, **{role + '_ticket_used': False}).update(
        **{role + '_ticket_used': True, 'transport_owner': owner, 'status': 'connecting'})
    if updated != 1:
        raise PermissionError('credential_replayed')
    audit(session, role + '_connected')
    return session.mode


def check_live(session_id):
    session = TerminalSession.objects.select_related('operator', 'endpoint').get(pk=session_id)
    validate_session(session)


@transaction.atomic
def begin_admin_auth_attempt(session_id):
    session = TerminalSession.objects.select_for_update(of=('self',)).select_related(
        'operator', 'endpoint').get(pk=session_id)
    validate_session(session)
    if (session.mode != 'admin_auth' or session.status != 'connecting' or
            session.admin_auth_attempt_status != 'pending'):
        raise PermissionError('terminal_admin_auth_attempt_unavailable')
    session.admin_auth_attempt_status = 'submitted'
    session.save(update_fields=['admin_auth_attempt_status'])
    create_audit_event(event_type='terminal.admin_authentication_attempted',
        title='Tentativa de autenticação administrativa iniciada',
        description='credential_submission_authorized_for_ephemeral_forwarding', endpoint=session.endpoint,
        actor_type=AuditEvent.ACTOR_USER, actor_name=session.operator.get_username(),
        metadata={'session_id': str(session.pk), 'operator_id': str(session.operator_id),
            'endpoint_uuid': str(session.endpoint_id), 'machine_id': session.machine_id,
            'mode': 'admin_auth', 'duration_minutes': session.grant_ttl_minutes})
    return session


@transaction.atomic
def reject_admin_auth_attempt(session_id, reason):
    if reason not in ('credentials_rejected', 'administrator_required'):
        raise PermissionError('terminal_admin_auth_result_invalid')
    reference = TerminalSession.objects.only('endpoint_id', 'operator_id').get(pk=session_id)
    AgentMachine.objects.select_for_update().get(pk=reference.endpoint_id)
    AdminTerminalAccessGrant.objects.select_for_update().filter(
        endpoint_id=reference.endpoint_id, operator_id=reference.operator_id,
        inline_session_id=session_id).first()
    session = TerminalSession.objects.select_for_update(of=('self',)).select_related(
        'operator', 'endpoint').get(pk=session_id)
    if (session.mode != 'admin_auth' or session.status != 'connecting' or
            session.admin_auth_attempt_status != 'submitted'):
        raise PermissionError('terminal_admin_auth_result_unexpected')
    session.admin_auth_attempt_status = 'rejected'
    session.save(update_fields=['admin_auth_attempt_status'])
    session = close_session(session.pk, reason, 'cancelled')
    create_audit_event(event_type='terminal.admin_authentication_failed',
        title='Autenticação administrativa Windows rejeitada', description=reason,
        endpoint=session.endpoint, actor_type=AuditEvent.ACTOR_USER,
        actor_name=session.operator.get_username(),
        metadata={'session_id': str(session.pk), 'operator_id': str(session.operator_id),
            'endpoint_uuid': str(session.endpoint_id), 'machine_id': session.machine_id,
            'mode': 'admin_auth', 'result': 'rejected', 'reason': reason,
            'duration_minutes': session.grant_ttl_minutes})
    return session


@transaction.atomic
def accept_admin_auth_attempt(session_id):
    session = TerminalSession.objects.select_for_update(of=('self',)).select_related(
        'operator', 'endpoint').get(pk=session_id)
    validate_session(session)
    if (session.mode != 'admin_auth' or session.status != 'connecting' or
            session.admin_auth_attempt_status != 'submitted'):
        raise PermissionError('terminal_admin_auth_result_unexpected')
    session.admin_auth_attempt_status = 'accepted'
    session.save(update_fields=['admin_auth_attempt_status'])
    create_audit_event(event_type='terminal.admin_authentication_validated',
        title='Credenciais Windows aceitas para a tentativa',
        description='agent_windows_authentication_accepted', endpoint=session.endpoint,
        actor_type=AuditEvent.ACTOR_USER, actor_name=session.operator.get_username(),
        metadata={'session_id': str(session.pk), 'operator_id': str(session.operator_id),
            'endpoint_uuid': str(session.endpoint_id), 'machine_id': session.machine_id,
            'mode': 'admin_auth', 'result': 'accepted',
            'duration_minutes': session.grant_ttl_minutes})
    return session


@transaction.atomic
def mark_ready(session_id, identity=None):
    session_ref = TerminalSession.objects.only('endpoint_id', 'operator_id', 'mode').get(pk=session_id)
    endpoint_id = session_ref.endpoint_id
    AgentMachine.objects.select_for_update().get(pk=endpoint_id)
    if session_ref.mode == 'admin_auth':
        AdminTerminalAccessGrant.objects.select_for_update().filter(
            endpoint_id=endpoint_id, operator_id=session_ref.operator_id).first()
    session = TerminalSession.objects.select_for_update(of=('self',)).select_related('operator', 'endpoint').get(pk=session_id)
    validate_session(session)
    if session.mode == 'admin_auth':
        if session.admin_auth_attempt_status != 'accepted':
            raise PermissionError('terminal_admin_auth_not_attempted')
        base_identity_fields = {'sid', 'windows_session_id', 'integrity', 'elevated'}
        if (not isinstance(identity, dict) or set(identity) not in (base_identity_fields, base_identity_fields | {'account_name'}) or
            not isinstance(identity.get('sid'), str) or not re.fullmatch(r'S-1-(?:\d+-){1,14}\d+', identity['sid']) or len(identity['sid']) > 184 or
            identity['sid'] in ('S-1-5-18', 'S-1-5-19', 'S-1-5-20') or identity.get('elevated') is not True or
            type(identity.get('windows_session_id')) is not int or not 0 <= identity['windows_session_id'] < 2**31 or
            type(identity.get('integrity')) is not int or not 12288 <= identity['integrity'] < 2**31 or
            ('account_name' in identity and (not isinstance(identity['account_name'], str) or len(identity['account_name']) > 512 or
                any(ord(character) < 32 for character in identity['account_name'])))):
            raise PermissionError('terminal_identity_invalid')
        identity = _admin_identity_display(identity)
        session.identity_sid = identity['sid']
        session.windows_session_id = identity['windows_session_id']
        session.identity_integrity = identity['integrity']
        session.windows_account_name = identity['account_name']
        session.windows_display_name = identity['display_name'][:256]
        session.save(update_fields=['identity_sid', 'windows_session_id', 'identity_integrity',
            'windows_account_name', 'windows_display_name'])
        if session.grant_ttl_minutes is not None:
            from .admin_terminal_grants import consolidate_inline_admin_auth_grant
            consolidate_inline_admin_auth_grant(session)
        session.admin_auth_attempt_status = 'succeeded'
        session.save(update_fields=['admin_auth_attempt_status'])
        create_audit_event(event_type='terminal.admin_authentication_succeeded',
            title='Autenticação administrativa Windows validada',
            description='credentials_and_elevated_process_confirmed', endpoint=session.endpoint,
            actor_type=AuditEvent.ACTOR_USER, actor_name=session.operator.get_username(),
            metadata={'session_id': str(session.pk), 'operator_id': str(session.operator_id),
                'endpoint_uuid': str(session.endpoint_id), 'machine_id': session.machine_id,
                'mode': 'admin_auth', 'result': 'accepted',
                'duration_minutes': session.grant_ttl_minutes,
                'identity_sid': identity['sid'], 'integrity': identity['integrity'],
                'elevated': True})
    if session.consent_at:
        identity = _admin_identity_display(validate_identity(identity))
        consent_identity = operator_state(session)['identity']
        security_fields = ('sid', 'windows_session_id', 'integrity', 'elevated')
        if any(identity[field] != consent_identity[field] for field in security_fields):
            raise PermissionError('consent_identity_changed')
        session.windows_account_name = identity['account_name']
        session.windows_display_name = identity['display_name'][:256]
        session.save(update_fields=['windows_account_name', 'windows_display_name'])
    if session.status != 'ready':
        session.status = 'ready'
        session.save(update_fields=['status'])
        audit(session, 'ready')
    return _admin_identity_display(identity) if session.mode == 'admin_auth' else operator_state(session)['identity']


class PrivateTerminalView(APIView):
    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response['Cache-Control'] = 'no-store, private'
        return response


class TerminalOperatorView(PrivateTerminalView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request, endpoint_id):
        attempt_id = uuid.uuid4()
        mode = 'unknown'
        try:
            require_control(request)
            if (not isinstance(request.data, dict) or set(request.data) - {'type', 'protocol', 'mode', 'authorization_minutes'} or
                    request.data.get('type') != 'request' or type(request.data.get('protocol')) is not int or request.data['protocol'] != 1):
                raise ValueError('invalid_request')
            mode = request.data.get('mode', 'synthetic')
            duration = request.data.get('authorization_minutes')
            return Response(create_session(request.user, endpoint_id, mode,
                consent_required=mode == 'conpty', authorization_minutes=duration,
                session_id=attempt_id), status=201)
        except PermissionError:
            # Record rejection metadata only; never tickets, payloads, or headers.
            create_audit_event(event_type='terminal.rejected', title='Terminal request rejected', description='authorization_denied',
                actor_type=AuditEvent.ACTOR_USER, actor_name=request.user.get_username(),
                endpoint=AgentMachine.objects.filter(pk=endpoint_id).first(),
                metadata={'session_id': str(attempt_id), 'attempt_id': str(attempt_id),
                    'endpoint_id': str(endpoint_id), 'mode': mode, 'result': 'rejected'})
            return Response({'error': 'terminal_forbidden'}, status=403)
        except PermissionDenied:
            create_audit_event(event_type='terminal.rejected', title='Terminal request rejected', description='authorization_denied',
                actor_type=AuditEvent.ACTOR_USER, actor_name=request.user.get_username(),
                endpoint=AgentMachine.objects.filter(pk=endpoint_id).first(),
                metadata={'session_id': str(attempt_id), 'attempt_id': str(attempt_id),
                    'endpoint_id': str(endpoint_id), 'mode': mode, 'result': 'rejected'})
            return Response({'error': 'terminal_forbidden'}, status=403)
        except AgentMachine.DoesNotExist:
            create_audit_event(event_type='terminal.rejected', title='Terminal request rejected', description='endpoint_not_found',
                actor_type=AuditEvent.ACTOR_USER, actor_name=request.user.get_username(),
                endpoint=AgentMachine.objects.filter(pk=endpoint_id).first(),
                metadata={'session_id': str(attempt_id), 'attempt_id': str(attempt_id),
                    'endpoint_id': str(endpoint_id), 'mode': mode, 'result': 'rejected'})
            return Response({'error': 'endpoint_not_found'}, status=404)
        except (ValueError, ValidationError, IntegrityError, OperationalError):
            create_audit_event(event_type='terminal.rejected', title='Terminal request rejected', description='terminal_unavailable_or_invalid',
                actor_type=AuditEvent.ACTOR_USER, actor_name=request.user.get_username(),
                endpoint=AgentMachine.objects.filter(pk=endpoint_id).first(),
                metadata={'session_id': str(attempt_id), 'attempt_id': str(attempt_id),
                    'endpoint_id': str(endpoint_id), 'mode': mode, 'result': 'rejected'})
            return Response({'error': 'terminal_unavailable_or_invalid'}, status=409)


class AdminTerminalGrantView(PrivateTerminalView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request, endpoint_id):
        from .terminal_grants import PILOT_ENDPOINT_ID, PILOT_OPERATOR_USERNAME
        pilot_only = settings.NIGHTOWL_TERMINAL_ADMIN_PILOT_ONLY
        if ((pilot_only and endpoint_id != PILOT_ENDPOINT_ID) or not is_nightowl_technical_user(request.user) or
                not has_explicit_admin_permission(request.user, 'manage_admin_terminal_grant')):
            return Response({'error': 'forbidden'}, status=403)
        endpoint = AgentMachine.objects.filter(pk=endpoint_id).first()
        if not endpoint:
            return Response({'error': 'endpoint_not_found'}, status=404)
        beneficiary = PILOT_OPERATOR_USERNAME if pilot_only else request.query_params.get('beneficiary', '').strip()
        if not beneficiary or len(beneficiary) > 150:
            return Response({'error': 'invalid_beneficiary'}, status=400)
        matching = list(AdminTerminalAccessGrant.objects.filter(endpoint=endpoint,
            operator__username__iexact=beneficiary)[:2])
        grant = matching[0] if len(matching) == 1 else None
        now = timezone.now()
        return Response({'endpoint_id': str(endpoint.pk), 'machine_id': endpoint.machine_id,
            'grant_enabled': bool(grant and grant.enabled),
            'grant_current': bool(grant and grant.enabled and grant.machine_id == endpoint.machine_id
                and (not pilot_only if grant.expires_at is None else grant.expires_at > now)),
            'expires_at': grant.expires_at.isoformat() if grant and grant.expires_at is not None else None,
            'admin_auth_enabled': bool(getattr(settings, 'NIGHTOWL_TERMINAL_ADMIN_AUTH_ENABLED', False)),
            'capability_ready': internal_capability(endpoint, 'remote_terminal_admin_auth:1')})

    def post(self, request, endpoint_id):
        if not request.is_secure() and not loopback_allowed(request.META.get('REMOTE_ADDR', '')):
            return Response({'error': 'forbidden'}, status=403)
        from .admin_terminal_grants import change_admin_terminal_grant
        try:
            if not isinstance(request.data, dict) or set(request.data) - {'action', 'machine_id', 'reason', 'approval_ref', 'ttl_minutes', 'beneficiary'}:
                raise ValueError('invalid_request')
            result = change_admin_terminal_grant(actor=request.user, endpoint_id=endpoint_id,
                machine_id=request.data.get('machine_id'), action=request.data.get('action'),
                reason=request.data.get('reason'), approval_ref=request.data.get('approval_ref'),
                ttl_minutes=request.data.get('ttl_minutes'), beneficiary=request.data.get('beneficiary'))
            return Response(result, status=200)
        except PermissionDenied:
            return Response({'error': 'forbidden'}, status=403)
        except (ValueError, ValidationError):
            return Response({'error': 'invalid_or_unavailable'}, status=400)
        except OperationalError:
            return Response({'error': 'grant_busy'}, status=409)


class AssistedTerminalGrantView(PrivateTerminalView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def _authorized(self, user, endpoint_id):
        from .assisted_terminal_grants import can_manage_assisted_grant
        return can_manage_assisted_grant(user, endpoint_id)

    def get(self, request, endpoint_id):
        if not self._authorized(request.user, endpoint_id):
            return Response({'error': 'forbidden'}, status=403)
        from .assisted_terminal_grants import inspect_assisted_grant
        try:
            return Response(inspect_assisted_grant(endpoint_id=endpoint_id))
        except AgentMachine.DoesNotExist:
            return Response({'error': 'endpoint_not_found'}, status=404)

    def post(self, request, endpoint_id):
        if not self._authorized(request.user, endpoint_id):
            return Response({'error': 'forbidden'}, status=403)
        if not request.is_secure() and not loopback_allowed(request.META.get('REMOTE_ADDR', '')):
            return Response({'error': 'https_required'}, status=403)
        try:
            if not isinstance(request.data, dict) or set(request.data) - {
                    'action', 'machine_id', 'reason', 'approval_ref', 'ttl_minutes'}:
                raise ValueError('invalid_request')
            from .assisted_terminal_grants import change_assisted_grant
            return Response(change_assisted_grant(actor=request.user, endpoint_id=endpoint_id,
                machine_id=request.data.get('machine_id'), action=request.data.get('action'),
                reason=request.data.get('reason'), approval_ref=request.data.get('approval_ref'),
                ttl_minutes=request.data.get('ttl_minutes')))
        except PermissionDenied:
            return Response({'error': 'forbidden'}, status=403)
        except (ValueError, ValidationError):
            return Response({'error': 'invalid_or_unavailable'}, status=400)
        except OperationalError:
            return Response({'error': 'grant_busy'}, status=409)


class TerminalCancelView(TerminalOperatorView):
    def post(self, request, session_id):
        try:
            require_control(request)
            if set(request.data) - {'type', 'csrfmiddlewaretoken'} or request.data.get('type') != 'cancel':
                raise ValueError('invalid_request')
            session = TerminalSession.objects.get(pk=session_id, operator=request.user)
            close_session(session.pk, 'operator_cancelled', 'cancelled')
            return Response({'session_id': str(session.pk), 'status': 'cancelled'})
        except TerminalSession.DoesNotExist:
            return Response({'error': 'session_not_found'}, status=404)
        except PermissionError:
            return Response({'error': 'terminal_forbidden'}, status=403)
        except ValueError:
            return Response({'error': 'terminal_disabled_or_invalid'}, status=409)


class TerminalAgentPollView(PrivateTerminalView):
    authentication_classes = []
    permission_classes = []

    @transaction.atomic
    def post(self, request):
        endpoint = authenticate_agent_token(request)
        try:
            require_control(request)
            if not isinstance(request.data, dict) or set(request.data) != {'machine_id'} or request.data['machine_id'] != endpoint.machine_id:
                raise ValueError('invalid_identity')
            validate_runtime_identity(endpoint, request.data)
            now = timezone.now()
            stale_sessions = list(TerminalSession.objects.filter(endpoint=endpoint,
                status__in=TerminalSession.ACTIVE).filter(
                    Q(expires_at__lte=now) | Q(status='awaiting_consent', consent_deadline__lte=now)
                ).values_list('pk', 'status', 'consent_deadline', 'expires_at'))
            for stale_id, stale_status, consent_deadline, session_expiry in stale_sessions:
                reason = ('consent_expired' if stale_status == 'awaiting_consent' and
                    consent_deadline and consent_deadline <= now else 'session_expired')
                close_session(stale_id, reason, 'expired')
            session = TerminalSession.objects.select_for_update(of=('self',)).select_related('operator', 'endpoint').filter(
                endpoint=endpoint, status__in=TerminalSession.ACTIVE, agent_ticket_hash='',
                expires_at__gt=now).exclude(status='awaiting_consent', consent_deadline__lte=now).first()
            if not session:
                return Response({'session': None})
            validate_session(session)
            if session.status == 'awaiting_consent':
                return Response({'session': None, 'consent_request': consent_request(session)})
            ticket = issue_ticket(session, 'agent')
            session.save(update_fields=['agent_ticket_hash', 'agent_ticket_expires'])
            return Response({'session': connection_info(session, 'agent', ticket)})
        except PermissionError:
            return Response({'error': 'terminal_forbidden'}, status=403)
        except ValueError:
            return Response({'error': 'terminal_disabled_or_invalid'}, status=409)


class TerminalOperatorStatusView(TerminalOperatorView):
    @transaction.atomic
    def get(self, request, session_id):
        try:
            require_control(request)
            session = TerminalSession.objects.select_for_update(of=('self',)).select_related('operator', 'endpoint').get(pk=session_id, operator=request.user)
            if session.status in TerminalSession.ACTIVE:
                try:
                    validate_session(session)
                except PermissionError:
                    session = close_session(session.pk, 'authorization_or_consent_expired', 'expired')
            return Response(operator_state(session))
        except TerminalSession.DoesNotExist:
            return Response({'error': 'session_not_found'}, status=404)
        except (ValueError, PermissionError):
            return Response({'error': 'terminal_unavailable'}, status=403)


class TerminalOperatorConnectView(TerminalOperatorView):
    @transaction.atomic
    def post(self, request, session_id):
        try:
            require_control(request)
            if request.data != {'type': 'connect', 'protocol': 1} or type(request.data.get('protocol')) is not int:
                raise ValueError('invalid_connect')
            session = TerminalSession.objects.select_for_update(of=('self',)).select_related('operator','endpoint').get(pk=session_id,operator=request.user)
            validate_session(session)
            if session.status not in ('authorized','connecting') or session.operator_ticket_hash:
                raise ValueError('ticket_already_issued_or_not_authorized')
            ticket=issue_ticket(session,'operator')
            session.save(update_fields=['operator_ticket_hash','operator_ticket_expires'])
            audit(session,'operator_ticket_issued')
            result=operator_state(session)
            result.update(connection_info(session,'operator',ticket))
            return Response(result)
        except TerminalSession.DoesNotExist:
            return Response({'error':'session_not_found'},status=404)
        except (ValueError,PermissionError):
            return Response({'error':'terminal_connect_rejected'},status=409)


class TerminalAgentConsentView(PrivateTerminalView):
    authentication_classes = []
    permission_classes = []

    def post(self, request, session_id):
        endpoint = authenticate_agent_token(request)
        try:
            require_control(request)
            if (not isinstance(request.data, dict) or set(request.data) - {'machine_id', 'decision', 'identity'} or
                    request.data.get('machine_id') != endpoint.machine_id):
                raise ValueError('invalid_consent')
            validate_runtime_identity(endpoint, request.data)
            session = accept_consent(endpoint, session_id, request.data.get('decision'), request.data.get('identity'))
            return Response({'session_id': str(session.pk), 'status': session.status})
        except TerminalSession.DoesNotExist:
            return Response({'error': 'session_not_found'}, status=404)
        except (ValueError, PermissionError):
            return Response({'error': 'consent_rejected'}, status=409)
