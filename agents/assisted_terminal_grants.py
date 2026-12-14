"""Audited, pilot-scoped management of assisted ConPTY authorization."""
from datetime import timedelta
import uuid

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.utils import timezone

from config.authz import is_nightowl_technical_user
from .models import AgentMachine, AuditEvent, TerminalAccessGrant, TerminalSession
from .terminal_grants import (PILOT_ENDPOINT_ID, PILOT_MACHINE_ID,
                              PILOT_OPERATOR_USERNAME, validate_grant_context)

MAX_CONPTY_GRANT_MINUTES = 60
INLINE_CONPTY_GRANT_MINUTES = frozenset({15, 30, 60})


def _has_explicit_permission(user, codename):
    from .terminal_sessions import has_explicit_admin_permission
    return has_explicit_admin_permission(user, codename)


def can_manage_assisted_grant(user, endpoint_id):
    """Authorize pilot grant management by a designated manager or the pilot operator."""
    try:
        requested_id = uuid.UUID(str(endpoint_id))
    except (TypeError, ValueError, AttributeError):
        return False
    if (requested_id != PILOT_ENDPOINT_ID or not getattr(user, 'is_active', False) or
            not is_nightowl_technical_user(user)):
        return False
    if _has_explicit_permission(user, 'manage_conpty_terminal_grant'):
        return True
    return (str(user.get_username()).strip().casefold() == PILOT_OPERATOR_USERNAME.casefold() and
            _has_explicit_permission(user, 'self_manage_conpty_terminal_grant'))


def can_issue_inline_assisted_grant(user, endpoint_id):
    """Availability check for the pilot self-service path; managers still use the grant panel."""
    from .terminal_sessions import has_explicit_admin_permission
    return (can_manage_assisted_grant(user, endpoint_id) and
        str(user.get_username()).strip().casefold() == PILOT_OPERATOR_USERNAME.casefold() and
        _has_explicit_permission(user, 'self_manage_conpty_terminal_grant') and
        has_explicit_admin_permission(user, 'open_terminalsession'))


def _resolve(*, endpoint_id, machine_id, lock=False, grant_action=False):
    try:
        requested_id = uuid.UUID(str(endpoint_id))
    except (TypeError, ValueError, AttributeError):
        raise ValidationError('UUID completo do endpoint inválido.') from None
    if requested_id != PILOT_ENDPOINT_ID:
        raise PermissionDenied('A gestão ConPTY nesta homologação está limitada ao UUID piloto.')
    if str(machine_id or '').strip().casefold() != PILOT_MACHINE_ID:
        raise PermissionDenied('Machine ID não corresponde ao piloto autorizado.')

    endpoints = AgentMachine.objects
    if lock:
        endpoints = endpoints.select_for_update()
    endpoint = endpoints.filter(pk=PILOT_ENDPOINT_ID).first()
    if endpoint is None:
        raise AgentMachine.DoesNotExist
    if grant_action and (not endpoint.is_active or endpoint.has_terminal_lifecycle):
        raise PermissionDenied('Endpoint inativo ou em ciclo de vida terminal.')
    if grant_action:
        if str(endpoint.machine_id or '').casefold() != PILOT_MACHINE_ID:
            raise PermissionDenied('Identidade atual do endpoint diverge do Machine ID aprovado.')
        if AgentMachine.objects.filter(machine_id__iexact=PILOT_MACHINE_ID).exclude(pk=endpoint.pk).exists():
            raise PermissionDenied('Machine ID duplicado; identidade do piloto ambígua.')

    users = get_user_model().objects
    if lock:
        users = users.select_for_update()
    matches = list(users.filter(username__iexact=PILOT_OPERATOR_USERNAME)[:2])
    if len(matches) != 1:
        raise ValidationError('Beneficiário piloto ausente ou não único.')
    operator = matches[0]
    if grant_action and (not operator.is_active or not is_nightowl_technical_user(operator) or
                         not operator.has_perm('agents.open_terminalsession')):
        raise PermissionDenied('Beneficiário inativo, não técnico ou sem agents.open_terminalsession.')
    return endpoint, operator


def inspect_assisted_grant(*, endpoint_id):
    endpoint, operator = _resolve(endpoint_id=endpoint_id, machine_id=PILOT_MACHINE_ID)
    grant = TerminalAccessGrant.objects.filter(endpoint=endpoint, operator=operator).first()
    now = timezone.now()
    current = bool(grant and grant.enabled and grant.allow_conpty and
                   grant.expires_at and grant.expires_at > now)
    return {
        'endpoint_id': str(endpoint.pk), 'machine_id': endpoint.machine_id,
        'machine_id_diverged': str(endpoint.machine_id or '').casefold() != PILOT_MACHINE_ID,
        'operator': operator.get_username(), 'grant_exists': grant is not None,
        'grant_enabled': bool(grant and grant.enabled),
        'allow_conpty': bool(grant and grant.allow_conpty),
        'allow_admin_auth': bool(grant and grant.allow_admin_auth),
        'grant_current': current,
        'expires_at': grant.expires_at.isoformat() if grant and grant.expires_at else None,
        'active_sessions': TerminalSession.objects.filter(endpoint=endpoint, operator=operator,
            mode='conpty', status__in=TerminalSession.ACTIVE).count(),
        'admin_auth_enabled': bool(getattr(settings, 'NIGHTOWL_TERMINAL_ADMIN_AUTH_ENABLED', False)),
    }


@transaction.atomic
def change_assisted_grant(*, actor, endpoint_id, machine_id, action, reason,
                          approval_ref, ttl_minutes=None):
    if action not in {'grant', 'revoke'}:
        raise ValidationError('Ação inválida.')
    if not can_manage_assisted_grant(actor, endpoint_id):
        raise PermissionDenied('Permissão explícita para gerir este grant ConPTY obrigatória.')
    reason, approval_ref = validate_grant_context(reason, approval_ref)
    if action == 'grant':
        if type(ttl_minutes) is not int or not 1 <= ttl_minutes <= MAX_CONPTY_GRANT_MINUTES:
            raise ValidationError(f'Validade deve ser de 1 a {MAX_CONPTY_GRANT_MINUTES} minutos.')
    elif ttl_minutes is not None:
        raise ValidationError('Validade só se aplica à concessão ou renovação.')
    if connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL lock_timeout = '3s'")
    endpoint, operator = _resolve(endpoint_id=endpoint_id, machine_id=machine_id,
        lock=True, grant_action=action == 'grant')
    if actor.pk == operator.pk and not _has_explicit_permission(
            actor, 'self_manage_conpty_terminal_grant'):
        raise PermissionDenied('A autogestão exige a permissão específica self_manage_conpty_terminal_grant.')

    grants = TerminalAccessGrant.objects.select_for_update()
    grant = grants.filter(endpoint=endpoint, operator=operator).first()
    if grant and grant.allow_admin_auth:
        raise PermissionDenied('O registro contém allow_admin_auth=true; revisão administrativa separada obrigatória.')
    if action == 'revoke' and not grant:
        raise ValidationError('Grant ConPTY inexistente; nenhuma alteração foi feita.')

    previous = ({'enabled': grant.enabled, 'allow_conpty': grant.allow_conpty,
                 'allow_admin_auth': grant.allow_admin_auth,
                 'expires_at': grant.expires_at.isoformat() if grant.expires_at else None}
                if grant else None)
    now = timezone.now()
    if action == 'grant':
        if grant is None:
            grant = TerminalAccessGrant(operator=operator, endpoint=endpoint)
        grant.enabled = True
        grant.allow_conpty = True
        grant.allow_admin_auth = False
        grant.expires_at = now + timedelta(minutes=ttl_minutes)
        grant.inline_session_id = None
        grant.save()
        event_suffix = 'granted' if previous is None else 'renewed'
    else:
        grant.enabled = False
        grant.allow_conpty = False
        grant.save(update_fields=['enabled', 'allow_conpty'])
        event_suffix = 'revoked'

    closed_sessions = 0
    if action == 'revoke':
        from .terminal_sessions import close_session
        session_ids = list(TerminalSession.objects.filter(endpoint=endpoint, operator=operator,
            mode='conpty', status__in=TerminalSession.ACTIVE).values_list('pk', flat=True))
        for session_id in session_ids:
            closed_sessions += close_session(session_id, 'grant_revoked', status='cancelled').status == 'cancelled'

    AuditEvent.objects.create(event_type=f'terminal.conpty_grant_{event_suffix}',
        title=f'Autorização ConPTY {event_suffix}', description=reason,
        severity=AuditEvent.SEVERITY_SECURITY if action == 'revoke' else AuditEvent.SEVERITY_SUCCESS,
        actor_type=AuditEvent.ACTOR_USER, actor_name=actor.get_username(), endpoint=endpoint,
        metadata={'grant_id': str(grant.pk), 'operator_id': str(operator.pk),
            'operator': operator.get_username(), 'executor_id': str(actor.pk),
            'executor': actor.get_username(), 'endpoint_uuid': str(endpoint.pk),
            'machine_id': endpoint.machine_id,
            'expected_machine_id': PILOT_MACHINE_ID,
            'machine_id_diverged': str(endpoint.machine_id or '').casefold() != PILOT_MACHINE_ID,
            'action': event_suffix,
            'expires_at': grant.expires_at.isoformat() if grant.expires_at else None,
            'allow_conpty': grant.allow_conpty, 'allow_admin_auth': grant.allow_admin_auth,
            'approval_ref': approval_ref, 'reason': reason, 'previous': previous,
            'closed_sessions': closed_sessions})
    return {'action': event_suffix, 'grant_id': str(grant.pk),
        'enabled': grant.enabled, 'allow_conpty': grant.allow_conpty,
        'expires_at': grant.expires_at.isoformat() if grant.expires_at else None,
        'closed_sessions': closed_sessions}


@transaction.atomic
def issue_inline_assisted_grant(*, actor, endpoint_id, machine_id, ttl_minutes, session_id):
    """Issue an audited, short-lived ConPTY grant during the operator's own request."""
    if type(ttl_minutes) is not int or ttl_minutes not in INLINE_CONPTY_GRANT_MINUTES:
        raise ValidationError('Validade ConPTY deve ser de 15, 30 ou 60 minutos.')
    if not can_manage_assisted_grant(actor, endpoint_id):
        raise PermissionDenied('Escopo RBAC do terminal assistido não autorizado.')
    from .terminal_sessions import has_explicit_admin_permission
    if not has_explicit_admin_permission(actor, 'open_terminalsession'):
        raise PermissionDenied('Permissão explícita agents.open_terminalsession obrigatória.')
    endpoint, operator = _resolve(endpoint_id=endpoint_id, machine_id=machine_id,
        lock=True, grant_action=True)
    if actor.pk != operator.pk or not _has_explicit_permission(
            actor, 'self_manage_conpty_terminal_grant'):
        raise PermissionDenied('A autorização inline só pode ser emitida pelo operador preautorizado.')

    grant = TerminalAccessGrant.objects.select_for_update().filter(
        endpoint=endpoint, operator=operator).first()
    if grant and not grant.enabled:
        raise PermissionDenied('Autorização ConPTY revogada; a restauração exige o fluxo administrativo.')
    if grant and grant.allow_admin_auth:
        raise PermissionDenied('Grant misto requer revisão administrativa; nenhum modo foi alterado.')
    if (grant and grant.inline_session_id is None and grant.allow_conpty and
            grant.expires_at and grant.expires_at > timezone.now()):
        AuditEvent.objects.create(event_type='terminal.conpty_inline_authorization_preserved',
            title='Autorização ConPTY independente preservada',
            description='independent_grant_preserved', severity=AuditEvent.SEVERITY_INFO,
            actor_type=AuditEvent.ACTOR_USER, actor_name=actor.get_username(), endpoint=endpoint,
            metadata={'grant_id': str(grant.pk), 'operator_id': str(operator.pk),
                'endpoint_uuid': str(endpoint.pk), 'machine_id': endpoint.machine_id,
                'mode': 'conpty', 'session_id': str(session_id),
                'authorization_source': 'independent_grant'})
        return grant
    expires_at = timezone.now() + timedelta(minutes=ttl_minutes)
    previous_expiry = grant.expires_at.isoformat() if grant and grant.expires_at else None
    if grant is None:
        grant = TerminalAccessGrant.objects.create(operator=operator, endpoint=endpoint,
            enabled=True, allow_conpty=True, allow_admin_auth=False, expires_at=expires_at,
            inline_session_id=session_id)
        action = 'granted'
    else:
        grant.enabled = True
        grant.allow_conpty = True
        grant.expires_at = expires_at
        grant.inline_session_id = session_id
        grant.save(update_fields=['enabled', 'allow_conpty', 'expires_at', 'inline_session_id'])
        action = 'renewed'
    AuditEvent.objects.create(event_type=f'terminal.conpty_grant_{action}',
        title='Terminal assistido autorizado pela abertura da sessão',
        description='inline_terminal_request', severity=AuditEvent.SEVERITY_SUCCESS,
        actor_type=AuditEvent.ACTOR_USER, actor_name=actor.get_username(), endpoint=endpoint,
        metadata={'grant_id': str(grant.pk), 'operator_id': str(operator.pk),
            'endpoint_uuid': str(endpoint.pk), 'machine_id': endpoint.machine_id,
            'mode': 'conpty', 'duration_minutes': ttl_minutes,
            'expires_at': expires_at.isoformat(), 'session_id': str(session_id),
            'authorization_source': 'terminal_open', 'previous_expires_at': previous_expiry,
            'allow_admin_auth': False})
    return grant
