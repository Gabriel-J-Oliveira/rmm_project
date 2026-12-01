import os
import subprocess
from pathlib import Path
from unittest import skipUnless
import uuid

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import LiveServerTestCase, override_settings
from django.utils import timezone

from .models import AgentMachine, InventorySnapshot


@override_settings(NIGHTOWL_JOB_AUTOMATIONS_ENABLED=True)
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
            'agent_version': endpoint.agent_version, 'agent': {'capabilities': ['jobs_protocol_v2']}})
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
