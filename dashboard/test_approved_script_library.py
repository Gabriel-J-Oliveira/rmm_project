import os
import subprocess
import uuid
from pathlib import Path
from unittest import skipUnless

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import LiveServerTestCase, TestCase, override_settings
from django.urls import reverse

from agents.models import AgentMachine


class ApprovedScriptLibraryGateTests(TestCase):
    @override_settings(NIGHTOWL_APPROVED_SCRIPTS_ENABLED=False)
    def test_manual_execution_form_uses_central_permission_not_automation_flag(self):
        user = get_user_model().objects.create_superuser('script-library-gate', password='synthetic-only')
        self.client.force_login(user)
        response = self.client.get(reverse('approved-script-library'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Biblioteca de scripts aprovados')
        self.assertContains(response, 'data-script-run-form')


@override_settings(NIGHTOWL_APPROVED_SCRIPTS_ENABLED=True)
class ApprovedScriptLibraryBrowserTests(LiveServerTestCase):
    @skipUnless(os.environ.get('NIGHTOWL_TEST_BROWSER_E2E') == '1', 'Explicit isolated browser gate required')
    def test_catalog_search_form_and_desktop_mobile_layout(self):
        user = get_user_model().objects.create_superuser('script-library-browser', password='synthetic-only')
        self.client.force_login(user)
        endpoint, _ = AgentMachine.create_with_token(hostname='SYNTHETIC-SCRIPT-BROWSER',
            machine_id=str(uuid.uuid4()))
        root = Path(settings.BASE_DIR)
        screenshots = Path(os.environ.get('NIGHTOWL_SCRIPT_SCREENSHOTS', Path(settings.BASE_DIR) / 'artifacts/rc49-04g'))
        result = subprocess.run(['node', str(root / 'tests/frontend/test_approved_script_library.cjs')],
            env={**os.environ, 'NIGHTOWL_E2E_SERVER': self.live_server_url,
                'NIGHTOWL_E2E_SESSION': self.client.cookies['sessionid'].value,
                'NIGHTOWL_E2E_ENDPOINT': str(endpoint.pk),
                'NIGHTOWL_SCRIPT_SCREENSHOTS': str(screenshots)},
            capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(endpoint.jobs.count(), 0, 'Visual browser validation must not create jobs.')
        print(result.stdout.strip())
