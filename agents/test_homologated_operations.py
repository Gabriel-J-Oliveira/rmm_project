import uuid
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import (AgentMachine, AgentJob, InventorySnapshot, TerminalSession,
                     TerminalAccessGrant, AdminTerminalAccessGrant)
from .administrative_actions import validate_dispatch as validate_administrative_dispatch
from .operational_actions import authorize, authorize_scope
from .restart_management import _actor_for


@override_settings(
    NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True,
    NIGHTOWL_TERMINAL_ENABLED=True,
    NIGHTOWL_TERMINAL_SINGLE_PROCESS=True,
    NIGHTOWL_TERMINAL_CONPTY_ENABLED=True,
    NIGHTOWL_TERMINAL_ADMIN_AUTH_ENABLED=True,
    NIGHTOWL_TERMINAL_BROWSER_ENABLED=True,
    NIGHTOWL_SERVICE_COLLECTION_ENABLED=True,
    NIGHTOWL_ADMIN_ACTIONS_ENABLED=True,
    NIGHTOWL_SERVICE_CONTROL_ENABLED=True,
)
class HomologatedOperatorAuthorizationTests(TestCase):
    def setUp(self):
        self.endpoint, token = AgentMachine.create_with_token(
            hostname='SYNTHETIC-PERMANENT-AUTH', machine_id=str(uuid.uuid4()),
            status=AgentMachine.STATUS_ONLINE, last_seen_at=timezone.now())
        self.endpoint.os_name = 'Windows 11 Pro'
        self.endpoint.agent_version = 'synthetic-rc49.5'
        self.endpoint.save(update_fields=['os_name', 'agent_version'])
        self.agent = self.client_class(HTTP_AUTHORIZATION='Bearer ' + token)
        self.capabilities = [
            'jobs_protocol_v2', 'remote_terminal_transport:1', 'remote_terminal_conpty:1',
            'remote_terminal_admin_auth:1', 'collect_services_paged:3',
            'operational_action:flush_dns:1', 'operational_action:gpupdate:1',
            'operational_action:start_service:1', 'operational_action:stop_service:1',
            'operational_action:restart_service:1',
        ]
        InventorySnapshot.objects.create(machine=self.endpoint, collected_at=timezone.now(),
            received_at=timezone.now(), raw_payload={'snapshot_source': 'heartbeat',
                'machine_id': self.endpoint.machine_id, 'agent_version': 'synthetic-rc49.5',
                'agent': {'capabilities': self.capabilities},
                'collections': {'system': {'machine_type': 'workstation'}}})
        self.operator = get_user_model().objects.create_user('group-authorized-operator', is_staff=True)
        permission = Permission.objects.get(content_type__app_label='agents',
            codename='use_homologated_operations')
        group = Group.objects.create(name='NightOwl Operators Test')
        group.permissions.add(permission)
        self.operator.groups.add(group)
        self.assertTrue(self.operator.has_perm('agents.use_homologated_operations'))
        self.client.force_login(self.operator)

    def test_group_permission_authorizes_terminal_and_manual_operations_without_endpoint_grants(self):
        session = self.client.post(reverse('terminal-session-request', args=[self.endpoint.pk]),
            {'type': 'request', 'protocol': 1, 'mode': 'conpty'}, content_type='application/json', secure=True)
        self.assertEqual(session.status_code, 201, session.content)
        row = TerminalSession.objects.get(pk=session.json()['session_id'])
        self.assertEqual(row.status, 'awaiting_consent')
        self.assertEqual(row.inline_authorization_state, 'not_applicable')

        for action in ('flush_dns', 'gpupdate'):
            response = self.client.post(reverse('operational-action-create', args=[self.endpoint.pk]),
                {'action_id': action, 'action_version': 1, 'parameters': {}},
                content_type='application/json')
            self.assertEqual(response.status_code, 201, response.content)
            AgentJob.objects.filter(endpoint=self.endpoint, job_type=AgentJob.TYPE_OPERATIONAL_ACTION).update(
                status=AgentJob.STATUS_COMPLETED)
        self.assertEqual(AgentJob.objects.filter(endpoint=self.endpoint,
            job_type=AgentJob.TYPE_OPERATIONAL_ACTION).count(), 2)

    def test_same_operator_permission_covers_another_endpoint_without_individual_grants(self):
        endpoint, _ = AgentMachine.create_with_token(hostname='SYNTHETIC-SECOND-ENDPOINT',
            machine_id=str(uuid.uuid4()), status=AgentMachine.STATUS_ONLINE, last_seen_at=timezone.now())
        InventorySnapshot.objects.create(machine=endpoint, collected_at=timezone.now(), received_at=timezone.now(),
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': endpoint.machine_id,
                'agent_version': endpoint.agent_version, 'agent': {'capabilities': self.capabilities}})
        response = self.client.post(reverse('terminal-session-request', args=[endpoint.pk]),
            {'type': 'request', 'protocol': 1, 'mode': 'admin_auth'},
            content_type='application/json', secure=True)
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()['mode'], 'admin_auth')
        self.assertFalse(TerminalAccessGrant.objects.filter(endpoint=endpoint).exists())
        self.assertFalse(AdminTerminalAccessGrant.objects.filter(endpoint=endpoint).exists())

    def test_legacy_permissions_do_not_authorize_direct_operational_apis(self):
        user = get_user_model().objects.create_user('legacy-permissions-only', is_staff=True)
        user.user_permissions.add(*Permission.objects.filter(content_type__app_label='agents',
            codename__in=['add_agentjob', 'view_agentmachine', 'view_agentjob', 'change_agentmachine',
                          'refresh_computer_policy', 'flush_dns']))
        self.client.force_login(user)
        action = self.client.post(reverse('operational-action-create', args=[self.endpoint.pk]),
            {'action_id': 'flush_dns', 'action_version': 1, 'parameters': {}},
            content_type='application/json')
        terminal = self.client.post(reverse('terminal-session-request', args=[self.endpoint.pk]),
            {'type': 'request', 'protocol': 1, 'mode': 'admin_auth'},
            content_type='application/json', secure=True)
        services = self.client.get(reverse('service-manager-availability', args=[self.endpoint.pk]))
        self.assertEqual(action.status_code, 403)
        self.assertEqual(terminal.status_code, 403)
        self.assertEqual(services.status_code, 403)
        self.assertFalse(AgentJob.objects.exists())
        self.assertFalse(TerminalSession.objects.exists())

    def test_legacy_job_permissions_do_not_authorize_manual_job_creation(self):
        user = get_user_model().objects.create_user('legacy-job-operator', is_staff=True)
        user.user_permissions.add(*Permission.objects.filter(content_type__app_label='agents',
            codename__in=['add_agentjob', 'view_agentmachine', 'view_agentjob']))
        self.client.force_login(user)
        response = self.client.post(reverse('api-endpoint-job-create', args=[self.endpoint.pk]),
            {'job_type': 'ping'})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(AgentJob.objects.exists())

    def test_revoked_operator_permission_cancels_manual_job_before_agent_pull(self):
        response = self.client.post(reverse('api-endpoint-job-create', args=[self.endpoint.pk]),
            {'job_type': 'ping'})
        self.assertEqual(response.status_code, 201, response.content)
        job = AgentJob.objects.get(job_type=AgentJob.TYPE_PING)
        self.assertEqual(job.payload.get('_operator_permission'), 'agents.use_homologated_operations')

        self.operator.groups.clear()
        self.operator.user_permissions.clear()
        self.operator.refresh_from_db()
        pull = self.agent.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')

        self.assertEqual(pull.status_code, 200, pull.content)
        self.assertEqual(pull.json()['jobs'], [])
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_CANCELLED)
        self.assertEqual(job.error_code, 'OPERATOR_AUTHORIZATION_REVOKED')

    def test_internal_operator_permission_marker_is_not_sent_to_agent(self):
        response = self.client.post(reverse('operational-action-create', args=[self.endpoint.pk]),
            {'action_id': 'flush_dns', 'action_version': 1, 'parameters': {}},
            content_type='application/json')
        self.assertEqual(response.status_code, 201, response.content)
        pull = self.agent.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')
        self.assertEqual(pull.status_code, 200, pull.content)
        self.assertEqual(len(pull.json()['jobs']), 1)
        self.assertNotIn('_operator_permission', pull.json()['jobs'][0]['payload'])
        self.assertEqual(pull.json()['jobs'][0]['payload'], {
            'action_id': 'flush_dns', 'action_version': 1, 'parameters': {},
        })

    def test_permission_revocation_blocks_new_manual_operation(self):
        permission = Permission.objects.get(content_type__app_label='agents',
            codename='use_homologated_operations')
        self.operator.groups.clear()
        self.operator.user_permissions.remove(permission)
        response = self.client.post(reverse('operational-action-create', args=[self.endpoint.pk]),
            {'action_id': 'flush_dns', 'action_version': 1, 'parameters': {}},
            content_type='application/json')
        self.assertEqual(response.status_code, 403)
        self.assertFalse(AgentJob.objects.exists())

    def test_manual_permission_never_substitutes_for_policy_rbac(self):
        with patch('config.authz.has_policy_execution_access', return_value=False):
            with self.assertRaises(PermissionError):
                authorize(self.operator, 'windows_update_install', policy_context=True)
            with self.assertRaises(PermissionError):
                authorize_scope(self.operator, self.endpoint, 'windows_update_install', policy_context=True)

            job = SimpleNamespace(payload={'action_id': 'start_service', 'policy_context': {}},
                                  endpoint=self.endpoint)
            with self.assertRaises(PermissionError):
                validate_administrative_dispatch(job, self.operator, creating=True)

            intent = SimpleNamespace(actor_id=self.operator.pk,
                actor_snapshot=self.operator.get_username(), policy_context={'occurrence_id': 'synthetic'})
            self.assertIsNone(_actor_for(intent))
