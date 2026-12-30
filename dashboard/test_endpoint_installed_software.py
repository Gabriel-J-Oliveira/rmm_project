import os
import subprocess
import uuid
from pathlib import Path
from unittest import skipUnless

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from agents.models import AgentJob, AgentMachine, InventorySnapshot

from dashboard.views import build_software_rows


class EndpointInstalledSoftwareProjectionTests(SimpleTestCase):
    def test_inventory_metadata_is_projected_without_uninstall_commands(self):
        rows = build_software_rows([{
            'display_name': 'Synthetic App',
            'publisher': 'Example Publisher',
            'display_version': '2.1',
            'estimated_size': 1536,
            'install_date': '20261230',
            'architecture': 'x64',
            'source': 'HKLM',
            'uninstall_string': 'must-not-reach-the-browser',
        }])

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['estimated_size_kb'], 1536)
        self.assertNotIn('uninstall_string', rows[0])
        self.assertEqual(rows[0]['name'], 'Synthetic App')
        self.assertEqual(rows[0]['version'], '2.1')

    def test_missing_or_invalid_size_and_version_remain_unknown(self):
        rows = build_software_rows([
            {'name': 'No Version', 'estimated_size': None},
            {'name': 'Invalid Size', 'display_version': '', 'estimated_size': 'unknown'},
            {'name': 'Negative Size', 'estimated_size_kb': -12},
        ])

        self.assertEqual([row['estimated_size_kb'] for row in rows], [None, None, None])
        self.assertEqual([row['version'] for row in rows], ['', '', ''])
        self.assertTrue(all('uninstall_string' not in row for row in rows))


class EndpointInstalledSoftwareBrowserTests(StaticLiveServerTestCase):
    @skipUnless(os.environ.get('NIGHTOWL_TEST_BROWSER_E2E') == '1', 'Explicit isolated browser gate required')
    def test_inventory_search_details_and_mobile_layout_without_dispatch(self):
        endpoint, _ = AgentMachine.create_with_token(
            hostname='SYNTHETIC-SW06B-UI', machine_id=str(uuid.uuid4()),
            agent_version='synthetic-inventory-v1', last_seen_at=timezone.now(),
            status=AgentMachine.STATUS_ONLINE,
        )
        InventorySnapshot.objects.create(
            machine=endpoint, hostname=endpoint.hostname, collected_at=timezone.now(),
            installed_software=[
                {'name': 'Synthetic App', 'publisher': 'Example Publisher', 'version': '2.1',
                 'estimated_size_kb': 1536, 'install_date': '20261230', 'architecture': 'x64',
                 'source': 'HKLM', 'uninstall_string': 'fixture-only-command-must-not-be-rendered'},
                {'name': 'No Version', 'publisher': 'Example Publisher', 'estimated_size_kb': None},
            ],
        )
        user = get_user_model().objects.create_superuser('synthetic-sw06b-ui', password='fixture-only')
        self.client.force_login(user)
        with override_settings(NIGHTOWL_TEST_PREVIEW_MODE=False):
            result = subprocess.run(
                ['node', str(Path(settings.BASE_DIR) / 'tests/frontend/test_endpoint_installed_software_e2e.cjs')],
                env={**os.environ, 'NIGHTOWL_E2E_SERVER': self.live_server_url,
                     'NIGHTOWL_TEST_CHROME': os.environ.get('NIGHTOWL_TEST_CHROME', ''),
                     'NIGHTOWL_E2E_ENDPOINT': str(endpoint.pk),
                     'NIGHTOWL_E2E_ENDPOINT_URL': reverse('endpoint-detail', args=[endpoint.pk]),
                     'NIGHTOWL_E2E_SESSION': self.client.cookies['sessionid'].value},
                capture_output=True, text=True, timeout=120,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(AgentJob.objects.exists(), 'Installed software UI fixture must never create an operational job.')
