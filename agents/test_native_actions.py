import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import AgentMachine, InventorySnapshot
from .native_actions import (
    AUTOMATION_ACTIONS, CURRENT_ACTIONS, get_action, serialize_action,
    validate_schema,
)


class NativeActionSchemaTests(TestCase):
    def test_catalog_definitions_are_versioned_closed_and_only_expose_real_executors(self):
        self.assertTrue(CURRENT_ACTIONS)
        self.assertEqual(len(CURRENT_ACTIONS), len(set(CURRENT_ACTIONS)))
        for action in CURRENT_ACTIONS.values():
            self.assertGreaterEqual(action.version, 1)
            self.assertTrue(action.action_id)
            self.assertFalse({'policy', 'automatic'} & set(action.execution_modes))
            self.assertFalse(action.parameter_schema['additionalProperties'])
            self.assertTrue(action.timeout_seconds > 0)
        self.assertIsNone(get_action('create_local_user'))
        self.assertIn('windows_update_install', CURRENT_ACTIONS)
        windows_update = get_action('windows_update_install')
        self.assertEqual(windows_update.version, 1)
        self.assertEqual(windows_update.timeout_seconds, 14400)
        self.assertIn('windows_update_install:1', windows_update.required_capabilities)
        self.assertIn('disk_cleanup', CURRENT_ACTIONS)
        cleanup = get_action('disk_cleanup')
        self.assertEqual(cleanup.version, 1)
        self.assertEqual(cleanup.timeout_seconds, 900)
        self.assertIn('disk_cleanup:1', cleanup.required_capabilities)
        self.assertEqual(cleanup.parameter_schema['properties']['min_age_days']['default'], 15)
        self.assertNotIn('reboot', CURRENT_ACTIONS)
        self.assertTrue(all('automation' in action.execution_modes for action in AUTOMATION_ACTIONS))
        self.assertIn('jobs_protocol_v2', serialize_action(get_action('collect_logs'), 'automation')['required_capabilities'])
        self.assertEqual(serialize_action(get_action('collect_logs'), 'manual')['required_capabilities'], [])
        self.assertEqual(serialize_action(get_action('collect_disks'))['aliases'], ['check_disk'])
        self.assertEqual({action_id: get_action(action_id).timeout_seconds for action_id in (
            'force_inventory', 'collect_disks', 'collect_security', 'collect_software',
            'ping', 'collect_logs', 'windows_update_scan', 'collect_services',
        )}, {
            'force_inventory': 300, 'collect_disks': 120, 'collect_security': 120,
            'collect_software': 300, 'ping': 30, 'collect_logs': 180,
            'windows_update_scan': 900, 'collect_services': 120,
        })

    def test_schema_validates_supported_types_defaults_and_conditions(self):
        schema = {
            'type': 'object', 'required': ['name', 'count', 'enabled', 'mode', 'targets'],
            'additionalProperties': False,
            'properties': {
                'name': {'type': 'string', 'minLength': 2, 'maxLength': 12, 'default': 'safe'},
                'count': {'type': 'integer', 'minimum': 1, 'maximum': 4},
                'ratio': {'type': 'number', 'minimum': 0.0, 'maximum': 1.0},
                'enabled': {'type': 'boolean'},
                'mode': {'type': 'enum', 'choices': ['basic', 'advanced']},
                'targets': {'type': 'multiselect', 'choices': ['a', 'b'], 'minItems': 1, 'maxItems': 2},
                'detail': {'type': 'string', 'visible_when': [{'field': 'mode', 'equals': 'advanced'}]},
            },
        }
        data = {'count': 3, 'ratio': 0.5, 'enabled': False, 'mode': 'advanced',
                'targets': ['a', 'b'], 'detail': 'review'}
        self.assertEqual(validate_schema(schema, data), {'name': 'safe', **data})
        invalid = [
            {**data, 'count': True}, {**data, 'count': 5}, {**data, 'ratio': float('inf')},
            {**data, 'enabled': 1}, {**data, 'mode': 'unknown'}, {**data, 'targets': ['a', 'a']},
            {**data, 'unexpected': 'value'}, {**data, 'detail': 3},
        ]
        for parameters in invalid:
            with self.subTest(parameters=parameters), self.assertRaises(ValueError):
                validate_schema(schema, parameters)
        hidden = {**data, 'mode': 'basic', 'detail': ''}
        self.assertNotIn('detail', validate_schema(schema, hidden))
        with self.assertRaises(ValueError):
            validate_schema(schema, {**hidden, 'detail': 'must not be accepted'})

    def test_windows_update_policy_parameters_are_category_scoped(self):
        from .windows_update import validate_install_parameters
        self.assertEqual(validate_install_parameters({
            'selection_mode': 'categories', 'categories': ['security', 'quality'],
            'reboot_behavior': 'report_only',
        }), {'selection_mode': 'categories', 'categories': ['quality', 'security'],
             'reboot_behavior': 'report_only'})
        for invalid in (
            {'selection_mode': 'categories', 'categories': ['drivers'], 'reboot_behavior': 'report_only'},
            {'selection_mode': 'categories', 'categories': [], 'reboot_behavior': 'report_only'},
            {'selection_mode': 'categories', 'categories': ['security', 'security'], 'reboot_behavior': 'report_only'},
            {'selection_mode': 'categories', 'categories': ['security'], 'reboot_behavior': 'restart'},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_install_parameters(invalid)


class NativeActionCatalogApiTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser('native-catalog-test', password='synthetic-only')
        self.endpoint, self.token = AgentMachine.create_with_token(
            hostname='SYNTHETIC-NATIVE-CATALOG', machine_id=str(uuid.uuid4()),
            last_seen_at=timezone.now())
        self.client.force_login(self.user)

    def test_catalog_is_authenticated_permission_filtered_and_read_only(self):
        url = reverse('native-action-catalog')
        self.assertEqual(self.client.get(url).status_code, 200)
        response = self.client.get(url, {'mode': 'automation'})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body['read_only'])
        self.assertEqual(body['catalog_version'], 1)
        self.assertTrue(all('automation' in item['execution_modes'] for item in body['actions']))
        self.assertNotIn('create_local_user', {item['id'] for item in body['actions']})
        self.assertEqual(self.client.get(url, {'mode': 'policy'}).status_code, 400)
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_catalog_filters_actions_by_each_required_permission(self):
        from django.contrib.auth.models import Permission
        user = get_user_model().objects.create_user('limited-native-operator')
        user.user_permissions.add(Permission.objects.get(content_type__app_label='agents', codename='add_agentjob'))
        self.client.force_login(user)
        with self.settings(NIGHTOWL_TECHNICAL_USERNAMES=['limited-native-operator']):
            response = self.client.get(reverse('native-action-catalog'))
        self.assertEqual(response.status_code, 200)
        ids = {item['id'] for item in response.json()['actions']}
        self.assertIn('collect_logs', ids)
        self.assertNotIn('flush_dns', ids)
        self.assertNotIn('start_service', ids)

    def test_script_action_requires_separate_catalog_and_execution_permissions(self):
        from django.contrib.auth.models import Permission
        user = get_user_model().objects.create_user('script-action-limited', is_staff=True)
        user.user_permissions.add(*Permission.objects.filter(content_type__app_label='agents',
            codename__in=['add_agentjob', 'execute_approvedscriptversion']))
        self.client.force_login(user)
        actions = {item['id'] for item in self.client.get(reverse('native-action-catalog')).json()['actions']}
        self.assertNotIn('run_approved_script', actions)
        user.user_permissions.add(Permission.objects.get(content_type__app_label='agents',
            codename='view_approvedscriptversion'))
        actions = {item['id'] for item in self.client.get(reverse('native-action-catalog')).json()['actions']}
        self.assertIn('run_approved_script', actions)

    @override_settings(NIGHTOWL_SERVICE_COLLECTION_ENABLED=True,
                       NIGHTOWL_SERVICE_COLLECTION_ALLOWED_ENDPOINT_IDS=[])
    def test_endpoint_catalog_reports_collection_gate_and_actual_capability(self):
        url = reverse('native-action-catalog-endpoint', args=[self.endpoint.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        services = next(item for item in response.json()['actions'] if item['id'] == 'collect_services')
        self.assertFalse(services['availability']['enabled'])
        self.assertEqual(services['availability']['reason'], 'endpoint_not_allowed')

        snapshot = InventorySnapshot.objects.create(
            machine=self.endpoint, collected_at=timezone.now(), received_at=timezone.now(),
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': self.endpoint.machine_id,
                         'agent_version': self.endpoint.agent_version,
                         'agent': {'capabilities': ['collect_services_paged:3']}})
        with self.settings(NIGHTOWL_SERVICE_COLLECTION_ALLOWED_ENDPOINT_IDS=[str(self.endpoint.pk)]):
            services = next(item for item in self.client.get(url).json()['actions'] if item['id'] == 'collect_services')
            self.assertTrue(services['availability']['enabled'])
            from unittest.mock import patch
            with patch('agents.internal_jobs.internal_capability', return_value=False):
                services = next(item for item in self.client.get(url).json()['actions'] if item['id'] == 'collect_services')
            self.assertFalse(services['availability']['enabled'])
            self.assertEqual(services['availability']['reason'], 'service_collection_capability_unconfirmed')
        self.assertIsNotNone(snapshot.pk)

    def test_endpoint_catalog_uses_each_standard_job_gate_not_operational_action_map(self):
        response = self.client.get(reverse('native-action-catalog-endpoint', args=[self.endpoint.pk]))
        self.assertEqual(response.status_code, 200)
        actions = {item['id']: item for item in response.json()['actions']}
        for action_id in ('force_inventory', 'collect_disks', 'collect_security', 'ping',
                          'collect_software', 'collect_logs', 'windows_update_scan'):
            with self.subTest(action=action_id):
                self.assertTrue(actions[action_id]['availability']['enabled'])

    def test_approved_script_availability_uses_its_feature_and_versioned_capability(self):
        from .script_library import DEMO, capability
        url = reverse('native-action-catalog-endpoint', args=[self.endpoint.pk])
        with self.settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True, NIGHTOWL_APPROVED_SCRIPTS_ENABLED=False):
            action = next(item for item in self.client.get(url).json()['actions'] if item['id'] == 'run_approved_script')
            self.assertFalse(action['availability']['enabled'])
            self.assertEqual(action['availability']['reason'], 'approved_scripts_disabled')
        InventorySnapshot.objects.create(machine=self.endpoint, hostname=self.endpoint.hostname,
            collected_at=timezone.now(), raw_payload={'snapshot_source': 'heartbeat',
                'machine_id': self.endpoint.machine_id, 'agent_version': self.endpoint.agent_version,
                'agent': {'capabilities': ['jobs_protocol_v2', capability(DEMO)]}})
        with self.settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True, NIGHTOWL_APPROVED_SCRIPTS_ENABLED=True):
            action = next(item for item in self.client.get(url).json()['actions'] if item['id'] == 'run_approved_script')
            self.assertTrue(action['availability']['enabled'])
            self.assertEqual(action['availability']['available_scripts'], [DEMO.script_id])
            automation = next(item for item in self.client.get(reverse('native-action-catalog-endpoint',
                args=[self.endpoint.pk]) + '?mode=automation').json()['actions'] if item['id'] == 'run_approved_script')
            self.assertTrue(automation['availability']['enabled'])

    def test_manual_job_parameters_are_validated_and_audited_from_the_catalog(self):
        url = reverse('api-endpoint-job-create', args=[self.endpoint.pk])
        response = self.client.post(url, {'action': 'collect_logs', 'parameters': '{"max_lines": 42}'})
        self.assertEqual(response.status_code, 201)
        from .models import AgentJob, AuditEvent
        job = AgentJob.objects.get()
        self.assertEqual(job.payload, {'max_lines': 42})
        self.assertEqual(job.timeout_seconds, 180)
        event = AuditEvent.objects.get(event_type='job.created', endpoint=self.endpoint)
        self.assertEqual(event.metadata['action_id'], 'collect_logs')
        self.assertEqual(event.metadata['action_version'], 1)
        self.assertEqual(event.metadata['parameters'], {'max_lines': 42})
        self.client.defaults['HTTP_AUTHORIZATION'] = 'Bearer ' + self.token
        pulled = self.client.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2').json()['jobs']
        self.assertEqual(pulled[0]['timeout_seconds'], 180)
        rejected = self.client.post(url, {'action': 'collect_logs', 'parameters': '{"command":"whoami"}'})
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(AgentJob.objects.count(), 1)

    def test_pull_preserves_legacy_timeout_for_pre_catalog_jobs(self):
        from .models import AgentJob
        legacy = AgentJob.objects.create(endpoint=self.endpoint, job_type='collect_logs',
            payload={'max_lines': 24}, created_by='legacy-panel', timeout_seconds=300)
        self.client.defaults['HTTP_AUTHORIZATION'] = 'Bearer ' + self.token
        pulled = self.client.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2').json()['jobs']
        self.assertEqual(len(pulled), 1)
        self.assertEqual(pulled[0]['job_id'], str(legacy.pk))
        self.assertEqual(pulled[0]['timeout_seconds'], 300)
