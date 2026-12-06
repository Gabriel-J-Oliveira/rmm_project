import json
import re
from io import StringIO
from datetime import timedelta
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase, override_settings

from django.utils import timezone

from .models import (ADComputerScopeSnapshot, ADComputerScopeState, AgentJob, AuditEvent,
                     MaintenanceRun)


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

    def test_ad_health_reports_latest_attempt_duration_and_failure_without_directory_data(self):
        now = timezone.now()
        prior_started = now - timedelta(hours=1)
        active = ADComputerScopeSnapshot.objects.create(
            status=ADComputerScopeSnapshot.STATUS_COMPLETE,
            started_at=prior_started,
            completed_at=prior_started + timedelta(seconds=4),
            expires_at=now + timedelta(minutes=10),
            configuration_sha256='b' * 64,
            content_sha256='c' * 64,
            computers=[],
            groups=[],
            warnings=[],
            active=True,
        )
        started = now - timedelta(seconds=5)
        completed = now - timedelta(seconds=2)
        ADComputerScopeSnapshot.objects.create(
            status=ADComputerScopeSnapshot.STATUS_INCOMPLETE,
            started_at=started,
            completed_at=completed,
            configuration_sha256='a' * 64,
            computers=[],
            warnings=[],
            error_code='ad_scope_sync_failed',
        )
        ADComputerScopeState.objects.create(
            scope_key=ADComputerScopeState.SCOPE_COMPUTERS,
            current_snapshot=active,
            last_attempt_at=started,
            last_status=ADComputerScopeSnapshot.STATUS_INCOMPLETE,
            last_error_code='ad_scope_sync_failed',
        )

        output = StringIO()
        call_command('diagnose_rc49_runtime', stdout=output)
        report = json.loads(output.getvalue())

        health = report['ad_scope_sync_health']
        self.assertEqual(health['last_attempt_status'], 'incomplete')
        self.assertEqual(health['last_error_code'], 'ad_scope_sync_failed')
        self.assertEqual(health['latest_snapshot_status'], 'incomplete')
        self.assertEqual(health['latest_snapshot_duration_ms'], 3000)
        self.assertEqual(health['active_snapshot_completed_at'], str(active.completed_at))
        self.assertFalse(health['active_snapshot_is_expired'])
        self.assertFalse(health['lease_active'])

    def test_scheduler_unit_timeout_covers_ad_budget_and_stays_inside_lease(self):
        unit_path = Path(__file__).resolve().parents[1] / 'deploy' / 'systemd' / 'nightowl-job-automation.service'
        unit = unit_path.read_text(encoding='utf-8')
        match = re.search(r'^TimeoutStartSec=(\d+)s$', unit, flags=re.MULTILINE)

        self.assertIsNotNone(match)
        timeout_seconds = int(match.group(1))
        self.assertGreaterEqual(timeout_seconds, 480 + 60)
        self.assertLess(timeout_seconds, 600)
