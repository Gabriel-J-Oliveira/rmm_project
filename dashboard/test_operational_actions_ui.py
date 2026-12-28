from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import override_settings

from dashboard.views import operational_action_availability, build_endpoint_detail_payload
from agents.test_administrative_actions import AdministrativeActionTests


class ActionAvailabilityTests(AdministrativeActionTests):
    def test_availability_uses_central_authorization_identity_and_capabilities(self):
        self.machine.status = 'online'
        self.machine.save(update_fields=['status'])
        availability = operational_action_availability(self.machine, self.operator)
        self.assertTrue(availability['start_service']['enabled'])
        self.assertTrue(availability['start_service']['all_services'])
        self.assertTrue(availability['gpupdate']['enabled'])
        self.assertFalse(availability['query_service']['enabled'])
        with override_settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=False):
            self.assertTrue(operational_action_availability(self.machine, self.operator)['gpupdate']['enabled'])
            self.assertTrue(operational_action_availability(self.machine, self.operator)['start_service']['enabled'])
        self.machine.status = 'offline'
        self.assertFalse(operational_action_availability(self.machine, self.operator)['gpupdate']['enabled'])

    def test_service_controls_use_dispatcher_availability_reasons(self):
        self.machine.status = 'online'
        self.machine.save(update_fields=['status'])
        with patch('agents.service_manager.internal_capability', return_value=False):
            item = operational_action_availability(self.machine, self.operator)['start_service']
        self.assertFalse(item['enabled'])
        self.assertEqual(item['reason_code'], 'action_capability_unconfirmed')
        self.assertIn('operational_action:start_service:1', item['reason'])

    def test_restart_uses_specialized_capability_availability(self):
        self.machine.status = 'online'
        self.machine.save(update_fields=['status'])
        with (patch('agents.operational_actions.authorize'),
              patch('agents.operational_actions.authorize_scope'),
              patch('agents.internal_jobs.internal_capability', return_value=False),
              patch('agents.restart_management.endpoint_allowed', return_value=(True, '')) as endpoint_allowed):
            item = operational_action_availability(self.machine, self.operator)['windows_restart']
        self.assertTrue(item['enabled'])
        self.assertEqual(item['reason'], '')
        endpoint_allowed.assert_called_once_with(self.machine, manual=True)

    def test_restart_surfaces_specialized_capability_block(self):
        self.machine.status = 'online'
        self.machine.save(update_fields=['status'])
        with (patch('agents.operational_actions.authorize'),
              patch('agents.operational_actions.authorize_scope'),
              patch('agents.internal_jobs.internal_capability', return_value=False),
              patch('agents.restart_management.endpoint_allowed',
                    return_value=(False, 'restart_capability_unconfirmed'))):
            item = operational_action_availability(self.machine, self.operator)['windows_restart']
        self.assertFalse(item['enabled'])
        self.assertEqual(item['reason'], 'restart_capability_unconfirmed')

    def test_endpoint_detail_requires_central_auth_for_standard_actions(self):
        self.machine.status = 'offline'
        self.machine.save(update_fields=['status'])
        with patch('dashboard.views.evaluate_agent_update_policy') as policy:
            policy.return_value.target_version = ''
            data = build_endpoint_detail_payload(
                self.machine, None, {'score': 0}, [], '', 'workstation', [], [], [],
                request=SimpleNamespace(user=self.operator))
        actions = {item['id']: item['availability'] for item in data['native_actions']}
        self.assertTrue(actions['force_inventory']['enabled'])

        self.operator.user_permissions.clear()
        self.operator = get_user_model().objects.get(pk=self.operator.pk)
        self.machine.status = 'online'
        self.machine.save(update_fields=['status'])
        with patch('dashboard.views.evaluate_agent_update_policy') as policy:
            policy.return_value.target_version = ''
            data = build_endpoint_detail_payload(
                self.machine, None, {'score': 0}, [], '', 'workstation', [], [], [],
                request=SimpleNamespace(user=self.operator))
        actions = {item['id']: item['availability'] for item in data['native_actions']}
        self.assertFalse(actions['force_inventory']['enabled'])
        self.assertIn('não autorizada', actions['force_inventory']['reason'])
