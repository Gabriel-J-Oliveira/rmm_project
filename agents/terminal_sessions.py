"""DEC-04D.1 control plane. Tickets are never persisted in plaintext or URLs."""
import hashlib
import hmac
import secrets
import re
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
    if event == 'ready' and session.consent_at:
        metadata.update(consent_to_ready_ms=round((timezone.now()-session.consent_at).total_seconds()*1000, 3),
            identity_sid=session.identity_sid, integrity=session.identity_integrity, elevated=False)
    if event == 'ready' and session.mode == 'admin_auth':
        metadata.update(identity_sid=session.identity_sid, integrity=session.identity_integrity, elevated=True)
    create_audit_event(event_type='terminal.' + event, title='Terminal transport ' + event,
        description=reason, endpoint=session.endpoint, actor_type=actor,
        actor_name=session.operator.get_username() if actor == AuditEvent.ACTOR_USER else
            'NightOwlAgent' if actor == AuditEvent.ACTOR_AGENT else 'Sistema',
        metadata=metadata)


def record_rejection(session_id):
    session = TerminalSession.objects.select_related('operator', 'endpoint').filter(pk=session_id).first()
    if session:
        audit(session, 'connection_rejected', 'credential_or_transport_rejected')


def authorize(operator, endpoint, mode=None):
    if (not operator.is_active or not is_nightowl_technical_user(operator) or
            not operator.has_perm('agents.open_terminalsession') or
            (mode == 'admin_auth' and not has_explicit_admin_permission(operator)) or
            (mode != 'admin_auth' and not TerminalAccessGrant.objects.filter(operator=operator,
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


def validate_session(session):
    if not enabled() or session.status not in TerminalSession.ACTIVE:
        raise PermissionError('session_closed')
    if session.expires_at <= timezone.now():
        raise PermissionError('session_expired')
    if session.status == 'awaiting_consent' and session.consent_deadline <= timezone.now():
        raise PermissionError('consent_expired')
    authorize(session.operator, session.endpoint, session.mode)
    validate_mode(session.operator, session.endpoint, session.mode)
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


def validate_mode(operator, endpoint, mode):
    if mode not in ('synthetic', 'conpty', 'admin_auth'):
        raise ValueError('terminal_mode_invalid')
    expiry = Q(expires_at__gt=timezone.now())
    if not settings.NIGHTOWL_TERMINAL_ADMIN_PILOT_ONLY:
        expiry |= Q(expires_at__isnull=True)
    if mode == 'admin_auth' and (
            not getattr(settings, 'NIGHTOWL_TERMINAL_ADMIN_AUTH_ENABLED', False) or
            not has_explicit_admin_permission(operator) or
            not AdminTerminalAccessGrant.objects.filter(expiry, operator=operator, endpoint=endpoint, enabled=True,
                machine_id=endpoint.machine_id).exists() or
            not internal_capability(endpoint, 'remote_terminal_admin_auth:1')):
        raise PermissionError('terminal_execution_not_authorized')
    if mode == 'conpty' and (not getattr(settings, 'NIGHTOWL_TERMINAL_CONPTY_ENABLED', False) or
            not TerminalAccessGrant.objects.filter(operator=operator, endpoint=endpoint, enabled=True,
                allow_conpty=True, expires_at__gt=timezone.now()).exists() or
            not internal_capability(endpoint, 'remote_terminal_conpty:1')):
        raise PermissionError('terminal_execution_not_authorized')


@transaction.atomic
def close_session(session_id, reason, status='closed'):
    session = TerminalSession.objects.select_for_update(of=('self',)).select_related('endpoint', 'operator').get(pk=session_id)
    if session.status in TerminalSession.ACTIVE:
        session.status, session.reason, session.closed_at = status, reason, timezone.now()
        session.save(update_fields=['status', 'reason', 'closed_at'])
        audit(session, status, reason)
    return session


@transaction.atomic
def create_session(operator, endpoint_id, mode='synthetic', *, consent_required=False):
    if not enabled():
        raise ValueError('terminal_disabled')
    # Serialize global admission on PostgreSQL; conditional unique constraints also
    # enforce one active session per endpoint and per operator on SQLite.
    if connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(%s)', [734625190284])
    endpoint = AgentMachine.objects.select_for_update().get(pk=endpoint_id)
    authorize(operator, endpoint, mode)
    validate_mode(operator, endpoint, mode)
    if not internal_capability(endpoint, 'remote_terminal_transport:1'):
        raise ValueError('transport_capability_unconfirmed')
    for stale in TerminalSession.objects.filter(status__in=TerminalSession.ACTIVE, expires_at__lte=timezone.now()):
        close_session(stale.pk, 'session_expired', 'expired')
    if TerminalSession.objects.filter(status__in=TerminalSession.ACTIVE).count() >= MAX_SESSIONS:
        raise ValueError('session_limit')
    session = TerminalSession(operator=operator, endpoint=endpoint, machine_id=endpoint.machine_id, mode=mode,
        agent_identity=endpoint.agent_token_hash, expires_at=timezone.now() + timedelta(seconds=LIFETIME_SECONDS))
    if consent_required:
        session.status = 'awaiting_consent'
        session.consent_deadline = timezone.now() + timedelta(seconds=CONSENT_SECONDS)
    ticket = None if consent_required else issue_ticket(session, 'operator')
    session.save()
    audit(session, 'requested')
    audit(session, 'authorized')
    return operator_state(session) if consent_required else connection_info(session, 'operator', ticket)


def operator_state(session):
    return {'session_id': str(session.pk), 'status': session.status, 'mode': session.mode,
        'execution': session.mode in ('conpty', 'admin_auth'), 'machine_id': session.machine_id, 'operator_id': str(session.operator_id),
        'expires_at': session.expires_at.isoformat(), 'consent_deadline': session.consent_deadline.isoformat() if session.consent_deadline else None,
        'identity': {'sid': session.identity_sid, 'windows_session_id': session.windows_session_id,
            'integrity': session.identity_integrity, 'elevated': session.mode == 'admin_auth'} if session.identity_sid else None}


def consent_request(session):
    return {'session_id': str(session.pk), 'machine_id': session.machine_id, 'operator_id': str(session.operator_id),
        'operator_name': session.operator.get_username(), 'endpoint_name': session.endpoint.hostname,
        'expires_at': session.expires_at.isoformat(), 'consent_deadline': session.consent_deadline.isoformat()}


def validate_identity(value):
    if (not isinstance(value, dict) or set(value) != {'sid', 'windows_session_id', 'integrity', 'elevated'} or
            not isinstance(value.get('sid'), str) or len(value['sid']) > 184 or not re.fullmatch(r'S-1-(?:\d+-){1,14}\d+', value['sid']) or
            value['sid'] in ('S-1-5-18', 'S-1-5-19', 'S-1-5-20') or value['elevated'] is not False or
            type(value['windows_session_id']) is not int or not 1 <= value['windows_session_id'] < 2**31 or
            type(value['integrity']) is not int or not 0 < value['integrity'] <= 8192):
        raise ValueError('terminal_identity_invalid')
    return value


def _admin_identity_display(identity):
    account_name = identity.get('account_name', '')
    display_name = ''
    try:
        from access_inventory.models import ADUser
        display_name = (ADUser.objects.filter(sid=identity['sid'], enabled=True)
            .values_list('display_name', flat=True).first() or '')
    except (ImportError, LookupError):
        pass
    return {**identity, 'account_name': account_name, 'display_name': display_name}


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
    identity = validate_identity(identity)
    session.status, session.consent_at = 'authorized', timezone.now()
    session.identity_sid = identity['sid']
    session.windows_session_id, session.identity_integrity = identity['windows_session_id'], identity['integrity']
    session.save(update_fields=['status', 'consent_at', 'identity_sid', 'windows_session_id', 'identity_integrity'])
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
def mark_ready(session_id, identity=None):
    session = TerminalSession.objects.select_for_update(of=('self',)).select_related('operator', 'endpoint').get(pk=session_id)
    validate_session(session)
    if session.mode == 'admin_auth':
        base_identity_fields = {'sid', 'windows_session_id', 'integrity', 'elevated'}
        if (not isinstance(identity, dict) or set(identity) not in (base_identity_fields, base_identity_fields | {'account_name'}) or
            not isinstance(identity.get('sid'), str) or not re.fullmatch(r'S-1-(?:\d+-){1,14}\d+', identity['sid']) or len(identity['sid']) > 184 or
            identity['sid'] in ('S-1-5-18', 'S-1-5-19', 'S-1-5-20') or identity.get('elevated') is not True or
            type(identity.get('windows_session_id')) is not int or not 0 <= identity['windows_session_id'] < 2**31 or
            type(identity.get('integrity')) is not int or not 12288 <= identity['integrity'] < 2**31 or
            ('account_name' in identity and (not isinstance(identity['account_name'], str) or len(identity['account_name']) > 512 or
                any(ord(character) < 32 for character in identity['account_name'])))):
            raise PermissionError('terminal_identity_invalid')
        session.identity_sid = identity['sid']
        session.windows_session_id = identity['windows_session_id']
        session.identity_integrity = identity['integrity']
        session.save(update_fields=['identity_sid', 'windows_session_id', 'identity_integrity'])
    if session.consent_at:
        validate_identity(identity)
        if identity != operator_state(session)['identity']:
            raise PermissionError('consent_identity_changed')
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
        try:
            require_control(request)
            if (not isinstance(request.data, dict) or set(request.data) - {'type', 'protocol', 'mode'} or
                    request.data.get('type') != 'request' or type(request.data.get('protocol')) is not int or request.data['protocol'] != 1):
                raise ValueError('invalid_request')
            mode = request.data.get('mode', 'synthetic')
            return Response(create_session(request.user, endpoint_id, mode, consent_required=mode == 'conpty'), status=201)
        except PermissionError:
            # Record rejection metadata only; never tickets, payloads, or headers.
            create_audit_event(event_type='terminal.rejected', title='Terminal request rejected', description='authorization_denied',
                actor_type=AuditEvent.ACTOR_USER, actor_name=request.user.get_username(), metadata={'endpoint_id': str(endpoint_id)})
            return Response({'error': 'terminal_forbidden'}, status=403)
        except AgentMachine.DoesNotExist:
            return Response({'error': 'endpoint_not_found'}, status=404)
        except (ValueError, IntegrityError, OperationalError):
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
        from .terminal_grants import PILOT_ENDPOINT_ID
        return (endpoint_id == PILOT_ENDPOINT_ID and is_nightowl_technical_user(user) and
                has_explicit_admin_permission(user, 'manage_conpty_terminal_grant'))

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
            session = TerminalSession.objects.select_for_update(of=('self',)).select_related('operator', 'endpoint').filter(
                endpoint=endpoint, status__in=TerminalSession.ACTIVE, agent_ticket_hash='').first()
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
