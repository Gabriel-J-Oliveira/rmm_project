import os
import subprocess
from pathlib import Path
from unittest import skipUnless
import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import LiveServerTestCase, override_settings
from django.utils import timezone

from .models import (ADComputerEndpointBinding, ADComputerScopeSnapshot, ADComputerScopeState,
                     AgentMachine, InventorySnapshot)


AD_CONFIG = {
    'ENABLED': True, 'SERVER_URI': 'ldaps://isolated.invalid', 'DOMAIN': 'isolated.invalid',
    'REQUIRE_TLS': True, 'COMPUTER_DISCOVERY_ENABLED': True,
    'COMPUTER_SEARCH_BASE': 'OU=Computers,DC=isolated,DC=invalid',
    'COMPUTER_DISCOVERY_LIMIT': 10, 'COMPUTER_SCOPE_SYNC_INTERVAL_MINUTES': 15,
    'COMPUTER_SCOPE_MAX_AGE_MINUTES': 30,
}


@override_settings(NIGHTOWL_JOB_AUTOMATIONS_ENABLED=True, AD_AUTH_CONFIG=AD_CONFIG)
class ExecutionPolicyBrowserTests(LiveServerTestCase):
    @skipUnless(os.environ.get('NIGHTOWL_TEST_BROWSER_E2E') == '1', 'Explicit isolated browser gate required')
    def test_policy_editor_preview_history_controls_and_mobile_layout(self):
        now = timezone.now().replace(microsecond=0)
        user = get_user_model().objects.create_superuser('policy-browser-operator', password='synthetic-only')
        endpoint, _ = AgentMachine.create_with_token(
            hostname='SYNTHETIC-POLICY-BROWSER', domain='isolated.invalid', machine_id=str(uuid.uuid4()),
            agent_version='synthetic-v2', last_seen_at=now)
        InventorySnapshot.objects.create(machine=endpoint, collected_at=now, raw_payload={
            'snapshot_source': 'heartbeat', 'machine_id': endpoint.machine_id,
            'agent_version': endpoint.agent_version, 'agent': {'capabilities': ['jobs_protocol_v2']},
            'collections': {'system': {'machine_type': 'workstation'}}})
        import agents.ad_policy_scopes as scope_service
        computer = {'object_guid': str(uuid.uuid4()), 'object_sid': 'S-1-5-21-200-301',
            'domain_dns': 'isolated.invalid', 'distinguished_name':
                'CN=SYNTHETIC-POLICY-BROWSER,OU=Computers,DC=isolated,DC=invalid',
            'fqdn': 'synthetic-policy-browser.isolated.invalid', 'hostname': 'synthetic-policy-browser',
            'ou_dn': 'ou=computers,dc=isolated,dc=invalid', 'enabled': True,
            'operating_system': 'Windows 11', 'group_identities': [],
            'direct_group_identities': []}
        snapshot = ADComputerScopeSnapshot.objects.create(status='complete', started_at=now,
            completed_at=now, expires_at=now + timedelta(minutes=30),
            configuration_sha256=scope_service._configuration_digest(), content_sha256='c' * 64,
            computers=[computer], active=True)
        ADComputerScopeState.objects.create(scope_key='computers', current_snapshot=snapshot,
            last_status='complete', last_attempt_at=now)
        ADComputerEndpointBinding.objects.create(object_guid=computer['object_guid'],
            object_sid=computer['object_sid'], domain_dns=computer['domain_dns'], endpoint=endpoint,
            endpoint_uuid_snapshot=endpoint.pk, machine_id_snapshot=endpoint.machine_id,
            verified_at=now, verified_by=user, verification_reason='Synthetic browser fixture')
        self.client.force_login(user)
        root = Path(settings.BASE_DIR)
        result = subprocess.run(['node', str(root / 'tests/frontend/test_execution_policies.cjs')],
            env={**os.environ, 'NIGHTOWL_E2E_SERVER': self.live_server_url,
                 'NIGHTOWL_E2E_SESSION': self.client.cookies['sessionid'].value,
                 'NIGHTOWL_E2E_ENDPOINT': str(endpoint.pk)},
            capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(AgentMachine.objects.get(pk=endpoint.pk).jobs.count(), 0,
                         'Browser preview and policy pause/resume must not create jobs')
        print(result.stdout.strip())
