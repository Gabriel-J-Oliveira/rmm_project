import json
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from .automation import scheduler_round
from .models import AgentJob, AutomationSchedulerHealth


class SchedulerRoundHealthTests(TestCase):
    @override_settings(
        NIGHTOWL_JOB_AUTOMATIONS_ENABLED=False,
        NIGHTOWL_PERSISTED_TELEMETRY_ANALYSIS_SCHEDULER_ENABLED=False,
        AD_AUTH_CONFIG={'ENABLED': True, 'COMPUTER_DISCOVERY_ENABLED': True},
    )
    @mock.patch('agents.ad_policy_scopes.synchronize_if_due', return_value={'status': 'completed'})
    def test_ad_sync_runs_recurring_independently_of_job_and_telemetry_flags(self, sync):
        now = timezone.now()
        result = scheduler_round(now=now)

        sync.assert_called_once_with(now)
        self.assertEqual(result['ad_scope_sync'], {'status': 'completed'})
        self.assertEqual((result['processed'], result['failed']), (0, 0))
        self.assertFalse(AgentJob.objects.exists())
        health = AutomationSchedulerHealth.objects.get(key='jobs')
        self.assertEqual(health.last_attempt_status, 'completed')
        self.assertIsNotNone(health.last_duration_ms)

    @override_settings(NIGHTOWL_JOB_AUTOMATIONS_ENABLED=True)
    @mock.patch('agents.automation._scheduler_round_impl', return_value={
        'processed': 2, 'failed': 0, 'ad_scope_sync': {'status': 'disabled'},
    })
    def test_round_records_success_duration(self, round_impl):
        scheduler_round(now=timezone.now())

        round_impl.assert_called_once()
        health = AutomationSchedulerHealth.objects.get(key='jobs')
        self.assertEqual(health.last_attempt_status, 'completed')
        self.assertEqual(health.processed, 2)
        self.assertEqual(health.consecutive_systemic_failures, 0)
        self.assertIsNotNone(health.last_duration_ms)
        self.assertIsNotNone(health.last_success_at)

    @override_settings(NIGHTOWL_JOB_AUTOMATIONS_ENABLED=True)
    @mock.patch('agents.automation._scheduler_round_impl', side_effect=RuntimeError('sensitive detail'))
    def test_unexpected_round_failure_is_recorded_without_raw_exception(self, round_impl):
        with self.assertRaisesMessage(RuntimeError, 'sensitive detail'):
            scheduler_round(now=timezone.now())

        round_impl.assert_called_once()
        health = AutomationSchedulerHealth.objects.get(key='jobs')
        self.assertEqual(health.last_attempt_status, 'failed')
        self.assertEqual(health.last_failure_class, 'scheduler')
        self.assertEqual(health.last_failure_code, 'scheduler_round_failed')
        self.assertNotIn('sensitive detail', health.last_failure_code)
        self.assertEqual(health.consecutive_systemic_failures, 1)
        self.assertIsNotNone(health.last_duration_ms)

    @override_settings(NIGHTOWL_JOB_AUTOMATIONS_ENABLED=True)
    @mock.patch('agents.automation._try_automation_scheduler_lock', return_value=False)
    @mock.patch('agents.automation._scheduler_round_impl')
    def test_concurrent_round_is_skipped_without_failing_or_duplicate_work(self, round_impl, _lock):
        result = scheduler_round(now=timezone.now())

        self.assertEqual(result, {'mode': 'already_running', 'processed': 0, 'failed': 0})
        round_impl.assert_not_called()
        self.assertFalse(AutomationSchedulerHealth.objects.exists())


class SchedulerCommandTests(TestCase):
    @override_settings(
        NIGHTOWL_JOB_AUTOMATIONS_ENABLED=False,
        NIGHTOWL_PERSISTED_TELEMETRY_ANALYSIS_SCHEDULER_ENABLED=False,
        AD_AUTH_CONFIG={'ENABLED': False, 'COMPUTER_DISCOVERY_ENABLED': False},
    )
    def test_disabled_flags_make_recurring_command_a_successful_noop(self):
        output = StringIO()
        call_command('process_job_automations', stdout=output)

        self.assertEqual(json.loads(output.getvalue()), {
            'mode': 'disabled', 'reason': 'scheduler_flags_disabled', 'processed': 0, 'failed': 0,
        })
        self.assertFalse(AutomationSchedulerHealth.objects.exists())

    @override_settings(
        NIGHTOWL_JOB_AUTOMATIONS_ENABLED=False,
        NIGHTOWL_PERSISTED_TELEMETRY_ANALYSIS_SCHEDULER_ENABLED=False,
        AD_AUTH_CONFIG={'ENABLED': True, 'COMPUTER_DISCOVERY_ENABLED': True},
    )
    @mock.patch('agents.management.commands.process_job_automations.scheduler_round', return_value={
        'processed': 0, 'failed': 0, 'ad_scope_sync': {'status': 'not_configured'},
    })
    def test_ad_discovery_flag_keeps_recurring_command_enabled(self, round_call):
        call_command('process_job_automations')
        round_call.assert_called_once()

    @override_settings(
        NIGHTOWL_JOB_AUTOMATIONS_ENABLED=False,
        NIGHTOWL_PERSISTED_TELEMETRY_ANALYSIS_SCHEDULER_ENABLED=False,
        AD_AUTH_CONFIG={'ENABLED': False, 'COMPUTER_DISCOVERY_ENABLED': False},
    )
    @mock.patch('agents.management.commands.process_job_automations.scheduler_round', return_value={
        'processed': 0, 'failed': 0, 'telemetry_analysis': {'mode': 'dry_run'},
    })
    def test_analysis_dry_run_is_still_explicit_and_is_not_general_automation(self, round_call):
        call_command('process_job_automations', analysis_dry_run=True)
        round_call.assert_called_once_with(limit=20, analysis_dry_run=True)
