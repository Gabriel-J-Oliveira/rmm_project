import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import (AdminTerminalAccessGrant, AuditEvent,
                     TerminalAccessGrant, TerminalSession)
from . import assisted_terminal_grants
from .test_terminal_transport import fixture


@override_settings(NIGHTOWL_TERMINAL_ADMIN_AUTH_ENABLED=False,
                   NIGHTOWL_TERMINAL_ADMIN_PILOT_ONLY=True)
class AssistedTerminalGrantApiTests(TestCase):
    def setUp(self):
        self.endpoint, _, self.operator = fixture('conpty-grant-ui')
        self.manager = get_user_model().objects.create_user('conpty-grant-manager', is_staff=True)
        permission = Permission.objects.get(content_type__app_label='agents',
            content_type__model='terminalsession', codename='manage_conpty_terminal_grant')
        self.manager.user_permissions.add(permission)
        self.client.force_login(self.manager)
        self.pilot_patch = patch.multiple('agents.terminal_grants',
            PILOT_ENDPOINT_ID=self.endpoint.pk, PILOT_MACHINE_ID=self.endpoint.machine_id,
            PILOT_OPERATOR_USERNAME=self.operator.username)
        self.pilot_patch.start()
        self.addCleanup(self.pilot_patch.stop)
        self.service_pilot_patch = patch.multiple('agents.assisted_terminal_grants',
            PILOT_ENDPOINT_ID=self.endpoint.pk, PILOT_MACHINE_ID=self.endpoint.machine_id,
            PILOT_OPERATOR_USERNAME=self.operator.username)
        self.service_pilot_patch.start()
        self.addCleanup(self.service_pilot_patch.stop)
        self.url = reverse('terminal-conpty-grant', args=[self.endpoint.pk])
        self.data = {'machine_id': self.endpoint.machine_id, 'reason': 'RC49.1 remote access validation',
                     'approval_ref': 'TEST-RC49.1-01A'}

    def post(self, payload):
        return self.client.post(self.url, json.dumps(payload), content_type='application/json', secure=True)

    def test_grant_is_short_lived_audited_and_does_not_enable_admin_auth(self):
        response = self.post(dict(self.data, action='grant', ttl_minutes=30))
        self.assertEqual(response.status_code, 200)
        grant = TerminalAccessGrant.objects.get(endpoint=self.endpoint, operator=self.operator)
        self.assertTrue(grant.enabled)
        self.assertTrue(grant.allow_conpty)
        self.assertFalse(grant.allow_admin_auth)
        self.assertGreater(grant.expires_at, timezone.now())
        self.assertLessEqual(grant.expires_at, timezone.now() + timedelta(minutes=31))
        self.assertFalse(AdminTerminalAccessGrant.objects.filter(endpoint=self.endpoint,
            operator=self.operator).exists())
        audit = AuditEvent.objects.filter(endpoint=self.endpoint,
            event_type='terminal.conpty_grant_renewed').first()
        self.assertIsNotNone(audit)
        self.assertEqual(audit.metadata['approval_ref'], 'TEST-RC49.1-01A')

    def test_revoke_closes_only_assisted_sessions_and_preserves_admin_grant(self):
        grant = TerminalAccessGrant.objects.get(endpoint=self.endpoint, operator=self.operator)
        grant.enabled, grant.allow_conpty = True, True
        grant.save(update_fields=['enabled', 'allow_conpty'])
        admin_grant = AdminTerminalAccessGrant.objects.create(operator=self.operator,
            endpoint=self.endpoint, machine_id=self.endpoint.machine_id, enabled=True,
            expires_at=timezone.now() + timedelta(minutes=30), created_by=self.manager,
            reason='Independent administrative grant', approval_ref='TEST-ADMIN')
        session = TerminalSession.objects.create(operator=self.operator, endpoint=self.endpoint,
            machine_id=self.endpoint.machine_id, agent_identity=self.endpoint.agent_token_hash,
            status='awaiting_consent', mode='conpty', expires_at=timezone.now() + timedelta(minutes=5),
            consent_deadline=timezone.now() + timedelta(minutes=2))
        response = self.post(dict(self.data, action='revoke'))
        self.assertEqual(response.status_code, 200)
        grant.refresh_from_db()
        admin_grant.refresh_from_db()
        session.refresh_from_db()
        self.assertFalse(grant.allow_conpty)
        self.assertFalse(grant.enabled)
        self.assertTrue(admin_grant.enabled)
        self.assertEqual(session.status, 'cancelled')
        self.assertTrue(AuditEvent.objects.filter(endpoint=self.endpoint,
            event_type='terminal.conpty_grant_revoked').exists())

    def test_grant_does_not_change_mixed_admin_auth_record(self):
        grant = TerminalAccessGrant.objects.get(endpoint=self.endpoint, operator=self.operator)
        grant.allow_admin_auth = True
        grant.save(update_fields=['allow_admin_auth'])
        response = self.post(dict(self.data, action='grant', ttl_minutes=30))
        self.assertEqual(response.status_code, 403)
        grant.refresh_from_db()
        self.assertTrue(grant.allow_admin_auth)
        self.assertFalse(grant.allow_conpty)

    def test_revoke_by_fixed_uuid_remains_possible_when_machine_identity_diverges(self):
        grant = TerminalAccessGrant.objects.get(endpoint=self.endpoint, operator=self.operator)
        grant.allow_conpty = True
        grant.save(update_fields=['allow_conpty'])
        self.endpoint.machine_id = 'divergent-machine-id'
        self.endpoint.save(update_fields=['machine_id'])
        response = self.post(dict(self.data, action='revoke'))
        self.assertEqual(response.status_code, 200)
        grant.refresh_from_db()
        self.assertFalse(grant.allow_conpty)
        self.assertFalse(grant.enabled)
        audit = AuditEvent.objects.filter(endpoint=self.endpoint,
            event_type='terminal.conpty_grant_revoked').first()
        self.assertIsNotNone(audit)
        self.assertTrue(audit.metadata['machine_id_diverged'])
        self.assertEqual(audit.metadata['expected_machine_id'], self.data['machine_id'])

    def test_separate_permission_and_fixed_identity_are_required(self):
        self.manager.user_permissions.clear()
        response = self.post(dict(self.data, action='grant', ttl_minutes=30))
        self.assertEqual(response.status_code, 403)
        self.manager.user_permissions.add(Permission.objects.get(content_type__app_label='agents',
            content_type__model='terminalsession', codename='manage_conpty_terminal_grant'))
        wrong_endpoint = reverse('terminal-conpty-grant', args=[__import__('uuid').uuid4()])
        self.assertEqual(self.client.get(wrong_endpoint).status_code, 403)
        response = self.post(dict(self.data, action='grant', ttl_minutes=61))
        self.assertEqual(response.status_code, 400)

    def test_pre_authorized_operator_can_manage_only_own_pilot_grant(self):
        self.client.force_login(self.operator)
        response = self.post(dict(self.data, action='grant', ttl_minutes=30))
        self.assertEqual(response.status_code, 403)

        manager_permission = Permission.objects.get(content_type__app_label='agents',
            content_type__model='terminalsession', codename='manage_conpty_terminal_grant')
        self.operator.user_permissions.add(manager_permission)
        response = self.post(dict(self.data, action='grant', ttl_minutes=30))
        self.assertEqual(response.status_code, 403)

        permission = Permission.objects.get(content_type__app_label='agents',
            content_type__model='terminalsession', codename='self_manage_conpty_terminal_grant')
        self.operator.user_permissions.add(permission)
        response = self.post(dict(self.data, action='grant', ttl_minutes=30))
        self.assertEqual(response.status_code, 200)
        grant = TerminalAccessGrant.objects.get(endpoint=self.endpoint, operator=self.operator)
        self.assertTrue(grant.allow_conpty)
        self.assertFalse(grant.allow_admin_auth)
        self.assertTrue(AuditEvent.objects.filter(endpoint=self.endpoint,
            event_type='terminal.conpty_grant_renewed', actor_name=self.operator.username).exists())

        other_endpoint = reverse('terminal-conpty-grant', args=[__import__('uuid').uuid4()])
        self.assertEqual(self.client.get(other_endpoint).status_code, 403)
        self.assertEqual(self.client.post(other_endpoint, json.dumps(dict(self.data,
            action='grant', ttl_minutes=30)), content_type='application/json', secure=True).status_code, 403)

        response = self.post(dict(self.data, action='revoke'))
        self.assertEqual(response.status_code, 200)
        grant.refresh_from_db()
        self.assertFalse(grant.allow_conpty)
        self.assertTrue(AuditEvent.objects.filter(endpoint=self.endpoint,
            event_type='terminal.conpty_grant_revoked', actor_name=self.operator.username).exists())

    def test_self_management_permission_does_not_authorize_another_beneficiary(self):
        self.operator.user_permissions.add(Permission.objects.get(content_type__app_label='agents',
            content_type__model='terminalsession', codename='self_manage_conpty_terminal_grant'))
        self.client.force_login(self.operator)
        self.assertFalse(assisted_terminal_grants.can_manage_assisted_grant(
            self.operator, __import__('uuid').uuid4()))

    def test_self_management_panel_is_shown_only_after_explicit_permission_assignment(self):
        self.client.force_login(self.operator)
        page = self.client.get(reverse('endpoint-detail', args=[self.endpoint.pk]))
        self.assertNotContains(page, 'data-conpty-grant')
        grant_url = reverse('dashboard:endpoint-terminal-grants', args=[self.endpoint.pk])
        denied_client = Client(raise_request_exception=False)
        denied_client.force_login(self.operator)
        self.assertEqual(denied_client.get(grant_url).status_code, 403)
        self.operator.user_permissions.add(Permission.objects.get(content_type__app_label='agents',
            content_type__model='terminalsession', codename='self_manage_conpty_terminal_grant'))
        grant_page = self.client.get(grant_url)
        self.assertContains(grant_page, 'data-conpty-grant')
        self.assertContains(grant_page, 'gerir somente sua própria autorização')
        self.assertContains(self.client.get(reverse('endpoint-detail', args=[self.endpoint.pk])), grant_url)

    def test_conpty_management_panel_is_scoped_to_authorized_manager(self):
        grant_url = reverse('dashboard:endpoint-terminal-grants', args=[self.endpoint.pk])
        page = self.client.get(grant_url)
        self.assertContains(page, 'data-conpty-grant')
        self.assertContains(page, 'consentimento individual pelo Tray')
        self.manager.user_permissions.clear()
        self.client.force_login(self.manager)
        denied_client = Client(raise_request_exception=False)
        denied_client.force_login(self.manager)
        self.assertEqual(denied_client.get(grant_url).status_code, 403)
