import asyncio
from django.test import tag
import json
import os
import subprocess
import uuid
from pathlib import Path
from datetime import timedelta
from unittest.mock import patch
from django.core.exceptions import PermissionDenied

from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.test import LiveServerTestCase
from django.urls import reverse
from django.utils import timezone
from access_inventory.models import ADUser

from . import terminal_sessions as sessions, terminal_transport as transport
from .models import (AgentMachine, AssetAgentLink, AssetRecord, AuditEvent, InventorySnapshot,
                     PhysicalAsset, TerminalAccessGrant, AdminTerminalAccessGrant, TerminalSession)
from .terminal_test_harness import LoopbackASGI, WSClient
from .test_terminal_transport import fixture


def enable_admin(machine, operator):
    operator.user_permissions.add(Permission.objects.get(content_type__app_label='agents',
        codename='use_homologated_operations'))
    snapshot = InventorySnapshot.objects.get(machine=machine)
    snapshot.raw_payload['agent']['capabilities'].append('remote_terminal_admin_auth:1')
    snapshot.save(update_fields=['raw_payload'])
    for cache in ('_perm_cache', '_user_perm_cache', '_group_perm_cache'):
        operator.__dict__.pop(cache, None)


def accept_admin_credentials(info):
    sessions.consume_ticket(info['session_id'], 'operator', info['credential'], transport.OWNER)
    sessions.begin_admin_auth_attempt(info['session_id'])
    sessions.accept_admin_auth_attempt(info['session_id'])


@override_settings(NIGHTOWL_TERMINAL_ENABLED=True, NIGHTOWL_TERMINAL_SINGLE_PROCESS=True,
    NIGHTOWL_TERMINAL_ADMIN_AUTH_ENABLED=True, NIGHTOWL_TERMINAL_CONPTY_ENABLED=True,
    NIGHTOWL_TERMINAL_BROWSER_ENABLED=True)
class AdminAuthControlTests(TestCase):
    def test_central_permission_authorizes_both_modes_without_endpoint_grants(self):
        machine, _, operator = fixture('admin-auth-separated-grants')
        self.client.force_login(operator)
        response = self.client.get(reverse('endpoint-detail', args=[machine.pk]))
        self.assertFalse(response.context['terminal_admin_auth_available'])
        with self.assertRaises(PermissionError):
            sessions.create_session(operator, machine.pk, 'admin_auth')

        enable_admin(machine, operator)
        snapshot = InventorySnapshot.objects.get(machine=machine)
        snapshot.raw_payload['agent']['capabilities'].append('remote_terminal_conpty:1')
        snapshot.save(update_fields=['raw_payload'])
        response = self.client.get(reverse('endpoint-detail', args=[machine.pk]))
        self.assertTrue(response.context['terminal_admin_auth_available'])
        self.assertTrue(response.context['terminal_available'])
        for mode in ('conpty', 'admin_auth'):
            session = sessions.create_session(operator, machine.pk, mode,
                consent_required=mode == 'conpty')
            self.assertIsNotNone(TerminalSession.objects.get(pk=session['session_id']))
            sessions.close_session(session['session_id'], 'synthetic_test_closed')

    def test_central_permission_is_explicit_and_not_endpoint_scoped(self):
        machine, _, operator = fixture('admin-auth-permission-required')
        snapshot = InventorySnapshot.objects.get(machine=machine)
        with self.assertRaises(PermissionError):
            sessions.create_session(operator, machine.pk, 'admin_auth')
        enable_admin(machine, operator)
        info = sessions.create_session(operator, machine.pk, 'admin_auth')
        sessions.close_session(info['session_id'], 'synthetic_test_closed')

        other_machine, _, other_operator = fixture('admin-auth-wrong-scope')
        enable_admin(other_machine, other_operator)
        other_info = sessions.create_session(other_operator, other_machine.pk, 'admin_auth')
        sessions.close_session(other_info['session_id'], 'synthetic_test_closed')

        wrong_operator = get_user_model().objects.create_user('wrong-admin-operator', is_staff=True,
            password='synthetic-only')
        with self.assertRaises(PermissionError):
            sessions.create_session(wrong_operator, machine.pk, 'admin_auth')

    def test_admin_mode_rejects_missing_capability_and_preserves_conpty(self):
        machine, _, operator = fixture('admin-auth-capability-required')
        enable_admin(machine, operator)
        snapshot = InventorySnapshot.objects.get(machine=machine)
        snapshot.raw_payload['agent']['capabilities'].remove('remote_terminal_admin_auth:1')
        snapshot.save(update_fields=['raw_payload'])
        with self.assertRaises(PermissionError):
            sessions.create_session(operator, machine.pk, 'admin_auth')

        snapshot.raw_payload['agent']['capabilities'].append('remote_terminal_conpty:1')
        snapshot.save(update_fields=['raw_payload'])
        with override_settings(NIGHTOWL_TERMINAL_CONPTY_ENABLED=True):
            self.assertIsNone(sessions.validate_mode(operator, machine, 'conpty'))

    def test_admin_session_revalidates_permission_capability_flag_and_identity(self):
        machine, _, operator = fixture('admin-auth-revalidation')
        enable_admin(machine, operator)
        info = sessions.create_session(operator, machine.pk, 'admin_auth')
        operator.user_permissions.clear()
        with self.assertRaises(PermissionError):
            sessions.check_live(info['session_id'])
        enable_admin(machine, operator)
        machine.machine_id = str(uuid.uuid4())
        machine.save(update_fields=['machine_id'])
        with self.assertRaises(PermissionError):
            sessions.check_live(info['session_id'])

    def test_central_permission_authorizes_assisted_mode_without_conpty_grant(self):
        machine, _, operator = fixture('central-permission-no-conpty-grant')
        enable_admin(machine, operator)
        snapshot = InventorySnapshot.objects.get(machine=machine)
        snapshot.raw_payload['agent']['capabilities'].append('remote_terminal_conpty:1')
        snapshot.save(update_fields=['raw_payload'])
        session = sessions.create_session(operator, machine.pk, 'conpty', consent_required=True)
        self.assertEqual(session['status'], 'awaiting_consent')
        sessions.close_session(session['session_id'], 'synthetic_cancelled', 'cancelled')

    def test_admin_auth_rejects_missing_or_ambiguous_endpoint_identity(self):
        machine, _, operator = fixture('admin-auth-identity-required')
        enable_admin(machine, operator)
        machine.machine_id = ''
        machine.save(update_fields=['machine_id'])
        with self.assertRaises(PermissionError):
            sessions.create_session(operator, machine.pk, 'admin_auth')

        machine.machine_id = str(uuid.uuid4())
        machine.save(update_fields=['machine_id'])
        AgentMachine.create_with_token(hostname='SYNTHETIC-admin-auth-duplicate', machine_id=machine.machine_id)
        with self.assertRaises(PermissionError):
            sessions.create_session(operator, machine.pk, 'admin_auth')
        self.assertFalse(TerminalSession.objects.exists())

    def test_endpoint_button_respects_status_and_transport_capability(self):
        machine, _, operator = fixture('admin-auth-button')
        enable_admin(machine, operator)
        machine.status = 'online'
        machine.last_logged_user = r'CONTROL\last.user'
        machine.save(update_fields=['status', 'last_logged_user'])
        self.client.force_login(operator)
        url = reverse('endpoint-detail', args=[machine.pk])
        response = self.client.get(url)
        self.assertContains(response, 'data-terminal-open')
        self.assertNotContains(response, 'data-terminal-open disabled')
        self.assertContains(response, 'data-auth-modal')
        self.assertContains(response, 'data-windows-account')
        self.assertContains(response, 'data-windows-password')
        self.assertNotContains(response, 'name="account"')
        self.assertNotContains(response, 'name="password"')
        self.assertContains(response, 'data-auth-principal')
        self.assertContains(response, 'data-terminal-registered-user>Não identificado')
        self.assertContains(response, 'data-endpoint-uuid=')
        self.assertNotContains(response, 'data-drawer')
        self.assertNotContains(response, 'data-accounts')
        machine.status = 'offline'
        machine.save(update_fields=['status'])
        self.assertContains(self.client.get(url), 'data-terminal-open disabled')
        machine.status = 'online'
        machine.save(update_fields=['status'])
        snapshot = InventorySnapshot.objects.get(machine=machine)
        snapshot.raw_payload['agent']['capabilities'].remove('remote_terminal_transport:1')
        snapshot.save(update_fields=['raw_payload'])
        response = self.client.get(url)
        self.assertContains(response, 'data-terminal-open disabled')
        self.assertContains(response, 'remote_terminal_transport:1')

    @override_settings(NIGHTOWL_TERMINAL_BROWSER_ENABLED=True, NIGHTOWL_TERMINAL_CONPTY_ENABLED=True)
    def test_both_modes_render_without_sharing_consent_or_loading_xterm_twice(self):
        machine, _, operator = fixture('admin-and-assisted')
        enable_admin(machine, operator)
        machine.status = 'online'
        machine.save(update_fields=['status'])
        snapshot = InventorySnapshot.objects.get(machine=machine)
        snapshot.raw_payload['agent']['capabilities'].append('remote_terminal_conpty:1')
        snapshot.save(update_fields=['raw_payload'])
        self.client.force_login(operator)
        response = self.client.get(reverse('endpoint-detail', args=[machine.pk]))
        self.assertContains(response, 'data-admin-auth')
        self.assertTrue(response.context['terminal_available'], response.context['terminal_unavailable_reason'])
        self.assertTrue(response.context['terminal_admin_auth_available'])
        self.assertEqual(response.context['terminal_admin_auth_unavailable_reason'], '')
        self.assertEqual(response.context['terminal_conpty_unavailable_reason'], '')
        self.assertContains(response, 'data-terminal-conpty-panel')
        self.assertContains(response, 'data-terminal-admin-auth-available="true"')
        self.assertContains(response, 'data-terminal-conpty-available="true"')
        self.assertContains(response, 'data-terminal-mode-chooser')
        self.assertContains(response, 'data-terminal-mode-select="admin_auth"')
        self.assertContains(response, 'data-terminal-mode-select="conpty"')
        html = response.content.decode()
        self.assertGreater(html.index('data-terminal-mode-chooser'), html.index('data-endpoint-tab-panel="diagnostics"'))
        self.assertGreater(html.index('data-admin-auth'), html.index('data-endpoint-tab-panel="diagnostics"'))
        self.assertContains(response, '/vendor/xterm/xterm.js', count=1)
        admin = self.client.post(reverse('terminal-session-request', args=[machine.pk]),
            {'type': 'request', 'protocol': 1, 'mode': 'admin_auth'}, content_type='application/json', secure=True)
        self.assertEqual(admin.status_code, 201)
        self.assertIsNone(TerminalSession.objects.get(pk=admin.json()['session_id']).consent_deadline)
        sessions.close_session(admin.json()['session_id'], 'test_closed')
        assisted = self.client.post(reverse('terminal-session-request', args=[machine.pk]),
            {'type': 'request', 'protocol': 1, 'mode': 'conpty'}, content_type='application/json', secure=True)
        self.assertEqual(assisted.status_code, 201)
        self.assertEqual(assisted.json()['status'], 'awaiting_consent')
        self.assertNotIn('credential', assisted.json())

    def test_registered_responsible_requires_permission_confirmed_link_and_current_record(self):
        machine, _, operator = fixture('admin-registered-user')
        enable_admin(machine, operator)
        asset = PhysicalAsset.objects.create(identity_status=PhysicalAsset.IDENTITY_CONFIRMED)
        link = AssetAgentLink.objects.create(asset=asset, endpoint=machine, endpoint_uuid_snapshot=machine.pk,
            machine_id_snapshot=machine.machine_id)
        now = timezone.now()
        for kind, when, name in (
            (AssetRecord.TYPE_RESPONSIBILITY_CHANGE, now - timedelta(days=1), 'Responsavel cadastrado'),
            (AssetRecord.TYPE_RESPONSIBILITY_CHANGE, now + timedelta(days=1), 'Mudanca futura'),
            (AssetRecord.TYPE_OBSERVATION, now, 'Observacao nao atribui responsabilidade'),
        ):
            AssetRecord.objects.create(asset=asset, record_type=kind, occurred_at=when, new_responsible=name)
        self.client.force_login(operator)
        url = reverse('endpoint-detail', args=[machine.pk])
        self.assertContains(self.client.get(url), 'data-terminal-registered-user>Não identificado')
        operator.user_permissions.add(*Permission.objects.filter(content_type__app_label='agents',
            codename__in=('view_agentmachine', 'view_physicalasset')))
        self.assertContains(self.client.get(url), 'data-terminal-registered-user>Responsavel cadastrado')
        link.machine_id_snapshot = str(uuid.uuid4())
        link.save(update_fields=['machine_id_snapshot'])
        self.assertContains(self.client.get(url), 'data-terminal-registered-user>Não identificado')

    def test_logout_closes_session_and_prevents_ticket_reuse(self):
        machine, _, operator = fixture('admin-auth-logout')
        enable_admin(machine, operator)
        info = sessions.create_session(operator, machine.pk, 'admin_auth')
        self.client.force_login(operator)
        self.client.get(reverse('logout'), secure=True)
        session = TerminalSession.objects.get(pk=info['session_id'])
        self.assertEqual(session.status, 'cancelled')
        self.assertEqual(session.reason, 'operator_logout')
        with self.assertRaises(PermissionError): sessions.consume_ticket(session.pk, 'operator', info['credential'], transport.OWNER)

    def test_ready_rejects_system_and_non_elevated_process(self):
        machine, _, operator = fixture('admin-auth-invalid-process')
        enable_admin(machine, operator)
        info = sessions.create_session(operator, machine.pk, 'admin_auth')
        accept_admin_credentials(info)
        identity = {'sid':'S-1-5-21-1-2-3-1001','windows_session_id':0,'integrity':12288,'elevated':True}
        for invalid in ({**identity, 'sid':'S-1-5-18'}, {**identity, 'elevated':False}, {**identity, 'integrity':8192}):
            with self.assertRaises(PermissionError): sessions.mark_ready(info['session_id'], invalid)
        ready_identity = sessions.mark_ready(info['session_id'], identity)
        self.assertEqual(ready_identity, {**identity, 'account_name': '', 'display_name': ''})

    def test_ready_uses_sid_matched_ad_display_name_and_token_account(self):
        machine, _, operator = fixture('admin-auth-display-name')
        enable_admin(machine, operator)
        info = sessions.create_session(operator, machine.pk, 'admin_auth')
        accept_admin_credentials(info)
        sid = 'S-1-5-21-1-2-3-1001'
        ADUser.objects.create(sid=sid, sam_account_name='admin', display_name='Windows Display Name',
            distinguished_name='CN=Admin,OU=Users,DC=control,DC=local')

        result = sessions.mark_ready(info['session_id'], {
            'sid': sid, 'windows_session_id': 3, 'integrity': 12288, 'elevated': True,
            'account_name': r'CONTROL\admin',
        })

        self.assertEqual(result['display_name'], 'Windows Display Name')
        self.assertEqual(result['account_name'], r'CONTROL\admin')
        self.assertEqual(result['sid'], sid)
        self.assertEqual(result['windows_session_id'], 3)

    def test_ready_falls_back_to_token_account_and_handles_missing_name(self):
        for index, account_name in enumerate((r'CONTROL\admin', '')):
            with self.subTest(account_name=account_name):
                machine, _, operator = fixture(f'admin-auth-account-fallback-{index}')
                enable_admin(machine, operator)
                info = sessions.create_session(operator, machine.pk, 'admin_auth')
                accept_admin_credentials(info)
                result = sessions.mark_ready(info['session_id'], {
                    'sid': f'S-1-5-21-1-2-3-{1100 + index}', 'windows_session_id': 3,
                    'integrity': 12288, 'elevated': True, 'account_name': account_name,
                })
                self.assertEqual(result['account_name'], account_name)
                self.assertEqual(result['display_name'], account_name)

    def test_ready_rejects_agent_supplied_display_name(self):
        machine, _, operator = fixture('admin-auth-untrusted-display-name')
        enable_admin(machine, operator)
        info = sessions.create_session(operator, machine.pk, 'admin_auth')
        accept_admin_credentials(info)
        with self.assertRaises(PermissionError):
            sessions.mark_ready(info['session_id'], {
                'sid': 'S-1-5-21-1-2-3-1001', 'windows_session_id': 3,
                'integrity': 12288, 'elevated': True, 'display_name': 'Untrusted form value',
            })

    def test_http_rejects_unauthorized_operator(self):
        machine, _, operator = fixture('admin-auth-owner')
        enable_admin(machine, operator)
        _, _, other = fixture('admin-auth-other')
        other.user_permissions.clear()
        for cache in ('_perm_cache', '_user_perm_cache', '_group_perm_cache'):
            other.__dict__.pop(cache, None)
        self.client.force_login(other)
        response = self.client.post(reverse('terminal-session-request', args=[machine.pk]),
            {'type':'request','protocol':1,'mode':'admin_auth'}, content_type='application/json', secure=True)
        self.assertEqual(response.status_code, 403)
        self.assertFalse(TerminalSession.objects.exists())

    def test_admin_flag_capability_and_one_use_tickets(self):
        machine, _, operator = fixture('admin-auth-control')
        with self.assertRaises(PermissionError): sessions.create_session(operator, machine.pk, 'admin_auth')
        enable_admin(machine, operator)
        with override_settings(NIGHTOWL_TERMINAL_ADMIN_AUTH_ENABLED=False):
            with self.assertRaises(PermissionError): sessions.create_session(operator, machine.pk, 'admin_auth')
        info = sessions.create_session(operator, machine.pk, 'admin_auth')
        self.assertTrue(info['execution'])
        sessions.consume_ticket(info['session_id'], 'operator', info['credential'], transport.OWNER)
        with self.assertRaises(PermissionError): sessions.consume_ticket(info['session_id'], 'operator', info['credential'], transport.OWNER)
        TerminalSession.objects.filter(pk=info['session_id']).update(expires_at=timezone.now() - timedelta(seconds=1))
        with self.assertRaises(PermissionError): sessions.check_live(info['session_id'])


@override_settings(NIGHTOWL_TERMINAL_ENABLED=True, NIGHTOWL_TERMINAL_SINGLE_PROCESS=True,
    NIGHTOWL_TERMINAL_ADMIN_AUTH_ENABLED=True,
    NIGHTOWL_TERMINAL_CONPTY_ENABLED=True, NIGHTOWL_TERMINAL_BROWSER_ENABLED=True)
class InlineTerminalAuthorizationTests(TestCase):
    def setUp(self):
        self.machine, _, self.operator = fixture('inline-terminal')
        enable_admin(self.machine, self.operator)
        snapshot = InventorySnapshot.objects.get(machine=self.machine)
        snapshot.raw_payload['agent']['capabilities'].extend([
            'remote_terminal_conpty:1', 'remote_terminal_admin_auth:1'])
        snapshot.save(update_fields=['raw_payload'])

    def test_consent_security_identity_matches_process_token_with_account_enrichment(self):
        self.client.force_login(self.operator)
        info = self.client.post(reverse('terminal-session-request', args=[self.machine.pk]), {
            'type':'request', 'protocol':1, 'mode':'conpty',
        }, content_type='application/json', secure=True).json()
        tray_identity = {'sid':'S-1-5-21-1-2-3-1001', 'windows_session_id':2,
            'integrity':8192, 'elevated':False}
        sessions.accept_consent(self.machine, info['session_id'], 'approved', tray_identity)

        process_identity = {**tray_identity, 'account_name':r'PILOT\user'}
        ready_identity = sessions.mark_ready(info['session_id'], process_identity)

        self.assertEqual(ready_identity['sid'], tray_identity['sid'])
        self.assertEqual(ready_identity['windows_session_id'], tray_identity['windows_session_id'])
        self.assertEqual(ready_identity['account_name'], r'PILOT\user')
        self.assertEqual(ready_identity['display_name'], r'PILOT\user')
        row = TerminalSession.objects.get(pk=info['session_id'])
        self.assertEqual(row.windows_account_name, r'PILOT\user')

        with self.assertRaises(PermissionError):
            sessions.mark_ready(info['session_id'], {**process_identity, 'windows_session_id':3})

    def test_terminal_history_distinguishes_outcomes_and_deduplicates_attempts(self):
        from dashboard.views import _terminal_session_audit_projection
        import uuid

        self.operator.user_permissions.add(Permission.objects.get(content_type__app_label='agents', codename='view_auditevent'))
        cases = [
            ('admin_auth', 'closed', 'operator_closed', 'succeeded', 'Encerrado'),
            ('conpty', 'closed', 'operator_closed', '', 'Encerrado'),
            ('conpty', 'cancelled', 'operator_cancelled', '', 'Cancelado'),
            ('conpty', 'cancelled', 'consent_denied', '', 'Recusado'),
            ('conpty', 'expired', 'consent_expired', '', 'Expirado'),
            ('admin_auth', 'cancelled', 'credentials_rejected', 'rejected', 'Falha de autenticação'),
            ('admin_auth', 'closed', 'unsupported_control', 'succeeded', 'Falha'),
        ]
        for mode, status, reason, auth, expected in cases:
            session = TerminalSession.objects.create(endpoint=self.machine, operator=self.operator,
                machine_id=self.machine.machine_id, agent_identity='test', mode=mode, status=status,
                reason=reason, admin_auth_attempt_status=auth, expires_at=timezone.now() + timedelta(minutes=15),
                closed_at=timezone.now())
            if expected == 'Encerrado':
                AuditEvent.objects.create(endpoint=self.machine, event_type='terminal.ready', title='Ready',
                    metadata={'session_id': str(session.pk)})
        attempt = str(uuid.uuid4())
        for _ in range(2):
            AuditEvent.objects.create(endpoint=self.machine, event_type='terminal.rejected', title='Rejected',
                description='authorization_denied', metadata={'attempt_id': attempt, 'mode': 'conpty'})
        rows = _terminal_session_audit_projection(self.machine, self.operator)
        self.assertCountEqual([row['statusLabel'] for row in rows], [case[-1] for case in cases] + ['Recusado'])
        self.assertEqual(sum(row['sessionId'] == attempt for row in rows), 1)
        self.assertEqual(len({row['sessionId'] for row in rows}), len(rows))
        self.assertNotIn('password', json.dumps(rows).lower())

    def test_endpoint_jobs_history_projects_real_terminal_and_rejected_attempts_only_for_audit_viewers(self):
        self.client.force_login(self.operator)
        request_url = reverse('terminal-session-request', args=[self.machine.pk])
        response = self.client.post(request_url, {'type':'request','protocol':1,'mode':'conpty',
            }, content_type='application/json', secure=True)
        self.assertEqual(response.status_code, 201, response.content)
        session_id = response.json()['session_id']
        identity = {'sid':'S-1-5-21-1-2-3-1001','windows_session_id':2,
            'integrity':8192,'elevated':False,'account_name':'PILOT\\user'}
        sessions.accept_consent(self.machine, session_id, 'approved', identity)
        sessions.mark_ready(session_id, identity)
        sessions.close_session(session_id, 'operator_closed')

        outsider = get_user_model().objects.create_user('terminal-history-outsider', is_staff=True)
        self.client.force_login(outsider)
        rejected = self.client.post(request_url, {'type':'request','protocol':1,'mode':'conpty',
            }, content_type='application/json', secure=True)
        self.assertEqual(rejected.status_code, 403)
        self.assertEqual(AuditEvent.objects.filter(endpoint=self.machine, event_type='terminal.rejected').count(), 1)

        self.operator.user_permissions.add(Permission.objects.get(content_type__app_label='agents', codename='view_auditevent'))
        self.client.force_login(self.operator)
        payload = self.client.get(reverse('api-endpoint-detail', args=[self.machine.pk]), secure=True).json()
        rows = payload['terminal_sessions']
        session_row = next(row for row in rows if row['sessionId'] == session_id)
        rejection_row = next(row for row in rows if row['isAttempt'])
        self.assertEqual(session_row['windowsAccount'], 'PILOT\\user')
        self.assertEqual(session_row['authorizationState'], 'not_applicable')
        self.assertTrue(any(item['event'] == 'Terminal pronto' for item in session_row['timeline']))
        self.assertEqual(rejection_row['mode'], 'conpty')
        self.assertEqual(rejection_row['status'], 'rejected')
        self.assertEqual(payload['jobs'], [])
        self.assertNotIn('credential', json.dumps(rows).lower())

        self.operator.user_permissions.remove(Permission.objects.get(content_type__app_label='agents', codename='view_auditevent'))
        hidden_payload = self.client.get(reverse('api-endpoint-detail', args=[self.machine.pk]), secure=True).json()
        self.assertEqual(hidden_payload['terminal_sessions'], [])

    def test_assisted_request_requires_central_permission_and_rejects_grant_fields(self):
        url = reverse('terminal-session-request', args=[self.machine.pk])
        self.client.force_login(self.operator)
        self.assertEqual(self.client.post(url, {'type':'request','protocol':1,'mode':'conpty',
            'authorization_minutes':15}, content_type='application/json', secure=True).status_code, 409)
        self.operator.user_permissions.clear()
        self.assertEqual(self.client.post(url, {'type':'request','protocol':1,'mode':'conpty'},
            content_type='application/json', secure=True).status_code, 403)
        self.assertFalse(TerminalSession.objects.exists())

    def test_dashboard_allows_pilot_inline_modes_without_preexisting_grant(self):
        self.machine.status = AgentMachine.STATUS_ONLINE
        self.machine.save(update_fields=['status'])
        TerminalAccessGrant.objects.filter(endpoint=self.machine, operator=self.operator).delete()
        self.client.force_login(self.operator)
        response = self.client.get(reverse('endpoint-detail', args=[self.machine.pk]))
        self.assertTrue(response.context['terminal_available'], response.context['terminal_conpty_unavailable_reason'])
        self.assertTrue(response.context['terminal_admin_auth_available'], response.context['terminal_admin_auth_unavailable_reason'])
        self.assertNotContains(response, 'data-conpty-grant')
        self.assertNotContains(response, 'terminal-grants')

    def test_mode_availability_is_read_only_and_reports_independent_modes(self):
        from .terminal_sessions import mode_availability

        assisted = mode_availability(self.operator, self.machine, 'conpty')
        administrative = mode_availability(self.operator, self.machine, 'admin_auth')
        self.assertTrue(assisted['available'], assisted)
        self.assertTrue(administrative['available'], administrative)
        TerminalAccessGrant.objects.filter(endpoint=self.machine, operator=self.operator).delete()
        self.assertFalse(TerminalAccessGrant.objects.filter(endpoint=self.machine, operator=self.operator,
            enabled=True).exists())
        self.assertFalse(AdminTerminalAccessGrant.objects.filter(endpoint=self.machine, operator=self.operator,
            enabled=True).exists())

    def test_mode_availability_keeps_admin_independent_when_conpty_capability_is_missing(self):
        from .terminal_sessions import mode_availability

        snapshot = InventorySnapshot.objects.get(machine=self.machine)
        snapshot.raw_payload['agent']['capabilities'].remove('remote_terminal_conpty:1')
        snapshot.save(update_fields=['raw_payload'])
        assisted = mode_availability(self.operator, self.machine, 'conpty')
        administrative = mode_availability(self.operator, self.machine, 'admin_auth')
        self.assertFalse(assisted['available'])
        self.assertEqual(assisted['reason_code'], 'capability_unconfirmed')
        self.assertIn('remote_terminal_conpty:1', assisted['reason'])
        self.assertTrue(administrative['available'], administrative)

    def test_admin_terminal_requires_windows_auth_before_ready_and_stores_no_grant(self):
        info = sessions.create_session(self.operator, self.machine.pk, 'admin_auth')
        sessions.consume_ticket(info['session_id'], 'operator', info['credential'], transport.OWNER)
        sessions.begin_admin_auth_attempt(info['session_id'])
        sessions.accept_admin_auth_attempt(info['session_id'])
        identity = {'sid':'S-1-5-21-1-2-3-1001','windows_session_id':2,
            'integrity':12288,'elevated':True}
        sessions.mark_ready(info['session_id'], identity)
        session = TerminalSession.objects.get(pk=info['session_id'])
        self.assertEqual(session.admin_auth_attempt_status, 'succeeded')
        self.assertEqual(session.inline_authorization_state, 'not_applicable')
        self.assertFalse(AdminTerminalAccessGrant.objects.filter(endpoint=self.machine,
            operator=self.operator, enabled=True).exists())
        audit = AuditEvent.objects.filter(endpoint=self.machine,
            event_type='terminal.admin_authentication_succeeded').latest('created_at')
        self.assertEqual(audit.metadata['result'], 'accepted')
        self.assertNotIn('password', audit.metadata)
        sessions.close_session(info['session_id'], 'operator_closed')
        self.assertFalse(AuditEvent.objects.filter(endpoint=self.machine,
            event_type='terminal.admin_authentication_indeterminate',
            metadata__session_id=str(info['session_id'])).exists())

    def test_rejected_cancelled_and_unconfirmed_admin_auth_do_not_create_grant(self):
        rejected = sessions.create_session(self.operator, self.machine.pk, 'admin_auth')
        sessions.consume_ticket(rejected['session_id'], 'operator', rejected['credential'], transport.OWNER)
        sessions.begin_admin_auth_attempt(rejected['session_id'])
        sessions.reject_admin_auth_attempt(rejected['session_id'], 'credentials_rejected')
        self.assertFalse(AdminTerminalAccessGrant.objects.filter(endpoint=self.machine,
            operator=self.operator).exists())

        unconfirmed = sessions.create_session(self.operator, self.machine.pk, 'admin_auth')
        sessions.consume_ticket(unconfirmed['session_id'], 'operator', unconfirmed['credential'], transport.OWNER)
        sessions.begin_admin_auth_attempt(unconfirmed['session_id'])
        with self.assertRaises(PermissionError):
            sessions.mark_ready(unconfirmed['session_id'], {'sid':'S-1-5-21-1-2-3-1001',
                'windows_session_id':2,'integrity':12288,'elevated':True})
        sessions.close_session(unconfirmed['session_id'], 'auth_timeout')
        self.assertFalse(AdminTerminalAccessGrant.objects.filter(endpoint=self.machine,
            operator=self.operator).exists())
        statuses = set(TerminalSession.objects.filter(mode='admin_auth').values_list(
            'admin_auth_attempt_status', flat=True))
        self.assertIn('rejected', statuses)
        self.assertIn('indeterminate', statuses)

    def test_http_rejects_unauthorized_operator(self):
        machine, _, operator = fixture('admin-auth-owner')
        enable_admin(machine, operator)
        _, _, other = fixture('admin-auth-other')
        other.user_permissions.clear()
        for cache in ('_perm_cache', '_user_perm_cache', '_group_perm_cache'):
            other.__dict__.pop(cache, None)
        self.client.force_login(other)
        response = self.client.post(reverse('terminal-session-request', args=[machine.pk]),
            {'type':'request','protocol':1,'mode':'admin_auth'}, content_type='application/json', secure=True)
        self.assertEqual(response.status_code, 403)
        self.assertFalse(TerminalSession.objects.exists())

    def test_admin_capability_and_one_use_tickets(self):
        machine, _, operator = fixture('admin-auth-control')
        with self.assertRaises(PermissionError): sessions.create_session(operator, machine.pk, 'admin_auth')
        enable_admin(machine, operator)
        with override_settings(NIGHTOWL_TERMINAL_ADMIN_AUTH_ENABLED=False):
            with self.assertRaises(PermissionError): sessions.create_session(operator, machine.pk, 'admin_auth')
        info = sessions.create_session(operator, machine.pk, 'admin_auth')
        self.assertTrue(info['execution'])
        sessions.consume_ticket(info['session_id'], 'operator', info['credential'], transport.OWNER)
        with self.assertRaises(PermissionError): sessions.consume_ticket(info['session_id'], 'operator', info['credential'], transport.OWNER)
        TerminalSession.objects.filter(pk=info['session_id']).update(expires_at=timezone.now() - timedelta(seconds=1))
        with self.assertRaises(PermissionError): sessions.check_live(info['session_id'])


@override_settings(NIGHTOWL_TERMINAL_ENABLED=True, NIGHTOWL_TERMINAL_SINGLE_PROCESS=True,
    NIGHTOWL_TERMINAL_ADMIN_AUTH_ENABLED=True, NIGHTOWL_TERMINAL_TEST_LOOPBACK=True, ALLOWED_HOSTS=['testserver', '127.0.0.1'])
class AdminAuthIntegrationTests(TransactionTestCase):
    def test_auth_limits_count_windows_utf16_and_reject_invalid_surrogates(self):
        event = {'type': 'windows_auth', 'account': 'a' * 256, 'domain': 'd' * 256, 'password': chr(0x1f680) * 256}
        self.assertTrue(transport.valid_windows_auth(event))
        self.assertLessEqual(len(json.dumps(event).encode()), transport.MAX_WINDOWS_AUTH_BYTES)
        self.assertFalse(transport.valid_windows_auth({**event, 'password': event['password'] + 'a'}))
        self.assertFalse(transport.valid_windows_auth({**event, 'password': chr(0xd800)}))
        self.assertFalse(transport.valid_windows_auth({**event, 'password': 'a' + chr(0)}))

    async def test_logout_disconnects_both_peers(self):
        machine, token, operator = await sync_to_async(fixture)('admin-auth-logout-live')
        await sync_to_async(enable_admin)(machine, operator)
        info = await sync_to_async(sessions.create_session)(operator, machine.pk, 'admin_auth')
        agent_info = (await sync_to_async(Client(HTTP_AUTHORIZATION='Bearer ' + token).post)(reverse('terminal-agent-poll'),
            {'machine_id':machine.machine_id}, content_type='application/json', secure=True)).json()['session']
        client = Client()
        await sync_to_async(client.force_login)(operator)
        transport.HUB = transport.TerminalHub()
        async with LoopbackASGI() as server:
            browser = await WSClient.connect(server, info['websocket_path'], info['credential'])
            agent = await WSClient.connect(server, agent_info['websocket_path'], agent_info['credential'], origin=False)
            await browser.until('transport_ready'); await agent.until('transport_ready')
            await sync_to_async(client.get)(reverse('logout'), secure=True)
            await browser.until('closed'); await agent.until('closed')
            await browser.close(); await agent.close()

    async def test_simulated_process_identity_and_io_after_authentication(self):
        machine, token, operator = await sync_to_async(fixture)('admin-auth-ready')
        await sync_to_async(enable_admin)(machine, operator)
        info = await sync_to_async(sessions.create_session)(operator, machine.pk, 'admin_auth')
        response = await sync_to_async(Client(HTTP_AUTHORIZATION='Bearer ' + token).post)(reverse('terminal-agent-poll'),
            {'machine_id': machine.machine_id}, content_type='application/json', secure=True)
        agent_info = response.json()['session']
        transport.HUB = transport.TerminalHub()
        async with LoopbackASGI() as server:
            browser = await WSClient.connect(server, info['websocket_path'], info['credential'])
            agent = await WSClient.connect(server, agent_info['websocket_path'], agent_info['credential'], origin=False)
            await browser.until('transport_ready'); await agent.until('transport_ready')
            await browser.control({'type':'windows_auth','account':'mock','domain':'.','password':'synthetic'})
            await agent.until('windows_auth')
            await agent.control({'type':'windows_auth_result','result':'accepted'})
            await browser.until('windows_auth_result')
            identity = {'sid':'S-1-5-21-1-2-3-1001','windows_session_id':0,'integrity':12288,'elevated':True}
            await agent.control({'type':'process_ready','mode':'admin_auth','execution':True,'non_system':True,'identity':identity})
            ready_identity = (await browser.until('ready'))['identity']
            self.assertEqual(ready_identity, {**identity, 'account_name': '', 'display_name': ''})
            await agent.until('ready')
            session = await sync_to_async(TerminalSession.objects.get)(pk=info['session_id'])
            self.assertEqual(session.inline_authorization_state, 'not_applicable')
            await browser.binary(0, 1, b'synthetic-input')
            self.assertEqual((await agent.read())[9:], b'synthetic-input')
            await agent.binary(1, 1, b'synthetic-output')
            self.assertEqual((await browser.read())[9:], b'synthetic-output')
            await browser.close(); await agent.close()

    @tag('windows_e2e')
    async def test_simulated_browser_real_backend_agent_and_windows_rejection(self):
        machine, token, operator = await sync_to_async(fixture)('admin-auth-integration')
        await sync_to_async(enable_admin)(machine, operator)
        operator_client = Client()
        await sync_to_async(operator_client.force_login)(operator)
        request = await sync_to_async(operator_client.post)(reverse('terminal-session-request', args=[machine.pk]),
            {'type':'request','protocol':1,'mode':'admin_auth'}, content_type='application/json', secure=True)
        self.assertEqual(request.status_code, 201)
        info = request.json()
        client = Client(HTTP_AUTHORIZATION='Bearer ' + token)
        response = await sync_to_async(client.post)(reverse('terminal-agent-poll'), {'machine_id':machine.machine_id}, content_type='application/json', secure=True)
        agent_info = response.json()['session']
        transport.HUB = transport.TerminalHub()
        secret = ('\u00e9\U0001f680' * 150) + uuid.uuid4().hex
        root = Path(__file__).resolve().parent.parent
        dll = root / 'NightOwl.Agent.Windows.Tests' / 'bin' / 'Release' / 'net8.0-windows' / 'NightOwl.Agent.Windows.Tests.dll'
        async with LoopbackASGI() as server:
            browser = await WSClient.connect(server, info['websocket_path'], info['credential'])
            await browser.until('connected')
            process = await asyncio.create_subprocess_exec('dotnet', str(dll), '--terminal-admin-auth-agent', stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env={**os.environ, 'NIGHTOWL_TEST_SERVER':server.origin, 'NIGHTOWL_TEST_MACHINE':machine.machine_id})
            try:
                process.stdin.write(json.dumps(agent_info).encode()); await process.stdin.drain(); process.stdin.close(); process.stdin = None
                await browser.until('transport_ready')
                self.assertGreater(len(json.dumps({'password': secret})), 1024)
                await browser.control({'type':'windows_auth','account':'nonexistent-' + uuid.uuid4().hex,'domain':'.','password':secret})
                result = await browser.until('windows_auth_result')
                self.assertEqual(result, {'type':'windows_auth_result','result':'rejected','reason':'credentials_rejected'})
                await browser.control({'type':'windows_auth','account':'x','domain':'.','password':'synthetic-replay'})
                self.assertEqual((await browser.until('closed'))['code'], 'unsupported_control')
                await browser.close()
                output, error = await asyncio.wait_for(process.communicate(), 10)
                self.assertEqual(process.returncode, 0, error.decode(errors='replace'))
                self.assertNotIn(secret.encode(), output + error)
            finally:
                if process.returncode is None: process.kill(); await process.wait()
        rows = await sync_to_async(lambda: json.dumps(list(TerminalSession.objects.values()) + list(AuditEvent.objects.values()), default=str))()
        self.assertNotIn(secret, rows)
        self.assertNotIn(json.dumps(secret)[1:-1], rows)

    async def test_real_agent_admin_auth_handshake_and_conpty(self):
        admin_user = os.environ.get('NIGHTOWL_TEST_ADMIN_USER', '')
        admin_password = os.environ.get('NIGHTOWL_TEST_ADMIN_PASSWORD', '')
        admin_sid = os.environ.get('NIGHTOWL_TEST_ADMIN_SID', '')
        standard_user = os.environ.get('NIGHTOWL_TEST_STANDARD_USER', '')
        standard_password = os.environ.get('NIGHTOWL_TEST_STANDARD_PASSWORD', '')
        if not all((admin_user, admin_password, admin_sid, standard_user, standard_password)):
            self.skipTest('Real agent/ConPTY integration requires the isolated Windows E2E runner accounts')

        machine, token, operator = await sync_to_async(fixture)('admin-auth-real-agent')
        await sync_to_async(enable_admin)(machine, operator)
        client = Client(HTTP_AUTHORIZATION='Bearer ' + token)
        transport.HUB = transport.TerminalHub()
        root = Path(__file__).resolve().parent.parent
        dll = root / 'NightOwl.Agent.Windows.Tests' / 'bin' / 'Release' / 'net8.0-windows' / 'NightOwl.Agent.Windows.Tests.dll'

        async def run_real_agent(username, password, expected_result, startup_failure=False):
            info = await sync_to_async(sessions.create_session)(operator, machine.pk, 'admin_auth')
            poll = await sync_to_async(client.post)(reverse('terminal-agent-poll'), {'machine_id': machine.machine_id},
                content_type='application/json', secure=True)
            self.assertEqual(poll.status_code, 200)
            agent_info = poll.json()['session']
            async with LoopbackASGI() as server:
                browser = await WSClient.connect(server, info['websocket_path'], info['credential'])
                self.assertEqual((await browser.until('connected'))['role'], 'operator')
                process = await asyncio.create_subprocess_exec(os.environ.get('NIGHTOWL_TEST_DOTNET', 'dotnet'), str(dll), '--terminal-admin-auth-agent',
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    env={**os.environ, 'NIGHTOWL_TEST_SERVER': server.origin, 'NIGHTOWL_TEST_MACHINE': machine.machine_id,
                        'NIGHTOWL_TEST_HOLD_CONPTY_ADMISSION': '1' if startup_failure else '0'})
                try:
                    process.stdin.write(json.dumps(agent_info).encode()); await process.stdin.drain()
                    process.stdin.close(); process.stdin = None
                    await browser.until('transport_ready')
                    await browser.control({'type': 'windows_auth', 'account': username, 'domain': '.', 'password': password})
                    auth_result = await browser.until('windows_auth_result')
                    self.assertEqual(auth_result, {'type': 'windows_auth_result', 'result': expected_result,
                        **({'reason': 'administrator_required'} if expected_result == 'rejected' else {})})
                    if expected_result == 'accepted' and startup_failure:
                        self.assertEqual((await browser.until('closed'))['code'], 'admin_terminal_start_failed')
                        session = await sync_to_async(TerminalSession.objects.get)(pk=info['session_id'])
                        self.assertNotEqual(session.status, 'ready')
                        self.assertNotEqual(session.admin_auth_attempt_status, 'succeeded')
                        failed_audit = await sync_to_async(AuditEvent.objects.filter(
                            event_type='terminal.admin_authentication_succeeded',
                            metadata__session_id=str(info['session_id'])).exists)()
                        self.assertFalse(failed_audit)
                        await browser.close()
                    elif expected_result == 'accepted':
                        ready = await browser.until('ready')
                        identity = ready['identity']
                        self.assertEqual(identity['sid'], admin_sid)
                        self.assertGreaterEqual(identity['integrity'], 12288)
                        self.assertIs(identity['elevated'], True)
                        self.assertTrue(identity['account_name'].casefold().endswith('\\' + username.casefold()))
                        self.assertNotIn(identity['sid'], ('S-1-5-18', 'S-1-5-19', 'S-1-5-20'))
                        input_sequence = 0
                        async def read_conpty_output_until(predicate, timeout_seconds, failure_message):
                            nonlocal input_sequence
                            output = bytearray()
                            pending_control = bytearray()
                            deadline = asyncio.get_running_loop().time() + timeout_seconds
                            while asyncio.get_running_loop().time() < deadline:
                                try:
                                    event = await asyncio.wait_for(
                                        browser.read(),
                                        max(.1, deadline - asyncio.get_running_loop().time()),
                                    )
                                except asyncio.TimeoutError:
                                    continue
                                if isinstance(event, dict) and event.get('type') == 'ping':
                                    await browser.control({'type': 'pong', 'nonce': event['nonce']})
                                elif isinstance(event, bytes) and event[:1] == b'\x01':
                                    terminal_output = event[9:]
                                    output.extend(terminal_output)
                                    if len(output) > 8192:
                                        del output[:-8192]
                                    pending_control.extend(terminal_output)
                                    while True:
                                        query_end = pending_control.find(b'\x1b[6n')
                                        if query_end < 0:
                                            if len(pending_control) > 3:
                                                del pending_control[:-3]
                                            break
                                        del pending_control[:query_end + 4]
                                        input_sequence += 1
                                        await browser.binary(0, input_sequence, b'\x1b[1;1R')
                                    if predicate(output):
                                        return bytes(output)
                            diagnostic = bytes(output[-512:]).decode('utf-8', errors='replace')
                            self.fail(f'{failure_message}; recent terminal output={diagnostic!r}')

                        marker = 'NIGHTOWL_RC493_HANDSHAKE_OK'
                        command = b"[Console]::WriteLine('NIGHTOWL_RC493_'+'HANDSHAKE_OK')\r"
                        self.assertNotIn(marker.encode(), command, 'the marker must not be echoed from the submitted command')
                        input_sequence += 1
                        await browser.binary(0, input_sequence, command)
                        await read_conpty_output_until(
                            lambda output: marker.encode() in output,
                            10,
                            'the authenticated ConPTY did not execute and return the harmless PowerShell marker',
                        )
                        session = await sync_to_async(TerminalSession.objects.get)(pk=info['session_id'])
                        self.assertEqual(session.admin_auth_attempt_status, 'succeeded')
                        self.assertEqual(session.identity_sid, admin_sid)
                        self.assertGreaterEqual(session.identity_integrity, 12288)
                        success_audit = await sync_to_async(AuditEvent.objects.filter(
                            event_type='terminal.admin_authentication_succeeded',
                            metadata__session_id=str(info['session_id'])).exists)()
                        self.assertTrue(success_audit)
                        await browser.close()
                    else:
                        await browser.control({'type': 'close'})
                        close_code = (await browser.until('closed'))['code']
                        self.assertIn(close_code, ('peer_closed', 'session_expired_or_revoked'))
                        rejected_session = await sync_to_async(TerminalSession.objects.get)(pk=info['session_id'])
                        self.assertEqual(rejected_session.status, 'cancelled')
                        self.assertEqual(rejected_session.reason, auth_result['reason'])
                        self.assertEqual(rejected_session.admin_auth_attempt_status, 'rejected')
                        rejection_audit = await sync_to_async(lambda: AuditEvent.objects.filter(
                            event_type='terminal.admin_authentication_failed',
                            metadata__session_id=str(info['session_id'])).values('metadata').get())()
                        self.assertEqual(rejection_audit['metadata']['reason'], auth_result['reason'])
                        await browser.close()
                    output, error = await asyncio.wait_for(process.communicate(), 15)
                    self.assertEqual(process.returncode, 0, error.decode(errors='replace'))
                    self.assertNotIn(password.encode(), output + error)
                    if expected_result == 'accepted' and not startup_failure:
                        closed_session = await sync_to_async(TerminalSession.objects.get)(pk=info['session_id'])
                        self.assertEqual(closed_session.status, 'closed')
                        self.assertEqual(closed_session.admin_auth_attempt_status, 'succeeded')
                finally:
                    if process.returncode is None:
                        process.kill(); await process.wait()

        await run_real_agent(admin_user, admin_password, 'accepted')
        await run_real_agent(admin_user, admin_password, 'accepted', startup_failure=True)
        await run_real_agent(standard_user, standard_password, 'rejected')

    async def test_admin_start_failure_after_auth_acceptance_never_marks_session_ready(self):
        machine, token, operator = await sync_to_async(fixture)('admin-auth-start-failure')
        await sync_to_async(enable_admin)(machine, operator)
        info = await sync_to_async(sessions.create_session)(operator, machine.pk, 'admin_auth')
        agent_info = (await sync_to_async(Client(HTTP_AUTHORIZATION='Bearer ' + token).post)(reverse('terminal-agent-poll'),
            {'machine_id': machine.machine_id}, content_type='application/json', secure=True)).json()['session']
        transport.HUB = transport.TerminalHub()
        async with LoopbackASGI() as server:
            browser = await WSClient.connect(server, info['websocket_path'], info['credential'])
            agent = await WSClient.connect(server, agent_info['websocket_path'], agent_info['credential'], origin=False)
            await browser.until('transport_ready'); await agent.until('transport_ready')
            await browser.control({'type': 'windows_auth', 'account': 'test', 'domain': '.', 'password': 'synthetic-secret'})
            await agent.until('windows_auth')
            await agent.control({'type': 'windows_auth_result', 'result': 'accepted'})
            await browser.until('windows_auth_result')
            await agent.control({'type': 'error', 'code': 'admin_terminal_start_failed'})
            self.assertEqual((await browser.until('closed'))['code'], 'admin_terminal_start_failed')
            await browser.close(); await agent.close()
        session = await sync_to_async(TerminalSession.objects.get)(pk=info['session_id'])
        self.assertNotEqual(session.status, 'ready')
        self.assertNotEqual(session.admin_auth_attempt_status, 'succeeded')
        self.assertFalse(await sync_to_async(AuditEvent.objects.filter(
            event_type='terminal.admin_authentication_succeeded',
            metadata__session_id=str(info['session_id'])).exists)())

    async def test_admin_process_ready_before_authentication_confirmation_is_rejected(self):
        machine, token, operator = await sync_to_async(fixture)('admin-auth-preauth-ready')
        await sync_to_async(enable_admin)(machine, operator)
        info = await sync_to_async(sessions.create_session)(operator, machine.pk, 'admin_auth')
        agent_info = (await sync_to_async(Client(HTTP_AUTHORIZATION='Bearer ' + token).post)(reverse('terminal-agent-poll'),
            {'machine_id': machine.machine_id}, content_type='application/json', secure=True)).json()['session']
        transport.HUB = transport.TerminalHub()
        async with LoopbackASGI() as server:
            browser = await WSClient.connect(server, info['websocket_path'], info['credential'])
            agent = await WSClient.connect(server, agent_info['websocket_path'], agent_info['credential'], origin=False)
            await browser.until('transport_ready'); await agent.until('transport_ready')
            await browser.control({'type': 'windows_auth', 'account': 'test', 'domain': '.', 'password': 'synthetic-secret'})
            await agent.until('windows_auth')
            await agent.control({'type': 'process_ready', 'mode': 'admin_auth', 'execution': True, 'non_system': True,
                'identity': {'sid': 'S-1-5-21-1-2-3-1001', 'windows_session_id': 1, 'integrity': 12288, 'elevated': True}})
            self.assertEqual((await browser.until('closed'))['code'], 'unsupported_control')
            await browser.close(); await agent.close()
        session = await sync_to_async(TerminalSession.objects.get)(pk=info['session_id'])
        self.assertNotEqual(session.status, 'ready')
        self.assertNotEqual(session.admin_auth_attempt_status, 'succeeded')
        self.assertFalse(await sync_to_async(AuditEvent.objects.filter(
            event_type='terminal.admin_authentication_succeeded',
            metadata__session_id=str(info['session_id'])).exists)())


@override_settings(NIGHTOWL_TERMINAL_ENABLED=True, NIGHTOWL_TERMINAL_SINGLE_PROCESS=True,
    NIGHTOWL_TERMINAL_ADMIN_AUTH_ENABLED=True, NIGHTOWL_TERMINAL_CONPTY_ENABLED=True,
    NIGHTOWL_TERMINAL_BROWSER_ENABLED=True, NIGHTOWL_TERMINAL_TEST_LOOPBACK=True,
    ALLOWED_HOSTS=['testserver', '127.0.0.1', 'localhost'])
class AdminAuthVisualBrowserTests(LiveServerTestCase):
    def test_admin_terminal_responsive_visual(self):
        if os.environ.get('NIGHTOWL_TEST_BROWSER_E2E') != '1':
            self.skipTest('Explicit isolated browser gate required')
        machine, _, operator = fixture('admin-auth-visual')
        enable_admin(machine, operator)
        machine.status = AgentMachine.STATUS_ONLINE
        machine.save(update_fields=['status'])
        snapshot = InventorySnapshot.objects.get(machine=machine)
        snapshot.raw_payload['agent']['capabilities'].append('remote_terminal_conpty:1')
        snapshot.save(update_fields=['raw_payload'])
        self.client.force_login(operator)
        endpoint_page = self.client.get(reverse('endpoint-detail', args=[machine.pk]))
        self.assertContains(endpoint_page, 'data-terminal-open')
        self.assertNotContains(endpoint_page, 'data-terminal-open disabled')
        completed = subprocess.run(
            ['node', str(Path(__file__).resolve().parent.parent / 'tests/frontend/test_terminal_admin_visual.cjs')],
            env={**os.environ, 'NIGHTOWL_E2E_SERVER': self.live_server_url,
                 'NIGHTOWL_E2E_SESSION': self.client.cookies['sessionid'].value,
                 'NIGHTOWL_E2E_ENDPOINT': str(machine.pk)}, capture_output=True, text=True, timeout=120)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertFalse(TerminalSession.objects.exists(), 'Visual preview must not create a terminal session.')
        print(completed.stdout.strip())
