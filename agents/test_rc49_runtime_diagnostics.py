import json
from io import StringIO

from django.core.management import call_command
from django.test import TestCase, override_settings

from .models import AgentJob, AuditEvent, MaintenanceRun


class Rc49RuntimeDiagnosticsTests(TestCase):
    @override_settings(
        NIGHTOWL_JOB_AUTOMATIONS_ENABLED=True,
        NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_PRIVATE_KEY_PEM='diagnostic-secret-must-not-appear',
        NIGHTOWL_SOFTWARE_PACKAGE_STORAGE_ROOT='C:/private/path-must-not-appear',
        NIGHTOWL_SERVICE_COLLECTION_ALLOWED_ENDPOINT_IDS=['00000000-0000-0000-0000-000000000001'],
    )
    def test_report_is_read_only_and_does_not_emit_secret_settings_or_allowlist_ids(self):
        before = {
            'jobs': AgentJob.objects.count(),
            'audit': AuditEvent.objects.count(),
            'maintenance': MaintenanceRun.objects.count(),
        }
        output = StringIO()
        call_command('diagnose_rc49_runtime', stdout=output)
        rendered = output.getvalue()
        report = json.loads(rendered)

        self.assertTrue(report['read_only'])
        self.assertEqual(report['process']['scope'], 'current_management_process_only')
        self.assertTrue(report['flags']['NIGHTOWL_JOB_AUTOMATIONS_ENABLED'])
        self.assertEqual(
            report['flags']['NIGHTOWL_SERVICE_COLLECTION_ALLOWED_ENDPOINT_IDS'],
            {'configured_endpoint_count': 1},
        )
        self.assertNotIn('diagnostic-secret-must-not-appear', rendered)
        self.assertNotIn('C:/private/path-must-not-appear', rendered)
        self.assertNotIn('00000000-0000-0000-0000-000000000001', rendered)
        self.assertEqual(before, {
            'jobs': AgentJob.objects.count(),
            'audit': AuditEvent.objects.count(),
            'maintenance': MaintenanceRun.objects.count(),
        })
        self.assertIn('pending', report['migrations'])
        self.assertIn('status_counts', report['jobs'])
